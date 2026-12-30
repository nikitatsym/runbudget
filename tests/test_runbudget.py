"""runbudget on given counts and on real processes: `uv run --locked python -m unittest discover -s tests -v`.

BudgetTest needs this machine to count instructions and fails where it does not, unless RUNBUDGET_TEST_UNCOUNTED
says why it cannot: then a real run must fail for that reason instead.
"""

import contextlib
import ctypes
import errno
import io
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import venv
from pathlib import Path
from unittest import mock

import runbudget
from runbudget import __main__ as command_line
from runbudget._common import Count

SRC = Path(__file__).resolve().parents[1] / "src"
WINDOWS = os.name == "nt"
# Set where this machine cannot count instructions, to what a run must fail with instead.
UNCOUNTED = os.environ.get("RUNBUDGET_TEST_UNCOUNTED")
KEY = runbudget.platform_key()
G = 10**9
ROOMY = {KEY: 1000 * G}
SMALL = 3 * G
# How far a busy machine may move a count, and how far apart the counts of the same added work may be: Windows
# counts the kernel's work on a thread's behalf, which grows with time and with the switches a crowded machine
# brings.
BUSY_SHIFT = 0.03 if WINDOWS else 0.01
ADDED_SHIFT = 0.03 if WINDOWS else 0.01
# The longest a test's own subprocess may take.
PATIENCE = 300

# These tests may run under a measure, which would keep their runs from breaking any budget.
os.environ.pop(runbudget.MEASURE, None)

PRELUDE = f"""
import os, signal, subprocess, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, {str(SRC)!r})
HANG = [sys.executable, "-c", "import time; time.sleep(600)"]
BURN = [sys.executable, "-c", "while True: pass"]
STOP = signal.SIGBREAK if os.name == "nt" else signal.SIGTERM
# A child in a session or console process group of its own.
APART = {{"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}} if os.name == "nt" else {{"start_new_session": True}}
"""

# 400 processes, two at a time, each retiring about 0.25 G instructions, far from any limit by itself.
MANY_SHORT = """
for _ in range(200):
    pair = [subprocess.Popen([sys.executable, "-c", "sum(range(10**6))"]) for _ in range(2)]
    for process in pair:
        process.wait()
Path(sys.argv[1]).write_text("finished")
"""

# Its child inherits the stop signal ignored too, so only the kill stops either.
DEAF_LAUNCHER = """
signal.signal(STOP, signal.SIG_IGN)
hung = subprocess.Popen(HANG, **APART)
Path(sys.argv[1]).write_text(f"{os.getpid()} {hung.pid}")
while True:
    pass
"""

TIDY_LAUNCHER = """
signal.signal(STOP, lambda number, frame: sys.exit(143))
with tempfile.TemporaryDirectory() as scratch:
    Path(sys.argv[1]).write_text(scratch)
    while True:
        pass
"""

ORPHANING = """
orphan = subprocess.Popen(HANG, **APART)
Path(sys.argv[1]).write_text(str(orphan.pid))
"""

# held.py LIMIT MODE OUT ...
HELD = """
import runbudget
runbudget.hold(limit={runbudget.platform_key(): int(sys.argv[1])})
mode, out = sys.argv[2], Path(sys.argv[3])
if mode == "exit":
    print("past hold()", sys.stdin.read())
    sys.exit(3)
if mode == "die":
    os.kill(os.getpid(), signal.SIGKILL)
if mode in ("burn", "hang"):
    child = subprocess.Popen(BURN if mode == "burn" else HANG, **APART)
    out.write_text(f"{os.getpid()} {child.pid}")
    child.wait()
if mode == "nest":
    sys.exit(subprocess.run([sys.executable, *sys.argv[4:]]).returncode)
"""

