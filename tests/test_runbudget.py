"""runbudget on given counts and on real processes: `uv run --locked python -m unittest discover -s tests -v`.

BudgetTest needs this machine to count instructions and fails where it does not, unless RUNBUDGET_TEST_UNCOUNTED
says why it cannot: then a real run must fail for that reason instead.
"""

import _thread
import contextlib
import ctypes
import errno
import functools
import io
import itertools
import json
import mmap
import os
import re
import shutil
import signal
import socket
import struct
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
from runbudget._common import Count, Process

if sys.platform != "win32":
    import resource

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
STOPS = (signal.SIGBREAK,) if WINDOWS else (signal.SIGTERM, signal.SIGHUP)

# These tests may run under a measure, which would keep their runs from breaking any budget.
os.environ.pop(runbudget.MEASURE, None)
# Unlike nohup's SIG_IGN, a Python handler resets to the default on exec.
if not WINDOWS and signal.getsignal(signal.SIGHUP) == signal.SIG_IGN:
    signal.signal(signal.SIGHUP, lambda number, frame: None)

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

PARENT = """
child = subprocess.Popen(HANG)
Path(sys.argv[1]).write_text(str(child.pid))
child.wait()
"""

# among.py OUT GO COMMAND...: exiting on a signal or when GO appears closes COMMAND's stdin pipe.
AMONG = """
first, asked, last = [
    subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) for command in (HANG, sys.argv[3:], HANG)
]
Path(sys.argv[1]).write_text(f"{asked.pid} {os.getpid()} {first.pid} {last.pid} named")
while not Path(sys.argv[2]).exists():
    time.sleep(0.05)
"""

# stops.py STOPS: an empty file means the handler is ready. Cleanup takes half a second to expose repeat signals.
COUNTING_STOPS = """
stops = []
signal.signal(signal.SIGTERM, lambda number, frame: stops.append(number))
Path(sys.argv[1]).touch()
while not stops:
    time.sleep(0.01)
time.sleep(0.5)
Path(sys.argv[1]).write_text(str(len(stops)))
"""

# refusing.py OUT ARGUMENT...: run the CLI as if it lacked permission to signal the PID in OUT.
REFUSING = f"""
sys.path.insert(0, {str(Path(__file__).parent)!r})
import test_runbudget as tests
case = tests.MacTest() if sys.platform == "darwin" else tests.LinuxTest()
case.out = Path(sys.argv[1])
with case.counting(), case.refusing():
    sys.exit(tests.command_line.main(sys.argv[2:]))
"""