# Runs its arguments as a script of Python's in this console, presses Ctrl-C there once the last of them, a file,
# names the run's processes, and exits with the script's exit code, or saying which of them outlived it. Its job
# kills all that is left when it ends.
PRESSING = """
import ctypes
from ctypes import wintypes as wt
from runbudget import _platform, _win32 as w
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
job = w.check(w.CreateJobObjectW(None, None), "CreateJobObjectW")
limits = w.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
limits.BasicLimitInformation.LimitFlags = w.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
w.check(
    w.SetInformationJobObject(
        job, w.JobObjectExtendedLimitInformation, ctypes.byref(limits), ctypes.sizeof(limits)
    ),
    "SetInformationJobObject",
)
w.check(
    kernel32.AssignProcessToJobObject(wt.HANDLE(job), wt.HANDLE(w.GetCurrentProcess())),
    "AssignProcessToJobObject",
)
# A console started under one that ignores Ctrl-C ignores it too, until told otherwise.
w.check(kernel32.SetConsoleCtrlHandler(None, False), "SetConsoleCtrlHandler")
held = subprocess.Popen([sys.executable, *sys.argv[1:]])
out = Path(sys.argv[-1])
while held.poll() is None and not (out.exists() and out.read_text()):
    time.sleep(0.05)
pids = list(map(int, out.read_text().split()))
if len(pids) != 2 or held.poll() is not None or not all(map(_platform.started, pids)):
    sys.exit("the run was over before Ctrl-C")
w.check(kernel32.SetConsoleCtrlHandler(None, True), "SetConsoleCtrlHandler")
w.check(kernel32.GenerateConsoleCtrlEvent(signal.CTRL_C_EVENT, 0), "GenerateConsoleCtrlEvent")
code = held.wait()
survivors = [pid for pid in pids if _platform.started(pid)]
sys.exit(f"outlived Ctrl-C: {survivors}" if survivors else code)
"""

REPORT = re.compile(
    r"(?:INFO|ERROR) (?P<name>.+?)(?:: | exited with \d+ after | broke its budget: )(?P<used>[\d_]+) instructions on "
)


def alive(pid):
    """Whether `pid` still runs; a zombie has died."""
    return runbudget._platform.started(pid) is not None


def reports(stderr):
    """{name: instructions} of every run that `stderr` reports."""
    return {match["name"]: int(match["used"]) for match in REPORT.finditer(stderr)}


# A loop of C's that takes no memory, so that no step's price hangs on where a block happens to lie.
STEADY = "import collections, itertools; collections.deque(itertools.repeat(None, {}), 0)"


class Scratch(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.out = self.scratch / "out"

    def script(self, name, body):
        path = self.scratch / name
        path.write_text(PRELUDE + body)
        return path

    def python(self, *arguments, **options):
        """The finished run of Python with `arguments`, which finds runbudget."""
        return subprocess.run(
            [sys.executable, *map(str, arguments)],
            capture_output=True,
            text=True,
            timeout=PATIENCE,
            env={**os.environ, "PYTHONPATH": str(SRC), **options.pop("env", {})},
            **options,
        )

    def assert_dead(self, path):
        """Every process whose pid the file `path` holds has died."""
        for pid in map(int, path.read_text().split()):
            self.assertFalse(alive(pid), pid)


class FakeTree:
    """A run that has retired `count` and exits with `code` once it was waited for as often as `looks` says."""

    def __init__(self, count, final=None, looks=0, code=0):
        self.count, self.last, self.looks, self.returncode = count, final or count, looks, code
        self.env = None

    def start(self, command, cwd, env):
        self.env = env

    def wait(self, timeout):
        self.looks -= 1
        return self.looks < 0

    def instructions(self):
        return self.count

    def final(self):
        return self.last

    def running(self):
        return []

    def kill(self):
        return 0.0

    def close(self):
        pass


class DecisionTest(unittest.TestCase):
    """What the supervisor makes of given counts, on every machine."""

    def supervise(self, tree, measuring=None, **options):
        """What run() reports for a run whose processes are `tree`, with `measuring` naming its measure."""
        stderr = io.StringIO()
        with (
            mock.patch.object(runbudget._platform, "Tree", lambda: tree),
            mock.patch.dict(os.environ, {runbudget.MEASURE: measuring} if measuring else {}),
            contextlib.redirect_stderr(stderr),
        ):
            runbudget.run(["job"], **options)
        return stderr.getvalue()

    def test_a_run_may_take_its_number_with_its_margin_and_not_one_instruction_more(self):
        for options, most in (
            ({"budget": {KEY: 10 * G}}, 14 * G),
            ({"budget": {KEY: 10 * G}, "percent": 50}, 17 * G),
            ({"budget": {KEY: 10 * G}, "extra": 0}, 12 * G),
            ({"limit": {KEY: 10 * G}}, 10 * G),
        ):
            with self.subTest(options):
                self.supervise(FakeTree(Count(most, None)), **options)
                with self.assertRaises(runbudget.BudgetExceeded):
                    self.supervise(FakeTree(Count(most + 1, None)), **options)

    def test_past_a_measured_number_it_may_be_raised_and_past_a_limit_the_run_must_shrink(self):
        for options, advice in (
            (
                {"budget": {KEY: G}},
                r"make it cheaper, or raise the number on purpose: `runbudget measure --` in front of the same ",
            ),
            ({"limit": {KEY: G}}, r"make the run cheaper, .* and leave the limit as it is\.$"),
        ):
            with self.subTest(options), self.assertRaisesRegex(runbudget.BudgetExceeded, advice):
                self.supervise(FakeTree(Count(9 * G, None)), **options)

    def test_a_run_without_a_number_for_this_platform_never_starts(self):
        tree = FakeTree(Count(5, None))
        expected = f"^job has no budget for {KEY}, only for another-platform. Measure it: put `runbudget measure --` in "
        with self.assertRaisesRegex(runbudget.Unchecked, expected):
            self.supervise(tree, budget={"another-platform": G})
        self.assertIsNone(tree.env)

    def test_under_a_measure_no_number_holds_a_run_which_reports_the_new_one_beside_the_old(self):
        measuring = runbudget._token()
        for options, report in (
            (
                {"budget": {KEY: 6 * G}},
                f"job: 9_000_000_000 instructions on {KEY}, was 6_000_000_000 (+50.0%); ",
            ),
            (
                {"limit": {KEY: 6 * G}},
                f"job: 9_000_000_000 instructions on {KEY}, 150% of its limit of 6_000_",
            ),
            ({"budget": {}}, f"job: 9_000_000_000 instructions on {KEY}; "),
        ):
            with self.subTest(options):
                tree = FakeTree(Count(9 * G, None), looks=1)
                self.assertIn(report, self.supervise(tree, measuring, env={"A": "1"}, **options))
                # The runs below it are measured too, whatever environment it was given.
                self.assertEqual(tree.env, {"A": "1", runbudget.MEASURE: measuring})

    def test_a_run_that_failed_is_not_compared_with_its_number(self):
        report = self.supervise(FakeTree(Count(G, None), code=3), budget={KEY: 6 * G})
        self.assertIn("INFO job exited with 3 after 1_000_000_000 instructions", report)
        self.assertNotIn("was", report)

    def test_a_count_that_is_not_the_runs_whole_work_passes_no_run_and_breaks_one_only_as_a_floor(self):
        whole, floor, loose = Count(200, None), Count(200, "shared"), Count(200, "garbled", False)
        for case, tree, limit, error, message in (
            ("short of the limit", FakeTree(floor), 200, runbudget.Unchecked, "^job: shared, so"),
            ("past it all the same", FakeTree(floor), 199, runbudget.BudgetExceeded, "^job broke its budget"),
            ("may be too high", FakeTree(loose, looks=3), 100, runbudget.Unchecked, "^job: garbled, so"),
            ("so at the end", FakeTree(whole, loose, looks=3), 100, runbudget.Unchecked, "^job: garbled, so"),
        ):
            with self.subTest(case), self.assertRaisesRegex(error, message):
                self.supervise(tree, limit={KEY: limit})

    def test_a_run_whose_count_is_lost_is_stopped_at_once_and_one_not_counted_yet_goes_on(self):
        lost = FakeTree(Count(5, "garbled", False), looks=1000)
        with self.assertRaisesRegex(runbudget.Unchecked, "^job: garbled, so the run was stopped unchecked$"):
            self.supervise(lost, limit={KEY: G})
        self.assertEqual(lost.looks, 999)
        self.supervise(FakeTree(Count(0, "nothing yet"), Count(5, None), looks=3), limit={KEY: G})

    def test_a_count_is_read_every_tenth_of_a_second_at_least_however_far_the_limit(self):
        clock, reads = [0.0], [0.0]
        tree = FakeTree(None, final=Count(5, None))

        def wait(timeout):
            clock[0] += timeout
            return clock[0] > 100

        def instructions():
            reads.append(clock[0])
            return Count(5, None)

        tree.wait, tree.instructions = wait, instructions
        with mock.patch.object(runbudget.time, "monotonic", lambda: clock[0]):
            self.supervise(tree, limit={KEY: 10**15})
        gaps = [later - earlier for earlier, later in itertools.pairwise([*reads, clock[0]])]
        self.assertLess(max(gaps), 0.1)

    def test_every_cleanup_step_runs_and_the_last_failure_is_raised_with_the_others_in_its_context(self):
        tree = FakeTree(Count(5, None))
        tree.start = mock.Mock(side_effect=runbudget.Unchecked("start"))
        tree.kill = mock.Mock(side_effect=RuntimeError("kill"))
        tree.close = mock.Mock(side_effect=OSError("close"))
        with self.assertRaises(OSError) as caught:
            self.supervise(tree, budget=ROOMY)
        chain = [caught.exception, caught.exception.__context__, caught.exception.__context__.__context__]
        self.assertEqual(
            list(map(repr, chain)), ["OSError('close')", "RuntimeError('kill')", "Unchecked('start')"]
        )

    def test_a_stop_signal_while_the_run_starts_or_is_killed_ends_this_process_once_it_is_cleaned_up(self):
        for during in ("start", "kill"):
            with self.subTest(during):
                tree, steps = FakeTree(Count(5, None)), []

                def step(name):
                    if name == during:
                        signal.raise_signal(runbudget._STOP)
                    steps.append(name)
                    return 0.0

                tree.start = lambda command, cwd, env: step("start")
                tree.kill = lambda: step("kill")
                tree.close = lambda: step("close")
                with self.assertRaises(SystemExit) as caught:
                    self.supervise(tree, budget=ROOMY)
                self.assertEqual(caught.exception.code, 128 + runbudget._STOP)
                self.assertEqual(steps[-2:], ["kill", "close"])

    def test_arguments_that_hold_a_run_to_nothing_clear_are_refused(self):
        for options in (
            {},
            {"budget": ROOMY, "limit": ROOMY},
            {"budget": {KEY: 0}},
            {"budget": {"another-platform": 1.5}},
            {"budget": ROOMY, "percent": -1},
            {"budget": ROOMY, "percent": float("nan")},
            {"budget": ROOMY, "extra": -1},
            {"limit": ROOMY, "percent": 5},
        ):
            with self.subTest(options), self.assertRaises(ValueError):
                self.supervise(FakeTree(Count(5, None)), **options)


class CarriedOverTest(Scratch):
    """The variables runbudget leaves its own runs, in an environment that outlived them."""

    def stale(self):
        gone = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        started = runbudget._platform.started(gone.pid)
        gone.kill()
        gone.wait()
        return ("", "no process", f"{gone.pid}:{started}", f"{os.getpid()}:1", f"{gone.pid}:None")

    def test_a_script_that_no_living_supervisor_holds_exits_unchecked_before_its_body(self):
        script = self.script("held.py", HELD)
        for token in self.stale():
            with self.subTest(token):
                held = self.python(script, 1000 * G, "exit", "-", env={runbudget.HELD: token})
                self.assertEqual((held.returncode, held.stdout), (runbudget.UNCHECKED, ""), held.stderr)
                self.assertIn(f"ERROR {runbudget.HELD} is ", held.stderr)

    def test_a_run_whose_measure_is_over_fails_instead_of_going_unheld(self):
        for token in self.stale():
            with self.subTest(token), mock.patch.dict(os.environ, {runbudget.MEASURE: token}):
                with self.assertRaisesRegex(runbudget.Unchecked, f"^{runbudget.MEASURE} is "):
                    runbudget.run(["job"], ROOMY)


class CommandLineTest(unittest.TestCase):
    def test_a_command_line_that_holds_a_run_to_nothing_clear_is_a_usage_error(self):
        budget, limit = ["--budget", f"{KEY}=1_000"], ["--limit", f"{KEY}=1_000"]
        for options in (
            [],
            [*budget, *limit],
            [*budget, *budget],
            [*limit, "--limit", "another-platform=5", "--limit", f"{KEY}=2_000"],
            ["--budget", "1000"],
            ["--budget", f"{KEY}=0"],
            [*budget, "--percent", "-1"],
            [*limit, "--percent", "5"],
        ):
            with self.subTest(options), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    command_line.main([*options, "--", "job"])
                self.assertEqual(caught.exception.code, 2)

    def test_a_machine_where_runbudget_cannot_count_exits_unchecked_saying_why(self):
        stderr = io.StringIO()
        with mock.patch("platform.machine", return_value="riscv64"), contextlib.redirect_stderr(stderr):
            code = command_line.main(["--limit", "linux-riscv64=1", "--", "job"])
        self.assertEqual(code, runbudget.UNCHECKED)
        self.assertIn("ERROR runbudget counts instructions on x86_64 and arm64", stderr.getvalue())


# test-skip: perf_event_open is Linux's
@unittest.skipUnless(sys.platform == "linux", "perf_event_open is Linux's")
class LinuxTest(Scratch):
    """What Linux's counters read, and the runs it refuses before they start."""

    def reading(self, value, enabled, running):
        return b"".join(number.to_bytes(8, sys.byteorder) for number in (value, enabled, running))

    def assert_refused(self, expected, *patches):
        command = [sys.executable, "-c", f"open({str(self.out)!r}, 'w').close()"]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with self.assertRaises(runbudget.Unchecked) as caught:
                runbudget.run(command, ROOMY)
        self.assertIn(expected, str(caught.exception))
        self.assertFalse(self.out.exists())

    def test_a_counter_that_ran_all_the_time_counts_whole(self):
        self.assertEqual(runbudget._platform.count(self.reading(5, 100, 100)), Count(5, None))

    def test_a_counter_shared_with_other_perf_users_falls_short(self):
        value, problem, _ = runbudget._platform.count(self.reading(5, 100, 99))
        self.assertEqual(value, 5)
        self.assertIn("counted for 99.0000% of the time its processes ran: the counter was shared", problem)

    def test_a_short_read_or_nothing_counted_falls_short(self):
        self.assertIn("read 16 bytes", runbudget._platform.count(self.reading(5, 100, 100)[:16]).problem)
        self.assertIn("counted nothing", runbudget._platform.count(self.reading(0, 100, 100)).problem)

    def test_a_refused_counter_fails_the_run_before_it_starts_saying_why(self):
        def refused(*arguments):
            ctypes.set_errno(errno.EACCES)
            return -1

        self.assert_refused(
            "failed with EACCES (Permission denied), kernel.perf_event_paranoid ",
            mock.patch.object(runbudget._platform._libc, "syscall", refused),
        )

    def test_a_processor_with_two_kinds_of_core_is_refused_before_the_run_starts(self):
        self.assert_refused(
            "cores of 2 kinds (cpu_atom, cpu_core), and runbudget does not hold runs on such a processor",
            mock.patch.object(runbudget._platform, "_core_pmus", return_value=["cpu_atom", "cpu_core"]),
        )

    def test_a_supervisor_with_children_of_its_own_is_refused_and_leaves_them_be(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assert_refused(f"has children already ({child.pid})")
        self.assertTrue(alive(child.pid))

    def test_a_process_that_ignores_sigchld_is_refused_before_the_run_starts_and_goes_on_ignoring_it(self):
        self.addCleanup(signal.signal, signal.SIGCHLD, signal.signal(signal.SIGCHLD, signal.SIG_IGN))
        self.assert_refused("ignores SIGCHLD")
        self.assertEqual(signal.getsignal(signal.SIGCHLD), signal.SIG_IGN)

    def test_an_exit_code_that_a_sigchld_handler_took_fails_the_run(self):
        previous = signal.signal(signal.SIGCHLD, lambda number, frame: os.waitpid(-1, 0))
        self.addCleanup(signal.signal, signal.SIGCHLD, previous)
        uncounted = mock.patch.object(
            runbudget._platform, "_instruction_counter", lambda: os.open(os.devnull, os.O_RDONLY)
        )
        with uncounted, self.assertRaisesRegex(runbudget.Unchecked, "took the command's exit code"):
            runbudget.run(["sh", "-c", "sleep .05; exit 17"], ROOMY)

    def test_a_sigchld_handler_that_comes_once_the_exit_code_was_read_does_not_change_it(self):
        def read(frame, event, function):
            if event == "c_return" and function.__name__.startswith("wait"):
                signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGCHLD})

        def reap(number, frame):
            if runbudget._platform._children(os.getpid()):
                os.waitpid(-1, os.WNOHANG)

        self.addCleanup(signal.signal, signal.SIGCHLD, signal.signal(signal.SIGCHLD, reap))
        self.addCleanup(
            signal.pthread_sigmask,
            signal.SIG_SETMASK,
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGCHLD}),
        )
        tree = runbudget._platform.Tree()
        self.addCleanup(tree.close)
        with mock.patch.object(runbudget._platform, "_instruction_counter", return_value=None):
            tree.start(["sh", "-c", "exit 17"], None, os.environ)
        self.addCleanup(sys.setprofile, None)
        sys.setprofile(read)
        self.assertTrue(tree.wait(PATIENCE))
        self.assertEqual(tree.returncode, 17)

    def test_a_run_that_left_nothing_is_over_without_a_wait(self):
        tree = runbudget._platform.Tree()
        self.addCleanup(tree.close)
        with mock.patch.object(runbudget._platform.time, "sleep") as sleep:
            tree.kill()
        sleep.assert_not_called()