# reusing.py REFUSING OUT MADE: after a nested run ends, make a directory at the path of its own and name it in MADE.
REUSING = """
show = ["sh", "-c", 'echo "$RUNBUDGET_OUTER"']
nested = subprocess.run([sys.executable, *sys.argv[1:3], "measure", "--", *show], stdout=subprocess.PIPE, text=True)
made = Path(nested.stdout.strip().split(os.pathsep)[-1])
made.mkdir()
(made / "file").touch()
Path(sys.argv[3]).write_text(str(made))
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
if mode == "tidy":
    try:
        out.write_text("at work")
        while True:
            time.sleep(0.05)
    finally:
        time.sleep(0.5)
        out.write_text("tidied")
if mode == "run":
    # After run() stops with the script, another stop must not interrupt the script's cleanup.
    working = "import sys, time; open(sys.argv[1], 'w').write('at work'); time.sleep(600)"
    try:
        runbudget.run([sys.executable, "-c", working, str(out)], limit={runbudget.platform_key(): int(sys.argv[1])})
    finally:
        signal.raise_signal(STOP)
        out.write_text("tidied")
if mode == "await":
    out.write_text("waiting")
    while out.exists():
        time.sleep(0.05)
    sys.exit(3)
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

    def await_out(self):
        """Wait up to a minute for the run to write something to `self.out`."""
        deadline = time.monotonic() + 60
        while not (self.out.exists() and self.out.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)

    def assert_dead(self, path):
        """Every process whose pid the file `path` holds has died."""
        for pid in map(int, path.read_text().split()):
            self.assertFalse(alive(pid), pid)


class FakeTree:
    """A run that has retired `count` and exits with `code` once it was waited for as often as `looks` says."""

    def __init__(self, count, final=None, looks=0, code=0):
        self.count, self.last, self.looks, self.returncode = count, final or count, looks, code
        self.env = None

    def start(self, command, cwd, env, act):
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
        lost = Count(200, "sudo", lost=True)
        breach = "^job broke its budget: {}200 instructions on .* wall. {}Its limit"
        at_least = functools.partial(breach.format, "at least ")
        for case, tree, limit, error, message in (
            ("complete count", FakeTree(whole), 199, runbudget.BudgetExceeded, breach.format("", "")),
            ("at the limit", FakeTree(floor), 200, runbudget.Unchecked, "^job: shared, so"),
            (
                "lower bound above the limit",
                FakeTree(floor),
                199,
                runbudget.BudgetExceeded,
                at_least("The count is a lower bound: shared. "),
            ),
            ("lost at the limit", FakeTree(lost), 200, runbudget.Unchecked, "^job: sudo, so"),
            (
                "counter lost over budget",
                FakeTree(lost, looks=3),
                199,
                runbudget.BudgetExceeded,
                at_least("The count is a lower bound: sudo. "),
            ),
            ("may be too high", FakeTree(loose, looks=3), 100, runbudget.Unchecked, "^job: garbled, so"),
            ("so at the end", FakeTree(whole, loose, looks=3), 100, runbudget.Unchecked, "^job: garbled, so"),
        ):
            with self.subTest(case), self.assertRaisesRegex(error, message):
                self.supervise(tree, limit={KEY: limit})

    def test_a_run_whose_count_is_lost_is_stopped_at_once_and_one_not_counted_yet_goes_on(self):
        for count in (Count(5, "garbled", False), Count(5, "sudo", lost=True), Count(0, "sudo", lost=True)):
            with self.subTest(count):
                tree = FakeTree(count, looks=1000)
                expected = f"^job: {count.problem}, so the run was stopped unchecked$"
                with self.assertRaisesRegex(runbudget.Unchecked, expected):
                    self.supervise(tree, limit={KEY: G})
                self.assertEqual(tree.looks, 999)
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

    def test_stop_error_includes_a_breach_only_if_already_proven(self):
        past = Count(200, None)
        signalled = FakeTree(past, looks=3)
        signalled.wait = lambda timeout: signal.raise_signal(runbudget._STOP)
        broke = (
            f". The run also exceeded its budget: at least 200 instructions on {KEY}. Its limit of 100 is "
        )
        for case, tree, proven in (
            ("over budget while running", FakeTree(past, looks=3), True),
            ("over budget at exit", FakeTree(past), True),
            ("an undercount already over budget", FakeTree(Count(200, "shared"), looks=3), True),
            ("a count that may be too high", FakeTree(Count(200, "garbled", False), looks=3), False),
            ("a stop signal", signalled, False),
            ("only the final count exceeds the limit", FakeTree(Count(5, None), final=past), False),
        ):
            tree.kill = mock.Mock(side_effect=runbudget.Unchecked("still running: 7 sh"))
            with self.subTest(case):
                with self.assertRaises(runbudget.Unchecked) as caught:
                    self.supervise(tree, limit={KEY: 100})
                error = str(caught.exception)
                self.assertTrue(error.startswith("job: still running: 7 sh"), error)
                self.assertEqual(broke in error, proven, error)

    def test_leftovers_are_reported_after_cleanup_and_a_stop_signal_cuts_the_report_short(self):
        steps, tree = [], FakeTree(Count(5, None))
        tree.running = lambda: [Process(7, 1, 0.0, "left")]
        tree.kill = lambda: steps.append("kill") or 0.0
        tree.close = lambda: steps.append("close")

        def log(level, message):
            steps.append(level)
            signal.raise_signal(runbudget._STOP)
            steps.append("reported")

        with mock.patch.object(runbudget, "log", log), self.assertRaises(SystemExit) as caught:
            self.supervise(tree, limit={KEY: G})
        self.assertEqual(steps, ["kill", "close", "WARN"])
        self.assertEqual(caught.exception.code, 128 + runbudget._STOP)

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


class StoppedTree(FakeTree):
    """An over-budget run that records its steps. `raising` maps steps to signals. The step named `failing`
    fails after sending its signal, if any."""

    def __init__(self, raising, failing):
        super().__init__(Count(9 * G, None), looks=1)
        self.raising, self.failing, self.steps = raising, failing, []

    def step(self, name):
        self.steps.append(name)
        if name in self.raising:
            signal.raise_signal(self.raising[name])
        if name == self.failing:
            raise RuntimeError(name)

    def start(self, command, cwd, env, act):
        act()
        self.step("start")

    def wait(self, timeout):
        self.step("wait")
        return super().wait(timeout)

    def kill(self):
        self.step("kill")
        return 0.0

    def close(self):
        self.step("close")


class SignalTest(Scratch):
    """Inject signals at Python function entry and around C calls. The caller's handlers record stop signals
    that arrive outside supervision."""

    def setUp(self):
        super().setUp()
        self.reached = []
        self.handlers = dict.fromkeys(STOPS, lambda number, frame: self.reached.append(number))
        self.handlers[signal.SIGINT] = signal.default_int_handler
        for number in self.handlers:
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        self.ways = {
            "run()": lambda: runbudget.run(["job"], limit={KEY: G}),
            "command line": lambda: self.finish(command_line._supervise),
            "hold()": lambda: self.finish(lambda command, budget: runbudget._start_again(budget)),
        }

    def finish(self, supervise):
        _, breach = supervise(["job"], runbudget._Budget(None, {KEY: G}))
        raise runbudget.BudgetExceeded(breach)

    def at_every_moment(self, way, strike, check, raising=(), failing=None):
        """Repeat `way` with `strike` at each profile event in turn. Pass the steps and exception to `check`.
        `raising` and `failing` control StoppedTree."""

        def profile(frame, event, argument):
            if event != "return" and frame is not here and frame.f_code.co_filename in ours:
                if next(passed) == moment:
                    sys.setprofile(None)
                    # Keep the loop in C so all signals are pending before Python handles the first.
                    list(map(_thread.interrupt_main, strike))

        def tree():
            made = StoppedTree(raising, failing)
            made.steps = steps
            return made

        here, ours = sys._getframe(), (runbudget.__file__, __file__)
        for moment in itertools.count():
            passed, steps = itertools.count(), []
            for number, handler in self.handlers.items():
                signal.signal(number, handler)
            self.reached.clear()
            with (
                self.subTest(way=way, strike=strike, raising=raising, failing=failing, moment=moment),
                mock.patch.object(tempfile, "tempdir", str(self.scratch)),
                mock.patch.object(runbudget._platform, "Tree", tree),
            ):
                with self.assertRaises(BaseException) as caught:
                    sys.setprofile(profile)
                    try:
                        self.ways[way]()
                    finally:
                        sys.setprofile(None)
                if next(passed) <= moment:
                    # Catch a profiler that misses the run.
                    self.assertGreater(moment, 30)
                    return
                left = list(self.scratch.iterdir())
                for path in left:
                    path.unlink()
                check(steps, caught.exception)
                self.assertEqual(left, [])
                for number in STOPS:
                    self.reached.clear()
                    signal.raise_signal(number)
                    self.assertEqual(self.reached, [number], "the caller's signal handler was not restored")

    def assert_stopped(self, error, numbers):
        """Expect SystemExit for one of `numbers` unless the caller caught a stop signal."""
        if not self.reached:
            self.assertIsInstance(error, SystemExit)
            self.assertIn(error.code, [128 + number for number in numbers])

    def test_single_and_paired_signals_never_skip_cleanup(self):
        every = (*STOPS, signal.SIGINT)
        for way, strike in itertools.product(
            self.ways, [*((number,) for number in every), *itertools.combinations(every, 2)]
        ):

            def check(steps, error):
                if steps:
                    self.assertEqual(steps[-2:], ["kill", "close"])
                    self.assertEqual(steps.count("kill"), 1)
                if strike != (signal.SIGINT,):
                    self.assert_stopped(error, strike)
                elif way == "run()" or not isinstance(error, SystemExit):
                    self.assertIsInstance(error, KeyboardInterrupt)

            self.at_every_moment(way, strike, check)

    def test_stop_signals_take_priority_over_ctrl_c_in_either_order(self):
        for number in STOPS:

            def check(steps, error):
                if number in strike or "wait" in steps:
                    self.assert_stopped(error, (number,))

            for strike, raising in (
                ((number,), {"wait": signal.SIGINT}),
                ((number,), {"kill": signal.SIGINT}),
                ((signal.SIGINT,), {"wait": number}),
            ):
                self.at_every_moment("run()", strike, check, raising)

    def test_stop_signals_do_not_hide_kill_or_close_errors(self):
        for way, number, failing in itertools.product(self.ways, STOPS, ("kill", "close")):

            def check(steps, error):
                self.assertEqual(repr(error), f"RuntimeError('{failing}')")
                self.assertEqual(steps[-2:], ["kill", "close"])

            self.at_every_moment(way, (number,), check, failing=failing)

    def test_the_callers_handler_gets_each_ctrl_c_and_the_run_still_exceeds_its_budget(self):
        pressed = []
        self.handlers[signal.SIGINT] = lambda number, frame: pressed.append(number)

        def check(steps, error):
            came = len(pressed)
            pressed.clear()
            self.assertIsInstance(error, runbudget.BudgetExceeded)
            self.assertEqual(came, 2)

        self.at_every_moment("run()", (signal.SIGINT,), check, raising={"kill": signal.SIGINT})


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


class RefusalTest:
    """Simulate permission errors and counts so real processes need neither sudo nor hardware counters."""

    # The signals to deny, or None for all.
    denied = None

    def end_run(self, expected, ending, *command, denied=None, ready=None):
        """Once the children have started and `ready` (if given) exists, exceed the budget, send SIGTERM to
        runbudget or let among.py exit. Simulate permission errors only for signals in `denied` (default: all)
        sent to `command`. Return the error message, the command's PID and the PIDs alive before test cleanup."""
        self.denied = denied
        go = self.scratch / "go"
        for path in (go, self.out):
            path.unlink(missing_ok=True)

        def instructions(tree):
            if not (self.out.exists() and self.out.read_text().endswith("named")):
                return Count(1, None)
            if ready and not ready.exists():
                return Count(1, None)
            if ending == "stopped":
                signal.raise_signal(signal.SIGTERM)
            if ending == "exits":
                go.touch()
            return Count(2 * G if ending == "past" else 1, None)

        script = [sys.executable, str(self.script("among.py", AMONG)), str(self.out), str(go), *command]
        tree = runbudget._platform.Tree
        try:
            with (
                self.counting(),
                self.refusing(),
                mock.patch.multiple(tree, instructions=instructions, final=lambda tree: Count(2 * G, None)),
                self.assertRaises(expected) as caught,
            ):
                runbudget.run(script, limit={KEY: G}, name="job")
        finally:
            pids = list(map(int, self.out.read_text().split()[:-1]))
            left = [pid for pid in pids if alive(pid)]
            for pid in left:
                os.kill(pid, signal.SIGKILL)
            # On Linux the supervisor must reap any orphans it adopted.
            while sys.platform == "linux" and runbudget._platform._children(os.getpid()):
                os.waitpid(-1, 0)
        return str(caught.exception), pids[0], left

    def is_refused(self, pid, number):
        """The first PID in `self.out` identifies the command under test."""
        return str(pid) == self.out.read_text().split()[0] and (self.denied is None or number in self.denied)

    def assert_only_survivor(self, error, refused, left, used=None):
        broke = rf"\. The run also exceeded its budget: at least {used:_} instructions on " if used else "$"
        self.assertRegex(
            error, rf"^job: permission denied when sending SIGKILL\. Still running: {refused} sleep{broke}"
        )
        self.assertEqual(left, [refused])

    def test_runbudget_stops_the_other_processes_and_names_the_survivor_in_unchecked(self):
        for ending in ("past", "stopped", "exits"):
            with self.subTest(ending), mock.patch.object(runbudget, "GRACE", 0.2):
                ended = self.end_run(runbudget.Unchecked, ending, "sleep", "600")
                self.assert_only_survivor(*ended, used=2 * G if ending == "past" else None)

    def test_sigkill_still_stops_the_process_when_sigterm_is_denied(self):
        denied = {signal.SIGTERM}
        error, _, left = self.end_run(runbudget.BudgetExceeded, "past", "sleep", "600", denied=denied)
        self.assertIn("broke its budget", error)
        self.assertEqual(left, [])

    def test_when_sigcont_is_denied_the_process_gets_one_sigterm_and_time_to_clean_up(self):
        stops = self.scratch / "stops"
        command = [sys.executable, str(self.script("stops.py", COUNTING_STOPS)), str(stops)]
        denied = {signal.SIGCONT}
        _, _, left = self.end_run(runbudget.BudgetExceeded, "past", *command, denied=denied, ready=stops)
        self.assertEqual(stops.read_text(), "1")
        self.assertEqual(left, [])

    def test_children_missed_on_the_first_scan_are_killed_before_reporting_the_survivor(self):
        looking = "_walk" if sys.platform == "linux" else "_members"
        look, looks = getattr(runbudget._platform.Tree, looking), itertools.count()

        def missing_once(tree):
            found = look(tree)
            return found if next(looks) else [one for one in found if self.is_refused(one[0], None)]

        with (
            mock.patch.object(runbudget, "GRACE", 0),
            mock.patch.object(runbudget._platform.Tree, looking, missing_once),
        ):
            self.assert_only_survivor(*self.end_run(runbudget.Unchecked, "stopped", "sleep", "600"))

    def test_single_and_nested_runs_report_survivors_and_remove_temporary_directories(self):
        run = [sys.executable, self.script("refusing.py", REFUSING), self.out, "measure", "--"]
        report = self.scratch / "report"
        # The surviving sleep is either the command itself or its child.
        scripts = ('echo $$ > "$0"; exec sleep 600', 'sleep 600 & echo $! > "$0"; wait')
        for runs, script in itertools.product((1, 2), scripts):
            command = ["sh", "-c", script, self.out]
            with self.subTest(runs=runs, script=script):
                self.out.unlink(missing_ok=True)
                with report.open("w") as output:
                    supervisor = subprocess.Popen(
                        list(map(str, [*run * runs, *command])),
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=output,
                        env={**os.environ, "PYTHONPATH": str(SRC), "TMPDIR": str(self.scratch)},
                    )
                self.addCleanup(supervisor.wait)
                self.addCleanup(supervisor.kill)
                self.await_out()
                refused = int(self.out.read_text())
                self.addCleanup(os.kill, refused, signal.SIGKILL)
                supervisor.send_signal(signal.SIGTERM)
                self.assertEqual(supervisor.wait(PATIENCE), runbudget.UNCHECKED, report.read_text())
                self.assertRegex(
                    report.read_text(), rf"denied when sending SIGKILL\. Still running: {refused} sleep\n\Z"
                )
                self.assertTrue(alive(refused))
                self.assertEqual(list(self.scratch.glob("runbudget-*")), [])

    def test_denied_signals_do_not_mask_a_budget_breach_if_the_process_exits_on_its_own(self):
        leaving = [sys.executable, "-c", "import sys, time; sys.stdin.read(); time.sleep(0.5)"]
        error, _, left = self.end_run(runbudget.BudgetExceeded, "past", *leaving)
        self.assertIn("broke its budget", error)
        self.assertEqual(left, [])