# test-skip: launchd jobs are macOS's
@unittest.skipUnless(sys.platform == "darwin", "launchd jobs are macOS's")
class MacTest(Scratch):
    def labels(self):
        listed = subprocess.run(["launchctl", "list"], capture_output=True, text=True, check=True).stdout
        return {line.split()[-1] for line in listed.splitlines() if "runbudget." in line}

    def test_a_mac_that_counts_nothing_stops_the_job_before_its_command_and_leaves_nothing(self):
        usage = runbudget._platform._usage

        def counting_nothing(coalition):
            fields = usage(coalition)
            fields[runbudget._platform._CPU_INSTRUCTIONS] = 0
            return fields

        labels, directories = self.labels(), set(Path(tempfile.gettempdir()).glob("runbudget-*"))
        with (
            mock.patch.object(runbudget._platform, "_usage", counting_nothing),
            self.assertRaisesRegex(runbudget.Unchecked, "this Mac counts no instructions"),
        ):
            runbudget.run([sys.executable, "-c", f"open({str(self.out)!r}, 'w').close()"], ROOMY)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.labels(), labels)
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("runbudget-*")), directories)

    def test_a_run_below_counts_live_until_it_is_over_and_is_read_no_more_after(self):
        def usage(instructions):
            fields = [0] * runbudget._platform._USAGE_FIELDS
            fields[runbudget._platform._CPU_INSTRUCTIONS] = instructions
            return fields

        tree = runbudget._platform.Tree()
        self.addCleanup(shutil.rmtree, tree._directory)
        tree._coalition, tree._before = 1, usage(100)
        below = tree._directory / "coalitions" / "2.json"
        registration = {"coalition": 2, "before": usage(10)}
        now = {1: usage(105), 2: usage(17)}
        with mock.patch.object(runbudget._platform, "_usage", now.get):
            below.write_text(json.dumps(registration))
            self.assertEqual(tree.instructions(), Count(5 + 7, None))
            now[2] = None
            below.write_text(json.dumps({**registration, "after": usage(30)}))
            self.assertEqual(tree.instructions(), Count(5 + 20, None))
            below.write_text("read again")
            now[1] = usage(106)
            self.assertEqual(tree.instructions(), Count(6 + 20, None))


# test-skip: this machine counts no instructions; UncountedTest checks that runs fail
@unittest.skipIf(UNCOUNTED, "this machine counts no instructions; UncountedTest checks that runs fail")
class BudgetTest(Scratch):
    """Real processes held to real counts."""

    def run_script(self, body, **options):
        """run() a script given `self.out`: its exit code and what it reported."""
        stderr = io.StringIO()
        command = [sys.executable, str(self.script("command.py", body)), str(self.out)]
        with contextlib.redirect_stderr(stderr):
            code = runbudget.run(command, **{"budget": ROOMY, "name": "job", **options})
        return code, stderr.getvalue()

    def count(self, body):
        """The instructions a run of `body` retired."""
        code, stderr = self.run_script(body)
        self.assertEqual(code, 0, stderr)
        return reports(stderr)["job"]

    def test_counts_add_up_over_a_known_loop_and_over_the_processes_of_a_tree(self):
        def loop(count):
            return STEADY.format(count) + "\n"

        def tree(count):
            return f"for _ in range(2):\n    subprocess.run([sys.executable, '-c', {STEADY.format(count)!r}], check=True)\n"

        n = 10**8
        base, once, thrice = self.count(loop(0)), self.count(loop(n)), self.count(loop(3 * n))
        work = once - base
        self.assertGreater(work, G / 2)
        self.assertLess(abs((thrice - once) / (2 * work) - 1), ADDED_SHIFT, (base, once, thrice))
        bare, full = self.count(tree(0)), self.count(tree(n))
        self.assertLess(abs((full - bare) / (2 * work) - 1), ADDED_SHIFT, (bare, full, work))

    def test_a_busy_machine_leaves_a_count_as_it_is(self):
        work = STEADY.format(2 * 10**8)
        alone = self.count(work)
        # A loop on every processor, started by a process that leaves them, so that none is a child of this one,
        # which supervises.
        spawning = (
            "import subprocess, sys\nfor _ in range(int(sys.argv[1])):\n"
            "    print(subprocess.Popen([sys.executable, '-c', 'while True: pass'], stdout=subprocess.DEVNULL, "
            "stderr=subprocess.DEVNULL).pid)"
        )
        spawner = self.python("-c", spawning, os.cpu_count())
        burners = list(map(int, spawner.stdout.split()))
        try:
            self.assertEqual((spawner.returncode, len(burners)), (0, os.cpu_count()), spawner.stderr)
            crowded = self.count(work)
            self.assertTrue(all(map(alive, burners)))
        finally:
            for burner in burners:
                os.kill(burner, signal.SIGTERM)
            deadline = time.monotonic() + 60
            while any(map(alive, burners)) and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertLess(abs(crowded / alone - 1), BUSY_SHIFT, (alone, crowded))

    # test-skip: `time -l` is macOS's
    @unittest.skipUnless(sys.platform == "darwin", "`time -l` is macOS's")
    def test_a_mac_counts_what_time_counts_for_the_same_process(self):
        """Whatever the work costs this time, both count the same run of it."""
        used = self.scratch / "used"
        command = ["/usr/bin/time", "-l", "-o", str(used), sys.executable, "-c", "sum(range(3 * 10**7))"]
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(runbudget.run(command, ROOMY, name="job"), 0)
        own = int(re.search(r"(\d+)\s+instructions retired", used.read_text())[1])
        # Past the process itself runbudget counts its job and `time`, some 0.03 G.
        beside = reports(stderr.getvalue())["job"] - own
        self.assertTrue(0 < beside < own / 100, (own, beside))

    def test_many_short_processes_are_stopped_by_what_they_retire_together(self):
        with self.assertRaisesRegex(
            runbudget.BudgetExceeded, "^job broke its budget: .* when it was stopped"
        ):
            self.run_script(MANY_SHORT, budget=None, limit={KEY: SMALL})
        self.assertFalse(self.out.exists(), "the run went on past its budget")

    def test_a_command_that_cannot_start_fails_for_that_reason(self):
        with self.assertRaises(OSError):
            runbudget.run([str(self.scratch / "no such command")], ROOMY)

    def test_the_command_line_names_a_command_not_found_or_not_started_in_one_line_and_exits_as_a_shell(self):
        text = self.scratch / "notes.txt"
        text.write_text("not a program\n")
        for command, code in (("no-such-command", 127), (self.scratch / "no such file", 127), (text, 126)):
            for options in (["measure"], ["--budget", f"{KEY}={G}"]):
                with self.subTest(command=command, options=options):
                    done = self.python("-m", "runbudget", *options, "--", command)
                    self.assertEqual((done.returncode, done.stdout), (code, ""), done.stderr)
                    line = rf"^\S+ ERROR {re.escape(str(command))} cannot be started: .+\n\Z"
                    self.assertRegex(done.stderr, line)

    def test_a_command_is_found_in_the_path_of_its_environment_or_from_its_directory_and_nowhere_else(self):
        home = self.scratch / "an environment"
        venv.create(home, symlinks=not WINDOWS)
        programs = Path(home.name, "Scripts" if WINDOWS else "bin")
        code = f"import sys; open({str(self.out)!r}, 'w').write(sys.prefix)"

        def run(command, path):
            env = {**os.environ, "PATH": str(path)}
            with contextlib.redirect_stderr(io.StringIO()):
                runbudget.run([str(command), "-c", code], ROOMY, cwd=self.scratch, env=env)

        for command, path in (
            ("python", self.scratch / programs),
            (programs / "python", self.scratch),
        ):
            with self.subTest(command=command, path=path):
                run(command, path)
                prefix = self.out.read_text()
                self.assertTrue(home.samefile(prefix), prefix)
                self.out.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "'python'"):
            run("python", self.scratch)
        self.assertFalse(self.out.exists())

    def test_processes_deaf_to_the_stop_signal_or_in_a_session_of_their_own_are_killed_after_the_grace(self):
        with self.assertRaises(runbudget.BudgetExceeded):
            self.run_script(DEAF_LAUNCHER, budget=None, limit={KEY: SMALL})
        self.assert_dead(self.out)

    def test_a_launcher_removes_its_temporary_files_in_the_grace(self):
        with self.assertRaises(runbudget.BudgetExceeded):
            self.run_script(TIDY_LAUNCHER, budget=None, limit={KEY: SMALL})
        self.assertFalse(Path(self.out.read_text()).exists())

    def test_an_orphan_left_running_is_named_and_killed(self):
        code, stderr = self.run_script(ORPHANING)
        self.assertEqual(code, 0)
        self.assertIn("WARN job exited and left these running, which are killed now:\n", stderr)
        self.assert_dead(self.out)

    def test_hold_runs_the_script_once_with_no_input_and_passes_on_its_exit_code(self):
        script = self.script("held.py", HELD)
        held = self.python(script, 1000 * G, "exit", "-", input="typed")
        self.assertEqual((held.returncode, held.stdout), (3, "past hold() \n"), held.stderr)
        self.assertEqual(list(reports(held.stderr)), [f"held.py {1000 * G} exit -"])
        if not WINDOWS:
            killed = self.python(script, 1000 * G, "die", "-")
            self.assertEqual(killed.returncode, 128 + signal.SIGKILL, killed.stderr)

    def test_a_script_gone_when_hold_starts_it_again_fails_and_one_in_a_file_may_be_the_input_too(self):
        body = f"import runbudget\nrunbudget.hold(limit={ROOMY})\nprint('ran')\n"
        for arguments, reason in (
            ([], "which cannot be read twice"),
            (["-"], "which cannot be read twice"),
            (["-c", "import sys; exec(sys.stdin.read())"], "before it reached hold()"),
        ):
            with self.subTest(arguments):
                held = self.python(*arguments, input=body)
                self.assertEqual((held.returncode, held.stdout), (runbudget.UNCHECKED, ""), held.stderr)
                self.assertIn(reason, held.stderr)
        script = self.script("held.py", body)
        with script.open() as itself:
            held = self.python(script, stdin=itself)
        self.assertEqual((held.returncode, held.stdout), (0, "ran\n"), held.stderr)

    def test_ctrl_c_kills_the_run_with_everything_below_it(self):
        command = [str(self.script("held.py", HELD)), str(1000 * G), "hang", str(self.out)]
        options = {}
        if WINDOWS:
            # Ctrl-C reaches every process of a console, these tests as well, so the run gets a console of its own.
            command.insert(0, str(self.script("pressing.py", PRESSING)))
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        supervisor = subprocess.Popen(
            [sys.executable, *command], stderr=subprocess.PIPE, text=True, **options
        )
        self.addCleanup(supervisor.kill)
        if not WINDOWS:
            deadline = time.monotonic() + 60
            while not (self.out.exists() and self.out.read_text()) and time.monotonic() < deadline:
                time.sleep(0.05)
            supervisor.send_signal(signal.SIGINT)
        _, stderr = supervisor.communicate(timeout=PATIENCE)
        self.assertEqual(supervisor.returncode, 128 + signal.SIGINT, stderr)
        self.assert_dead(self.out)

    def test_nested_holds_count_each_level_once_and_the_innermost_breaks_its_own_limit(self):
        script = self.script("held.py", HELD)
        inner = [SMALL, "burn", self.out]
        middle = [1000 * G, "nest", "-", script, *inner]
        outer = [1000 * G, "nest", "-", script, *middle]
        held = self.python(script, *outer)
        self.assertEqual(held.returncode, runbudget.BROKE, held.stderr)
        self.assert_dead(self.out)
        used = reports(held.stderr)
        names = [" ".join(map(str, ["held.py", *level])) for level in (inner, middle, outer)]
        self.assertEqual(list(used), names, held.stderr)
        self.assertGreater(used[names[0]], SMALL)
        # Each level adds Python's start and a supervisor's work: counted twice, the innermost would add SMALL again.
        for below, above in itertools.pairwise(names):
            self.assertGreater(used[above], used[below])
            self.assertLess(used[above] - used[below], SMALL)

    def test_an_outer_limit_breaks_on_the_work_of_a_run_below_that_keeps_its_own_and_kills_it(self):
        script = self.script("held.py", HELD)
        held = self.python(script, SMALL, "nest", "-", script, 1000 * G, "burn", self.out)
        self.assertEqual(held.returncode, runbudget.BROKE, held.stderr)
        self.assertIn(f"ERROR held.py {SMALL} nest - ", held.stderr)
        self.assert_dead(self.out)

    def test_the_number_measure_prints_holds_the_same_command_and_stops_a_dearer_one(self):
        def held(number, count):
            code = f"print('said'); sum(range({count}))"
            return ["-m", "runbudget", "--budget", f"{KEY}={number}", "--", sys.executable, "-c", code]

        measured = self.python("-m", "runbudget", "measure", "--", sys.executable, *held(1, 10**7))
        self.assertEqual((measured.returncode, measured.stdout), (0, "said\n"), measured.stderr)
        number = re.search(rf": ([\d_]+) instructions on {KEY}, was 1 \(", measured.stderr)[1]
        for count, code in ((10**7, 0), (10**8, runbudget.BROKE)):
            done = self.python(*held(number, count))
            self.assertEqual(done.returncode, code, done.stderr)