# test-skip: perf_event_open is Linux's
@unittest.skipUnless(sys.platform == "linux", "perf_event_open is Linux's")
class LinuxTest(RefusalTest, Scratch):
    """What Linux's counters read, and the runs it refuses before they start."""

    def counting(self):
        return mock.patch.object(
            runbudget._platform, "_instruction_counter", lambda: os.open(os.devnull, os.O_RDONLY)
        )

    def refusing(self):
        send = signal.pidfd_send_signal

        def refuse(pidfd, number):
            held = Path(f"/proc/self/fdinfo/{pidfd}").read_text()
            if self.is_refused(re.search(r"^Pid:\s+(\d+)$", held, re.MULTILINE)[1], number):
                raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
            send(pidfd, number)

        return mock.patch.object(signal, "pidfd_send_signal", refuse)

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
        count = runbudget._platform.count(self.reading(5, 100, 99))
        self.assertEqual(count.value, 5)
        self.assertIn(
            "counted for 99.0000% of the time its processes ran: the counter was shared", count.problem
        )

    def test_a_short_read_or_nothing_counted_falls_short(self):
        self.assertIn("read 16 bytes", runbudget._platform.count(self.reading(5, 100, 100)[:16]).problem)
        self.assertIn("counted nothing", runbudget._platform.count(self.reading(0, 100, 100)).problem)

    def counting_anywhere(self):
        """Linux detaches the software task clock on the same execs as the hardware instruction counter."""
        clock = {"_PERF_TYPE_HARDWARE": 1, "_PERF_COUNT_HW_INSTRUCTIONS": 1} if UNCOUNTED else {}
        return mock.patch.multiple(runbudget._platform, **clock) if clock else contextlib.nullcontext()

    def confine(self, cpu):
        self.addCleanup(os.sched_setaffinity, 0, os.sched_getaffinity(0))
        os.sched_setaffinity(0, {cpu})

    def run_shell(self, mode, script, before=""):
        """Run `before` in the Python parent, then `script` in a copy of sh with permissions `mode`."""
        shell = self.scratch / "copied-shell"
        if not shell.exists():
            shutil.copyfile(shutil.which("sh"), shell)
        shell.chmod(mode)
        start = f"import os, signal, subprocess, sys\n{before}\nsubprocess.run(sys.argv[1:])"
        with contextlib.redirect_stderr(io.StringIO()), self.counting_anywhere():
            return runbudget.run([sys.executable, "-c", start, shell, "-c", script], ROOMY, name="job")

    def assert_lost(self, *arguments, end="(is not checked|was stopped unchecked)"):
        # An execute-only shell triggers the same counter loss as sudo unless the user can still read it.
        with self.assertRaisesRegex(
            runbudget.Unchecked,
            f"^job: Linux stopped counting instructions at copied-shell .*, so the run {end}$",
        ):
            self.run_shell(0o111, *arguments)

    def test_an_unreadable_shell_fails_the_run_even_for_a_no_op(self):
        for script in (":", "i=0; while [ $i -lt 9999 ]; do i=$((i + 1)); done"):
            with self.subTest(script):
                self.assert_lost(script)
                self.assertEqual(self.run_shell(0o755, script), 0)

    def test_counter_loss_fails_the_run_after_a_cpu_affinity_change(self):
        cpus = sorted(os.sched_getaffinity(0))
        self.confine(cpus[0])
        self.assert_lost(":", f"os.sched_setaffinity(0, {{{cpus[-1]}}})")

    def test_verifying_a_run_on_one_cpu_requires_monitoring_that_cpu(self):
        cpu = min(os.sched_getaffinity(0))
        self.confine(cpu)
        with mock.patch.object(runbudget._platform, "_cpus", return_value=[cpu]):
            self.assertEqual(self.run_shell(0o755, ":"), 0)
        # Without process records we cannot tell whether the shell lost its counter.
        for mode in (0o755, 0o111):
            with (
                self.subTest(oct(mode)),
                mock.patch.object(runbudget._platform, "_cpus", return_value=[]),
                self.assertRaisesRegex(runbudget.Unchecked, "^job: the run used an unmonitored CPU"),
            ):
                self.run_shell(mode, ":")

    def test_even_a_brief_move_to_an_unmonitored_cpu_leaves_the_count_unverified(self):
        cpus = sorted(os.sched_getaffinity(0))
        if len(cpus) < 2:
            # test-skip: only one CPU is available, so the process cannot switch CPUs
            self.skipTest("only one CPU is available, so the process cannot switch CPUs")
        first, last = {cpus[0]}, {cpus[-1]}
        away = f"os.sched_setaffinity(0, {last})"
        back = f"{away}; sum(range(10**5)); os.sched_setaffinity(0, {first})"
        self.confine(cpus[0])
        for case, watched, before, unwatched in (
            ("moved", first, away, True),
            ("moved and came back", first, back, True),
            ("moved to another watched CPU", first | last, away, False),
        ):
            # On the round trip, keep the shell readable to rule out counter loss as the cause of failure.
            mode = 0o111 if case == "moved" else 0o755
            with (
                self.subTest(case),
                mock.patch.object(runbudget._platform, "_cpus", return_value=watched),
                self.assertRaisesRegex(
                    runbudget.Unchecked, "^job: the run used an unmonitored CPU where Linux may have stopped"
                )
                if unwatched
                else contextlib.nullcontext(),
            ):
                self.assertEqual(self.run_shell(mode, ":", before), 0)

    def test_a_count_from_an_unmonitored_cpu_can_still_prove_a_breach(self):
        with (
            self.counting_anywhere(),
            mock.patch.object(runbudget._platform, "_cpus", return_value=[]),
            self.assertRaisesRegex(
                runbudget.BudgetExceeded,
                "budget: at least .* The count is a lower bound: the run used an unmonitored CPU",
            ),
        ):
            runbudget.run([sys.executable, "-c", "while True: pass"], limit={KEY: G})

    def test_counter_loss_fails_the_run_even_if_the_parent_ignores_sigchld(self):
        self.assert_lost(":", "signal.signal(signal.SIGCHLD, signal.SIG_IGN)")

    def test_counter_loss_stops_a_running_command(self):
        self.assert_lost("sleep 600", end="was stopped unchecked")

    def test_counter_loss_is_known_once_a_command_that_left_a_process_exits(self):
        """If kill() then fails, its error needs the reason."""
        shell = self.scratch / "unreadable-shell"
        shutil.copyfile(shutil.which("sh"), shell)
        shell.chmod(0o111)
        with self.counting_anywhere():
            tree = runbudget._platform.Tree()
            self.addCleanup(tree.close)
            self.addCleanup(tree.kill)
            tree.start(["sh", "-c", f"{shell} -c 'sleep 600 &'"], None, os.environ, lambda: None)
        # The command may be over before the first pass.
        os.waitid(os.P_PID, tree.child.pid, os.WEXITED | os.WNOWAIT)
        self.assertTrue(tree.wait(PATIENCE))
        self.assertTrue(tree.instructions().lost)

    def test_too_few_file_descriptors_fail_the_run_before_it_starts_saying_why(self):
        limits = resource.getrlimit(resource.RLIMIT_NOFILE)
        self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, limits)
        free = os.open(os.devnull, os.O_RDONLY)
        os.close(free)
        cpus = len(runbudget._platform._cpus())
        # On glibc, close_fds=False lets Popen start a command with fewer descriptors than kill() needs.
        spawning = functools.partial(subprocess.Popen, close_fds=False)
        # Room left after the counter and timer, before opening one buffer per CPU.
        for room, reason in (
            (-1, "open the perf timer"),
            (0, "open the perf buffer"),
            (cpus - 1, "open the perf buffer"),
            (cpus, "start the"),
            (cpus + 1, "start the"),
            (cpus + 2, "start the"),
        ):
            with self.subTest(room):
                resource.setrlimit(resource.RLIMIT_NOFILE, (free + 2 + room, limits[1]))
                self.assert_refused(
                    f"cannot {reason}",
                    self.counting_anywhere(),
                    mock.patch.object(subprocess, "Popen", spawning),
                )
        with self.subTest("just enough"), self.counting_anywhere():
            resource.setrlimit(resource.RLIMIT_NOFILE, (free + 2 + cpus + 3, limits[1]))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(runbudget.run(["sh", "-c", "sleep 600 & :"], ROOMY), 0)
            self.assertIn("left these running, which were killed", stderr.getvalue())

    def test_a_refused_change_of_cpus_fails_the_run_before_it_starts_saying_why(self):
        refused = mock.patch.object(os, "sched_setaffinity", side_effect=PermissionError(1, "refused"))
        self.assert_refused(
            "the command could switch to: [Errno 1] refused", self.counting_anywhere(), refused
        )

    def test_a_perf_buffer_overflow_leaves_the_run_unchecked_even_without_a_lost_record(self):
        platform, go = runbudget._platform, self.scratch / "go"
        # Each subshell adds a 40-byte FORK and a 40-byte EXIT to the same ring.
        self.confine(min(os.sched_getaffinity(0)))
        for case, full in (("at the end", True), ("with records to follow", False)):
            self.out.unlink(missing_ok=True)
            with (
                self.subTest(case),
                mock.patch.object(platform, "_RING", 2 * mmap.PAGESIZE),
                self.counting_anywhere(),
            ):
                script = f"i=0; while [ $i -lt {platform._RING // 40} ]; do (:); i=$((i + 1)); done"
                if not full:
                    script += f"; echo > {self.out}; until [ -e {go} ]; do read _ < {self.out}; done; (:)"
                tree = platform.Tree()
                self.addCleanup(tree.close)
                tree.start(["sh", "-c", script], None, os.environ, lambda: None)
                if not full:
                    self.await_out()
                    tree._look()
                    go.touch()
                while not tree.wait(PATIENCE):
                    pass
                tree.kill()
                count = tree.final()
                self.assertEqual((count.problem, count.lost), (platform._DROPPED, True))
                self.assertEqual(any(ring.full for ring in tree._rings), full)

    def test_exit_after_exec_signals_counter_loss_only_if_no_code_mapping_intervenes(self):
        platform = runbudget._platform
        started = (10, platform._PERF_RECORD_COMM, 7, "job")
        mapped = (20, platform._PERF_RECORD_MMAP, 7, None)
        exited = (30, platform._PERF_RECORD_EXIT, 7, None)
        # Each pair gives the records read from CPU 0 and CPU 1 in one pass.
        for case, looks, lost in (
            ("mapped", [([started, mapped, exited], [])], False),
            ("not mapped", [([started, exited], [])], True),
            ("exec and exit in separate passes", [([started], []), ([], [exited])], True),
            ("mapped on another CPU", [([mapped], [started, exited])], False),
            ("mapping read one pass late", [([], [started, exited]), ([mapped], [])], False),
        ):
            with self.subTest(case), mock.patch.object(platform, "_records", iter):
                tree = platform.Tree()
                self.addCleanup(tree.close)
                # An empty pass processes the deferred records.
                tree._rings = [
                    mock.Mock(full=False, read=mock.Mock(side_effect=[*ring, []])) for ring in zip(*looks)
                ]
                for _ in (*looks, None):
                    tree._look()
                self.assertEqual("Linux stopped counting instructions at job " in (tree._lost or ""), lost)

    def test_exec_without_a_code_mapping_or_exit_marks_the_count_as_lost(self):
        platform = runbudget._platform
        started = (10, platform._PERF_RECORD_COMM, 7, "job")
        with (
            mock.patch.object(platform, "_records", iter),
            mock.patch.object(platform, "_ran", return_value=0),
            self.counting(),
        ):
            tree = platform.Tree()
            self.addCleanup(tree.close)
            tree._counter = platform._instruction_counter()
            reads = itertools.chain([[started]], itertools.repeat([]))
            tree._rings = [mock.Mock(full=False, read=mock.Mock(side_effect=reads))]
            count = tree.final()
        self.assertEqual((count.problem, count.lost), (platform._DROPPED, True))

    def test_the_latest_perf_timestamp_falls_within_the_run_on_clock_monotonic_raw(self):
        clock = functools.partial(time.clock_gettime_ns, time.CLOCK_MONOTONIC_RAW)
        with self.counting():
            tree = runbudget._platform.Tree()
            self.addCleanup(tree.close)
            began = clock()
            tree.start(["true"], None, os.environ, lambda: None)
        while not tree.wait(PATIENCE):
            pass
        self.assertTrue(began < tree._newest < clock(), (began, tree._newest))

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
        with self.counting(), self.assertRaisesRegex(runbudget.Unchecked, "took the command's exit code"):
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
            tree.start(["sh", "-c", "exit 17"], None, os.environ, lambda: None)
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
class MacTest(RefusalTest, Scratch):
    def setUp(self):
        super().setUp()
        self.trees = []

        class Tree(runbudget._platform.Tree):
            def __init__(tree):
                super().__init__()
                self.trees.append(tree)

        patch = mock.patch.object(runbudget._platform, "Tree", Tree)
        patch.start()
        self.addCleanup(patch.stop)

    def counting(self):
        """A zero initial count would prevent the job from starting the command."""
        usage = runbudget._platform._usage

        def counting(coalition):
            fields = usage(coalition)
            fields[runbudget._platform._CPU_INSTRUCTIONS] += 1
            return fields

        return mock.patch.object(runbudget._platform, "_usage", counting)

    def refusing(self):
        kill = runbudget._platform._libc.kill

        def refuse(pid, number):
            if self.is_refused(pid, number):
                ctypes.set_errno(errno.EPERM)
                return -1
            return kill(pid, number)

        return mock.patch.object(runbudget._platform._libc, "kill", refuse)

    def assert_cleaned_up(self):
        """Check that the only run left neither a directory nor a launchd job."""
        [tree] = self.trees
        self.assertFalse(tree._directory.exists())
        job = ["launchctl", "print", f"{tree._domain}/{tree._label}"]
        self.assertNotEqual(subprocess.run(job, capture_output=True).returncode, 0)

    def stop_run(self, command, function):
        """Send SIGHUP as soon as the C function named `function` returns to the macOS backend."""

        def profile(frame, event, called):
            if event == "c_return" and called.__name__ == function:
                if frame.f_code.co_filename == runbudget._platform.__file__:
                    sys.setprofile(None)
                    signal.raise_signal(signal.SIGHUP)

        with self.assertRaises(SystemExit) as caught:
            sys.setprofile(profile)
            try:
                runbudget.run(command, ROOMY)
            finally:
                sys.setprofile(None)
        self.assertEqual(caught.exception.code, 128 + signal.SIGHUP)
        self.assert_cleaned_up()

    def test_sighup_after_sending_the_command_leaves_the_coalition_empty(self):
        platform = runbudget._platform
        command = [sys.executable, str(self.script("command.py", ORPHANING)), str(self.out)]
        with self.counting():
            self.stop_run(command, "sendall")
        coalition = self.trees[0]._coalition
        left = [pid for pid in platform._all_pids() if platform._coalition(pid) == coalition]
        for pid in left:
            os.kill(pid, signal.SIGKILL)
        self.assertEqual(left, [])

    def test_sighup_stops_a_slow_job_without_waiting_for_startup(self):
        slow = self.scratch / "slow.py"
        slow.write_text("import time; time.sleep(600)")
        began = time.monotonic()
        with mock.patch.object(runbudget._platform, "_JOB", slow):
            self.stop_run(["job"], "select")
        self.assertLess(time.monotonic() - began, runbudget._platform._START_PATIENCE / 2)

    def test_parents_are_listed_before_children_for_shutdown(self):
        parent = subprocess.Popen([sys.executable, str(self.script("parent.py", PARENT)), str(self.out)])
        self.addCleanup(parent.wait)
        self.addCleanup(parent.kill)
        self.await_out()
        child = int(self.out.read_text())
        self.addCleanup(os.kill, child, signal.SIGKILL)
        tree = runbudget._platform.Tree()
        self.addCleanup(shutil.rmtree, tree._directory)
        tree._coalition = runbudget._platform._coalition(parent.pid)
        # macOS can list the child first.
        with mock.patch.object(runbudget._platform, "_all_pids", return_value=[child, parent.pid]):
            self.assertEqual([pid for pid, _ in tree._members()], [parent.pid, child])

    def test_top_is_listed_and_stopped_even_when_its_cpu_time_is_unavailable(self):
        top = ["/usr/bin/top", "-l", "60"]
        error, _, left = self.end_run(runbudget.BudgetExceeded, "past", *top, denied=())
        self.assertRegex(error, r"\n +\? +/usr/bin/top\n")
        self.assertEqual(left, [])

    def test_unexpected_kinfo_proc_size_prevents_the_run_from_starting(self):
        longer = struct.Struct(runbudget._platform._KINFO_PROC.format + "8x")
        command = [sys.executable, "-c", f"open({str(self.out)!r}, 'w').close()"]
        with (
            mock.patch.object(runbudget._platform, "_KINFO_PROC", longer),
            self.assertRaisesRegex(runbudget.Unchecked, "returned 648 bytes for kinfo_proc, expected 656"),
        ):
            runbudget.run(command, ROOMY)
        self.assertEqual(self.trees, [])
        self.assertFalse(self.out.exists())

    def test_missing_inaccessible_or_foreign_outer_runs_prevent_job_creation(self):
        own, foreign, closed = [self.scratch / name for name in ("own", "foreign", "closed")]
        for directory in (own, foreign, closed):
            directory.mkdir()
        for directory in (own, closed):
            (directory / "coalitions").mkdir()
        # Use a root-owned directory without running the test as root.
        (foreign / "coalitions").symlink_to("/usr")
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        for case, outer, reason in (
            ("nearest run has UID 0", (own, foreign), "outer run at .* has UID 0, inner run has UID"),
            ("outermost run has UID 0", (foreign, own), "outer run at .* has UID 0, inner run has UID"),
            ("inaccessible", (own, closed), "cannot check the outer run at .* Permission denied"),
            ("missing", (self.scratch / "gone", own), "cannot check the outer run at .* No such file"),
        ):
            self.trees.clear()
            with (
                self.subTest(case),
                mock.patch.dict(os.environ, {"RUNBUDGET_OUTER": os.pathsep.join(map(str, outer))}),
                mock.patch.object(tempfile, "tempdir", str(self.scratch)),
            ):
                with self.assertRaisesRegex(runbudget.Unchecked, reason):
                    runbudget.run(["true"], ROOMY)
                self.assertEqual(self.trees, [])
                self.assertEqual(list(self.scratch.glob("runbudget-*")), [])

    def test_shutdown_resumes_a_suspended_job_even_if_the_command_survives(self):
        kill = runbudget._platform.Tree.kill

        def suspending(tree):
            os.kill(tree._job, signal.SIGSTOP)
            return kill(tree)

        for case, denied, expected in (
            ("command stopped", (), runbudget.BudgetExceeded),
            ("command not stopped", None, runbudget.Unchecked),
        ):
            self.trees.clear()
            with (
                self.subTest(case),
                mock.patch.object(runbudget, "GRACE", 0.2),
                mock.patch.object(runbudget._platform.Tree, "kill", suspending),
            ):
                _, command, left = self.end_run(expected, "past", "sleep", "600", denied=denied)
                self.assertEqual(left, [] if denied == () else [command])
                self.assert_cleaned_up()

    def test_on_sigterm_before_startup_the_job_removes_the_directory_only_if_disconnected(self):
        for supervised in (True, False):
            with self.subTest(supervised=supervised):
                directory = self.scratch / f"{supervised}"
                directory.mkdir()
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                    listener.bind(str(directory / "socket"))
                    listener.listen(1)
                    listener.settimeout(PATIENCE)
                    job = subprocess.Popen(
                        [sys.executable, "-I", str(runbudget._platform._JOB), str(directory)],
                        stderr=subprocess.DEVNULL,
                    )
                    self.addCleanup(job.wait)
                    self.addCleanup(job.kill)
                    supervisor, _ = listener.accept()
                with supervisor:
                    with supervisor.makefile("rb") as said:
                        said.readline()
                    # Queue SIGTERM and any disconnect before the job resumes.
                    job.send_signal(signal.SIGSTOP)
                    if not supervised:
                        supervisor.close()
                    job.send_signal(signal.SIGTERM)
                    job.send_signal(signal.SIGCONT)
                    self.assertEqual(job.wait(10), 128 + signal.SIGTERM)
                self.assertEqual(directory.exists(), supervised)

    def test_the_run_directory_contains_no_copy_of_the_secret_environment_value(self):
        search = """
directory = Path(os.environ["RUNBUDGET_OUTER"])
files = [path for path in directory.rglob("*") if path.is_file()]
Path(sys.argv[1]).write_text(repr([path.name for path in files if os.environb[b"SECRET"] in path.read_bytes()]))
"""
        command = [sys.executable, str(self.script("search.py", search)), str(self.out)]
        with (
            self.counting(),
            mock.patch.object(runbudget._platform.Tree, "final", lambda tree: Count(1, None)),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            env = {**os.environ, "SECRET": "known to the command alone"}
            self.assertEqual(runbudget.run(command, ROOMY, env=env), 0)
        self.assertEqual(self.out.read_text(), "[]")

    def test_a_suspended_nested_job_can_clean_up_even_if_its_command_survives(self):
        # Unlike sleep, this job needs to resume to run its SIGTERM handler.
        ready = self.scratch / "ready"
        handling = [sys.executable, str(self.script("stops.py", COUNTING_STOPS)), str(ready)]
        job, command = [subprocess.Popen(arguments) for arguments in (handling, ["sleep", "600"])]
        for process in (job, command):
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
        while not ready.exists():
            time.sleep(0.01)
        job.send_signal(signal.SIGSTOP)
        self.out.write_text(str(command.pid))
        tree = runbudget._platform.Tree()
        self.addCleanup(shutil.rmtree, tree._directory)
        tree._answered, tree._coalition = True, runbudget._platform._coalition(job.pid)
        registration = {"coalition": tree._coalition, "job": job.pid}
        (tree._directory / "coalitions" / "below.json").write_text(json.dumps(registration))
        with (
            self.refusing(),
            mock.patch.object(runbudget, "GRACE", 0),
            mock.patch.object(runbudget._platform, "_all_pids", return_value=[job.pid, command.pid]),
            self.assertRaisesRegex(runbudget.Unchecked, f"Still running: {command.pid} sleep$"),
        ):
            tree._kill()
        self.assertTrue(ready.read_text(), "the job did not record SIGTERM before exiting")
        self.assertIsNone(command.poll())

    def test_a_new_directory_at_the_path_of_a_finished_nested_run_is_left_alone(self):
        self.out.write_text("nobody")
        made = self.scratch / "made"
        scripts = [self.script("reusing.py", REUSING), self.script("refusing.py", REFUSING)]
        with (
            self.counting(),
            mock.patch.object(runbudget._platform.Tree, "final", lambda tree: Count(1, None)),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            command = [sys.executable, *map(str, [*scripts, self.out, made])]
            env = {**os.environ, "TMPDIR": str(self.scratch)}
            self.assertEqual(runbudget.run(command, ROOMY, env=env), 0)
        self.assertEqual(Path(made.read_text()).parent, self.scratch)
        self.assertTrue(Path(made.read_text(), "file").exists())

    def test_a_mac_that_counts_nothing_stops_the_job_before_its_command_and_leaves_nothing(self):
        usage = runbudget._platform._usage

        def counting_nothing(coalition):
            fields = usage(coalition)
            fields[runbudget._platform._CPU_INSTRUCTIONS] = 0
            return fields

        with (
            mock.patch.object(runbudget._platform, "_usage", counting_nothing),
            self.assertRaisesRegex(runbudget.Unchecked, "this Mac counts no instructions"),
        ):
            runbudget.run([sys.executable, "-c", f"open({str(self.out)!r}, 'w').close()"], ROOMY)
        self.assertFalse(self.out.exists())
        self.assert_cleaned_up()

    def test_stop_signals_cannot_interrupt_launchctl(self):
        launchctl = self.scratch / "launchctl"
        kills = "".join(f"kill -{number:d} $$\n" for number in (*STOPS, signal.SIGINT))
        launchctl.write_text(f"#!/bin/sh\n{kills}")
        launchctl.chmod(0o755)
        tree = runbudget._platform.Tree()
        self.addCleanup(shutil.rmtree, tree._directory, ignore_errors=True)
        with mock.patch.dict(os.environ, {"PATH": str(self.scratch)}):
            tree.start(["job"], None, {}, lambda: None)
            tree.close()
        self.assertFalse(tree._directory.exists())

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

        # On an M1 a run now and then takes 40 million instructions more, which beside less work passes ADDED_SHIFT.
        n = 4 * 10**8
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
        self.assertIn("WARN job exited and left these running, which were killed:\n", stderr)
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
            self.await_out()
            supervisor.send_signal(signal.SIGINT)
        _, stderr = supervisor.communicate(timeout=PATIENCE)
        self.assertEqual(supervisor.returncode, 128 + signal.SIGINT, stderr)
        self.assert_dead(self.out)

    def signalled(self, number, *arguments, under=()):
        """Run `python ...` with the optional prefix `under`. Signal the supervisor's process group once the run
        writes to `self.out` or the wait expires. Return the supervisor and the path to its combined output."""
        self.out.unlink(missing_ok=True)
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"process_group": 0}
        report = self.scratch / "report"
        with report.open("w") as output:
            supervisor = subprocess.Popen(
                [*under, sys.executable, *map(str, arguments)],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                env={**os.environ, "PYTHONPATH": str(SRC)},
                **group,
            )
        self.addCleanup(supervisor.wait)
        self.addCleanup(supervisor.kill)
        self.await_out()
        if WINDOWS:
            supervisor.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(supervisor.pid, number)
        return supervisor, report

    def test_stop_signals_end_nested_runs_but_nohup_protects_them_from_sighup(self):
        held = [self.script("held.py", HELD), 1000 * G]
        nested = ["-m", "runbudget", "measure", "--", sys.executable, *held, "nest", "-", *held]
        for number in STOPS:
            with self.subTest(number):
                supervisor, report = self.signalled(number, *nested, "hang", self.out)
                self.assertEqual(supervisor.wait(PATIENCE), 128 + number, report.read_text())
                self.assert_dead(self.out)
        if not WINDOWS:
            supervisor, report = self.signalled(signal.SIGHUP, *nested, "await", self.out, under=["nohup"])
            # Let the script exit with its own status if it survived SIGHUP.
            self.out.unlink()
            self.assertEqual(supervisor.wait(PATIENCE), 3, report.read_text())

    def test_a_stop_known_before_the_command_starts_keeps_it_from_starting(self):
        class Stop(Exception):
            pass

        def act():
            raise Stop

        command = [sys.executable, "-c", f"open({str(self.out)!r}, 'w').close()"]
        tree = runbudget._platform.Tree()
        try:
            with self.assertRaises(Stop):
                tree.start(command, None, os.environ, act)
                # On macOS the first wait() that finds the job connected starts the command.
                while not tree.wait(1):
                    pass
        finally:
            tree.kill()
            tree.close()
        self.assertFalse(self.out.exists())

    def test_a_held_script_finishes_cleanup_after_a_stop_signal_to_the_group(self):
        held = [self.script("held.py", HELD), 1000 * G]
        for number, mode in itertools.product(STOPS, ("tidy", "run")):
            with self.subTest(number, mode=mode):
                supervisor, report = self.signalled(number, *held, mode, self.out)
                self.assertEqual(supervisor.wait(PATIENCE), 128 + number, report.read_text())
                self.assertEqual(self.out.read_text(), "tidied")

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