# test-skip: this machine counts instructions; BudgetTest holds runs to budgets
@unittest.skipUnless(UNCOUNTED, "this machine counts instructions; BudgetTest holds runs to budgets")
class UncountedTest(Scratch):
    """Where instructions cannot be counted, every way into runbudget fails before the command, saying why."""

    def test_run_raises_unchecked(self):
        with self.assertRaises(runbudget.Unchecked) as caught, contextlib.redirect_stderr(io.StringIO()):
            runbudget.run([sys.executable, "-c", f"open({str(self.out)!r}, 'w').close()"], ROOMY)
        self.assertIn(UNCOUNTED, str(caught.exception))
        self.assertFalse(self.out.exists())

    def test_hold_the_command_line_and_measure_exit_unchecked(self):
        command = ["--", sys.executable, "-c", "print('ran')"]
        for arguments in (
            [self.script("held.py", HELD), 1000 * G, "exit", "-"],
            ["-m", "runbudget", "--limit", f"{KEY}={1000 * G}", *command],
            ["-m", "runbudget", "measure", *command],
        ):
            with self.subTest(arguments):
                done = self.python(*arguments)
                self.assertEqual((done.returncode, done.stdout), (runbudget.UNCHECKED, ""), done.stderr)
                self.assertIn(UNCOUNTED, done.stderr)


if __name__ == "__main__":
    unittest.main()
