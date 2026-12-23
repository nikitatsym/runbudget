"""runbudget against real processes: `uv run --locked python -m unittest discover -s tests -v`.

The table, the budget formula, the supervisor's decisions, its markers and the measure's records run everywhere
on given counts, as do the refusals that come before any count. The scenarios on real processes are those a
per-process limit or a kill of the command's own session lets through (many short processes, a process hung in a
session of its own, a launcher deaf to the stop signal, an orphan left running), budgets nested three deep through
hold(), counts that add up over a known loop and over a tree, a count that a busy machine leaves as it is, a
stall, the command line and measuring. They need this machine to count instructions and fail where it does not,
unless RUNBUDGET_TEST_UNCOUNTED says why it cannot: then a real run must fail for that reason instead, the
exception CI takes on runners without hardware counters.
"""

import contextlib
import ctypes
import errno
import io
import json
import os
import re
import signal
import struct
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import uuid
from pathlib import Path
from unittest import mock

import runbudget
from runbudget import __main__ as command_line
from runbudget import _measure, _table
from runbudget._common import Count

SRC = Path(__file__).resolve().parents[1] / "src"
WINDOWS = os.name == "nt"
if WINDOWS:
    from runbudget import _helper, _pipe
# Set where this machine cannot count instructions, to what a run must fail with instead.
UNCOUNTED = os.environ.get("RUNBUDGET_TEST_UNCOUNTED")
# Generous enough for a loaded machine, where a process can take a second to start.
ROOMY = 60
ROOMY_WORK = 10**12
SMALL_WORK = 3 * 10**9
# How far past its budget a run gets before it is stopped: Windows' trace delivers counts a tenth of a second
# or two late, and a child in a process group of its own gets no CTRL_BREAK there and works on through the grace.
OVERSHOOT = 4e9 if WINDOWS else 1.5e9
APART_OVERSHOOT = OVERSHOOT + (runbudget.GRACE * runbudget.PEAK_RATE if WINDOWS else 0)
# How far a busy machine may move a count, and how far apart the counts of the same added work may be: Windows
# counts the kernel's work on a thread's behalf, which grows with time and with the switches a crowded machine
# brings.
BUSY_SHIFT = 0.03 if WINDOWS else 0.01
ADDED_SHIFT = 0.03 if WINDOWS else 0.02
ENTRY = "the entry"
# The longest a test's own subprocess may take.
PATIENCE = 300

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

# 30 processes, two at a time, each retiring about 0.25 G instructions: 7.5 G in all, none of them near the
# limit.
MANY_SHORT = """
for _ in range(15):
    pair = [subprocess.Popen([sys.executable, "-c", "sum(range(10**6))"]) for _ in range(2)]
    for process in pair:
        process.wait()
Path(sys.argv[1]).write_text("finished")
"""

# Some 2 G instructions of work, the same however busy the machine is.
FIXED_WORK = """
sum(range(12 * 10**6))
"""

HUNG_APART = """
hung = subprocess.Popen(HANG, **APART)
Path(sys.argv[1]).write_text(str(hung.pid))
hung.wait()
"""

# Its child inherits the stop signal ignored too, so only the kill stops either.
DEAF_LAUNCHER = """
signal.signal(STOP, signal.SIG_IGN)
signal.signal(signal.SIGINT, signal.SIG_IGN)
hung = subprocess.Popen(HANG, **APART)
Path(sys.argv[1]).write_text(f"{os.getpid()} {hung.pid}")
while True:
    hung.wait()
"""

ORPHANING = """
orphan = subprocess.Popen(HANG, **APART)
Path(sys.argv[1]).write_text(str(orphan.pid))
"""

# Short sleeps: Python on Windows runs a CTRL_BREAK handler only between them.
TIDY_LAUNCHER = """
signal.signal(STOP, lambda number, frame: sys.exit(143))
with tempfile.TemporaryDirectory() as scratch:
    Path(sys.argv[1]).write_text(scratch)
    for _ in range(6000):
        time.sleep(0.1)
"""

# hold() with its wall budget from the command line, its table next to it, then a mode.
HELD = """
import runbudget
runbudget.hold(float(sys.argv[1]))
mode, out = sys.argv[2], Path(sys.argv[3])
if mode == "exit":
    print("past hold()", flush=True)
    sys.exit(3)
if mode == "work":
    sum(range(int(sys.argv[4])))
if mode == "burn":
    burner = subprocess.Popen(BURN, **APART)
    out.write_text(str(burner.pid))
    burner.wait()
if mode == "hang":
    hung = subprocess.Popen(HANG, **APART)
    out.write_text(f"{os.getpid()} {hung.pid}")
    hung.wait()
if mode == "nest":
    sum(range(int(sys.argv[4])))
    # An environment of its own: the run below is measured all the same.
    sys.exit(subprocess.run([sys.executable, *sys.argv[5:]], env={**os.environ, "EXTRA": "1"}).returncode)
"""

# run() of the rest of its command line with an environment of nothing but what Python needs to start, its
# table the first argument.
CLEAN_LAUNCHER = """
import runbudget
clean = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ}
sys.exit(runbudget.run([sys.executable, *sys.argv[2:]], wall_seconds=60, table=sys.argv[1], entry="outer", env=clean))
"""

REPORT = re.compile(r"INFO (?P<name>.+): (?P<used>[\d_]+) instructions(?: measured| of (?P<budget>[\d_]+)), ")
BUSY = re.compile(r"the rest of the machine kept (\d+\.\d) of \d+ cores busy")


def alive(pid):
    """Whether `pid` still runs; a zombie has died."""
    if WINDOWS:
        return runbudget._platform.started(pid) is not None
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return bool(state.strip()) and not state.strip().startswith("Z")


def write_table(path, entries, key=None):
    """A table at `path` whose row for `key`, this platform by default, gives each entry of `entries` its limit:
    measured with no margin."""
    row = "".join(
        f"{json.dumps(entry)} = {{ measured = {int(limit)}, percent = 0, extra = 0 }}\n"
        for entry, limit in entries.items()
    )
    path.write_text(f"[{key or runbudget.platform_key()}]\n{row}")
    return path


def reports(stderr):
    """{name: (instructions used, budget or None)} from what supervisors reported."""
    return {
        match["name"]: (int(match["used"]), match["budget"] and int(match["budget"]))
        for match in REPORT.finditer(stderr)
    }


def first_error(stderr):
    """The message of the first ERROR in `stderr`."""
    return stderr.split(" ERROR ", 1)[1]


def exited_identity():
    """The identity, as runbudget gives it, of a process that has exited."""
    gone = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    identity = {"pid": gone.pid, "started": runbudget._platform.started(gone.pid)}
    gone.kill()
    gone.wait()
    return identity


class Scratch(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.out = self.scratch / "out"
        self.table = self.scratch / "budgets.toml"

    def script(self, name, body):
        path = self.scratch / name
        path.write_text(PRELUDE + body)
        return path

    def measure(self, *command, runs=1):
        """`runbudget measure` of `command`: its exit code, standard output and standard error."""
        return subprocess.run(
            [sys.executable, "-m", "runbudget", "measure", "--runs", str(runs), "--", *map(str, command)],
            capture_output=True,
            text=True,
            timeout=PATIENCE,
            env={**os.environ, "PYTHONPATH": str(SRC)},
            cwd=self.scratch,
        )


class TableTest(Scratch):
    def limits(self, text, key):
        """{entry: limit} of every entry in the row `key` of a table that holds `text`."""
        self.table.write_text(text)
        entries = tomllib.loads(text)[key]
        return {entry: _table.budget(self.table, key, entry, entry, "m").limit for entry in entries}

    def test_a_limit_is_what_was_measured_plus_three_percent_and_two_g_rounded_up_on_every_platform(self):
        for key in ("linux-x86_64", "macos-arm64", "windows-x86_64"):
            with self.subTest(key):
                self.assertEqual(
                    self.limits(f'[{key}]\n"a" = 12_660_000_000\n"b" = 12_660_000_001\n"c" = 100\n', key),
                    {"a": 15_039_800_000, "b": 15_039_800_002, "c": 2_000_000_103},
                )

    def test_an_entry_sets_its_own_margin_or_part_of_it_and_the_default_fills_the_rest(self):
        text = (
            "[windows-x86_64]\n"
            '"both" = { measured = 1_300_000_000_000, percent = 7, extra = 2_000_000_000 }\n'
            '"percent" = { measured = 12_660_000_000, percent = 0.7 }\n'
            '"extra" = { measured = 12_660_000_000, extra = 0 }\n'
            '"neither" = { measured = 12_660_000_000 }\n'
        )
        self.assertEqual(
            self.limits(text, "windows-x86_64"),
            {
                "both": 1_393_000_000_000,
                "percent": 14_748_620_000,
                "extra": 13_039_800_000,
                "neither": 15_039_800_000,
            },
        )

    def test_a_missing_table_row_or_entry_names_the_platform_path_entry_and_the_measure(self):
        measure = "runbudget measure -- python3 dev.py check"
        cases = {
            "no table": None,
            "no row": '[another-platform]\n"dev.py check" = 5\n',
            "no entry": '[linux-x86_64]\n"build" = 5\n',
        }
        for case, text in cases.items():
            with self.subTest(case):
                if text is None:
                    self.table.unlink(missing_ok=True)
                else:
                    self.table.write_text(text)
                with self.assertRaises(runbudget.Unchecked) as caught:
                    _table.budget(self.table, "linux-x86_64", "dev.py check", "dev.py check", measure)
                message = str(caught.exception)
                self.assertIn("linux-x86_64", message)
                self.assertIn(str(self.table), message)
                self.assertIn(f"`{measure}`", message)
                self.assertIn('"dev.py check"', message)

    def test_a_broken_or_unreadable_table_fails_saying_where(self):
        cases = {
            "not toml": ("[linux-x86_64\n", "cannot be read"),
            "duplicate": ('[linux-x86_64]\n"a" = 5\n"a" = 6\n', "cannot be read"),
            "float": ('[linux-x86_64]\n"a" = 5.0\n', '"a" = 5.0 is no budget'),
            "bool": ('[linux-x86_64]\n"a" = true\n', '"a" = true is no budget'),
            "zero": ('[linux-x86_64]\n"a" = 0\n', '"a" = 0 is no budget'),
            "negative": ('[linux-x86_64]\n"a" = -5\n', '"a" = -5 is no budget'),
            "string": ('[linux-x86_64]\n"a" = "5"\n', '"a" = "5" is no budget'),
            "another row": (
                '[linux-x86_64]\n"a" = 5\n[windows-x86_64]\n"a" = 1.5\n',
                '"a" = 1.5 is no budget',
            ),
            "no row": ('budget = 5\n[linux-x86_64]\n"a" = 5\n', "budget is no row"),
            "a directory": (None, "cannot be read"),
            "no measure": ('[linux-x86_64]\n"a" = { percent = 7 }\n', '"a" = {"percent": 7} is no budget'),
            "unknown field": (
                '[linux-x86_64]\n"a" = { measured = 5, precent = 7 }\n',
                '"a" = {"measured": 5, "precent": 7} is no budget',
            ),
            "negative percent": ('[linux-x86_64]\n"a" = { measured = 5, percent = -1 }\n', "is no budget"),
            "percent not a number": (
                '[linux-x86_64]\n"a" = { measured = 5, percent = nan }\n',
                "is no budget",
            ),
            "bool percent": ('[linux-x86_64]\n"a" = { measured = 5, percent = true }\n', "is no budget"),
            "fractional extra": ('[linux-x86_64]\n"a" = { measured = 5, extra = 1.5 }\n', "is no budget"),
        }
        for case, (text, expected) in cases.items():
            with self.subTest(case):
                table = self.scratch / case
                if text is None:
                    table.mkdir()
                else:
                    table.write_text(text)
                with self.assertRaises(runbudget.Unchecked) as caught:
                    _table.budget(table, "linux-x86_64", "a", "a", "runbudget measure -- a")
                self.assertIn(str(table), str(caught.exception))
                self.assertIn(expected, str(caught.exception))

    def test_only_this_platforms_row_holds_a_run(self):
        self.table.write_text('[linux-x86_64]\n"a" = 7\n[linux-arm64]\n"a" = 8\n[windows-x86_64]\n"a" = 9\n')
        measured = {
            key: _table.budget(self.table, key, "a", "a", "m").measured
            for key in ("linux-x86_64", "windows-x86_64")
        }
        self.assertEqual(measured, {"linux-x86_64": 7, "windows-x86_64": 9})

    def test_the_platform_is_the_system_and_architecture_alone(self):
        system = {"linux": "linux", "darwin": "macos", "win32": "windows"}[sys.platform]
        machines = {"x86_64": "x86_64", "AMD64": "x86_64", "aarch64": "arm64", "ARM64": "arm64"}
        for machine, architecture in machines.items():
            with self.subTest(machine), mock.patch("platform.machine", return_value=machine):
                with mock.patch.object(runbudget._platform, "emulated_on", return_value=None):
                    self.assertEqual(runbudget.platform_key(), f"{system}-{architecture}")
        with mock.patch("platform.machine", return_value="riscv64"), self.assertRaises(runbudget.Unchecked):
            runbudget.platform_key()

    def test_what_was_measured_prints_as_toml_rows_that_keep_the_margin_an_entry_sets_and_read_back(self):
        self.table.write_text(
            "[windows-x86_64]\n"
            '"dev.py check" = { measured = 1, percent = 7, extra = 2_000_000_000 }\n'
            '"a" = { measured = 1, percent = 0.7 }\n'
            '"b" = 5\n'
            "[linux-x86_64]\n"
            '"c" = { measured = 1, extra = 0 }\n'
        )
        measured = {
            ("windows-x86_64", "dev.py check"): 1_300_000_000_000,
            ("windows-x86_64", "a"): 12_660_000_000,
            ("windows-x86_64", "b"): 12_660_000_000,
            ("windows-x86_64", "c"): 7,
            ("linux-x86_64", 'say "hi"'): 8,
        }
        self.assertEqual(
            _table.fragment(_table.carry(self.table, measured)),
            '[linux-x86_64]\n"say \\"hi\\"" = 8\n'
            "[windows-x86_64]\n"
            '"a" = { measured = 12_660_000_000, percent = 0.7 }\n'
            '"b" = 12_660_000_000\n'
            '"c" = 7\n'
            '"dev.py check" = { measured = 1_300_000_000_000, percent = 7, extra = 2_000_000_000 }',
        )
        self.assertEqual(
            _table.carry(self.scratch / "no table", {("linux-x86_64", "a"): 5}),
            {("linux-x86_64", "a"): (5, {})},
        )
        names = ['say "hi"', "back\\slash", "tab\there", "new\nline", "bell\x07", "del\x7f", "мера 😀"]
        carried = {("macos-arm64", name): (number, {}) for number, name in enumerate(names, 1)}
        self.assertEqual(
            tomllib.loads(_table.fragment(carried)),
            {"macos-arm64": {name: number for number, name in enumerate(names, 1)}},
        )


class FakeTree:
    """A run that exits at once with `code`, having retired `count`."""

    def __init__(self, count, code=0):
        self.count, self.returncode, self.env = count, code, None

    def start(self, command, cwd, env):
        self.env = env

    def wait(self, timeout):
        return True

    def instructions(self):
        return self.count

    final = instructions

    def cpu(self):
        return 0.0

    def running(self):
        return []

    def kill(self):
        return 0.0

    def close(self):
        pass


class DecisionTest(Scratch):
    """The supervisor's decisions on given counts, its markers and its records under a measure."""

    def supervise(self, count, budget, tree=None, **options):
        write_table(self.table, {ENTRY: budget})
        tree = tree or FakeTree(count)
        with (
            mock.patch.object(runbudget._platform, "Tree", lambda: tree),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return runbudget.run(["true"], wall_seconds=ROOMY, table=self.table, entry=ENTRY, **options), tree

    def measuring(self):
        """The directory of one run of a measure that this process plays."""
        Path(self.scratch, "measure.json").write_text(json.dumps(runbudget._identity()))
        directory = self.scratch / "1"
        directory.mkdir()
        return directory

    def test_a_limit_lets_one_instruction_less_through_and_breaks_at_itself_naming_measure_and_margin(self):
        for count, breaks in ((15_039_800_000 - 1, False), (15_039_800_000, True)):
            with self.subTest(count):
                self.table.write_text(f'[{runbudget.platform_key()}]\n"{ENTRY}" = 12_660_000_000\n')
                with (
                    mock.patch.object(runbudget._platform, "Tree", lambda: FakeTree(Count(count, None))),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    if not breaks:
                        runbudget.run(["true"], wall_seconds=ROOMY, table=self.table, entry=ENTRY)
                        continue
                    with self.assertRaisesRegex(
                        runbudget.BudgetExceeded,
                        r"^the entry broke its instruction budget: 15_039_800_000 instructions of 15_039_800_000 "
                        r"\(12_660_000_000 measured plus 3% and 2_000_000_000\) in ",
                    ):
                        runbudget.run(["true"], wall_seconds=ROOMY, table=self.table, entry=ENTRY)

    def test_a_count_that_fell_short_fails_unchecked_below_the_budget_and_breaks_at_it(self):
        with self.assertRaisesRegex(runbudget.Unchecked, "^the entry: shared, so the run is not checked$"):
            self.supervise(Count(99, "shared"), 100)
        with self.assertRaises(runbudget.BudgetExceeded):
            self.supervise(Count(100, "shared"), 100)

    def test_a_count_that_may_hold_work_not_the_runs_breaks_no_budget_live_or_at_the_end(self):
        tree = FakeTree(Count(200, "garbled", False))
        tree.wait = mock.Mock(side_effect=[False, True])
        with self.assertRaisesRegex(runbudget.Unchecked, "^the entry: garbled, so the run is not checked$"):
            self.supervise(None, 100, tree)
        self.assertEqual(tree.wait.call_count, 2)

    def test_a_breach_seen_live_gives_way_to_a_final_count_that_proves_none(self):
        tree = FakeTree(Count(110, None))
        tree.wait = mock.Mock(return_value=False)
        tree.final = lambda: Count(120, "the trace lost events", False)
        with self.assertRaisesRegex(
            runbudget.Unchecked, "^the entry: the trace lost events, so the run is not checked$"
        ):
            self.supervise(None, 100, tree)

    def test_a_run_stalls_once_it_used_less_than_its_share_of_a_core_over_the_window(self):
        clock = [0.0]

        def wait(timeout):
            clock[0] += timeout
            return clock[0] > 3 * runbudget.STALL_SECONDS

        for share, stalled in ((1.1, False), (0.9, True)):
            with self.subTest(share), mock.patch.object(runbudget.time, "monotonic", lambda: clock[0]):
                clock[0] = 0.0
                tree = FakeTree(Count(5, None))
                tree.wait = wait
                tree.cpu = lambda: clock[0] * runbudget.STALL_SHARE * share
                write_table(self.table, {ENTRY: 10**12})
                with mock.patch.object(runbudget._platform, "Tree", lambda: tree):
                    with contextlib.redirect_stderr(io.StringIO()):
                        if not stalled:
                            runbudget.run(["true"], wall_seconds=10**6, table=self.table, entry=ENTRY)
                            continue
                        with self.assertRaisesRegex(runbudget.BudgetExceeded, "^the entry stalled: "):
                            runbudget.run(["true"], wall_seconds=10**6, table=self.table, entry=ENTRY)
                self.assertEqual(clock[0], runbudget.STALL_SECONDS)

    def test_every_cleanup_step_runs_and_the_last_failure_is_raised_with_the_others_in_its_context(self):
        tree = FakeTree(Count(5, None))
        closed = []

        def close():
            closed.append(True)
            raise OSError("close")

        tree.start = mock.Mock(side_effect=runbudget.Unchecked("start"))
        tree.kill = mock.Mock(side_effect=RuntimeError("kill"))
        tree.close = close
        write_table(self.table, {ENTRY: 100})
        with mock.patch.object(runbudget._platform, "Tree", lambda: tree):
            with self.assertRaises(OSError) as caught:
                runbudget.run(["true"], wall_seconds=ROOMY, table=self.table, entry=ENTRY)
        self.assertEqual(str(caught.exception), "close")
        self.assertEqual(repr(caught.exception.__context__), "RuntimeError('kill')")
        self.assertEqual(repr(caught.exception.__context__.__context__), "Unchecked('start')")
        self.assertEqual(closed, [True])

    def test_a_stop_signal_while_the_run_starts_or_is_killed_ends_this_process_once_it_is_cleaned_up(self):
        for during in ("start", "kill"):
            with self.subTest(during):
                tree = FakeTree(Count(5, None))
                steps = []

                def step(name):
                    if name == during:
                        signal.raise_signal(runbudget._STOP)
                    steps.append(name)
                    return 0.0

                tree.start = lambda command, cwd, env: step("start")
                tree.kill = lambda: step("kill")
                tree.close = lambda: step("close")
                with self.assertRaises(SystemExit) as caught:
                    self.supervise(None, 100, tree)
                self.assertEqual(caught.exception.code, 128 + runbudget._STOP)
                self.assertEqual(steps[-2:], ["kill", "close"])

    def test_wall_seconds_must_be_a_positive_finite_number(self):
        for wall in (0, -1, float("inf"), float("nan"), "60", True):
            with self.subTest(wall), self.assertRaises(ValueError):
                runbudget.run(["true"], wall_seconds=wall, table=self.table, entry=ENTRY)

    def test_hold_takes_the_marker_its_supervisor_left_it_once(self):
        marker = self.scratch / "marker.json"
        marker.write_text(json.dumps(runbudget._identity()))
        self.assertEqual(runbudget._claim(str(marker)), (0, None))
        self.assertFalse(marker.exists())
        with self.assertRaisesRegex(runbudget.Unchecked, "is no marker a supervising hold"):
            runbudget._claim(str(marker))

    def test_a_marker_whose_supervisor_has_exited_fails(self):
        marker = self.scratch / "marker.json"
        cases = {"exited": exited_identity(), "pid reused": {**runbudget._identity(), "started": 1}}
        for case, supervisor in cases.items():
            with self.subTest(case):
                marker.write_text(json.dumps(supervisor))
                with self.assertRaisesRegex(runbudget.Unchecked, "that has exited"):
                    runbudget._claim(str(marker))

    def test_a_run_records_itself_with_the_live_measure_and_passes_it_on_to_an_explicit_environment(self):
        directory = self.measuring()
        with mock.patch.dict(os.environ, {_measure.VARIABLE: str(directory)}):
            _, tree = self.supervise(Count(5, None), 10, env={"A": "1"})
        self.assertEqual(tree.env[_measure.VARIABLE], str(directory))
        self.assertEqual(tree.env["A"], "1")
        ends = [json.loads(path.read_text()) for path in directory.glob("*.end")]
        key = runbudget.platform_key()
        self.assertEqual(ends, [{"key": key, "code": 0, "breach": None, "instructions": 5, "failure": None}])

    def test_a_run_under_a_measure_records_a_failure_before_it_could_start(self):
        directory = self.measuring()
        with mock.patch.dict(os.environ, {_measure.VARIABLE: str(directory)}), self.assertRaises(ValueError):
            runbudget.run(["true"], wall_seconds=0, table=self.table, entry=ENTRY)
        (end,) = [json.loads(path.read_text()) for path in directory.glob("*.end")]
        self.assertRegex(end["failure"], r"^ValueError\('wall_seconds must be")

    def test_the_measure_variable_without_a_live_measure_fails_the_run(self):
        identity = runbudget._identity()
        cases = {
            "no owner": None,
            "garbled owner": "{",
            "owner exited": json.dumps(exited_identity()),
            "pid reused": json.dumps({**identity, "started": 1}),
        }
        for case, owner in cases.items():
            with self.subTest(case), tempfile.TemporaryDirectory() as scratch:
                directory = Path(scratch, "1")
                directory.mkdir()
                if owner:
                    Path(scratch, "measure.json").write_text(owner)
                with mock.patch.dict(os.environ, {_measure.VARIABLE: str(directory)}):
                    with self.assertRaisesRegex(
                        runbudget.Unchecked, "Unset it to hold the run to its budget"
                    ):
                        self.supervise(Count(5, None), 10**12)


@unittest.skipUnless(sys.platform == "linux", "perf_event_open is Linux's")
class LinuxTest(Scratch):
    """What Linux's counters read, and the runs it refuses before they start."""

    def reading(self, value, enabled, running):
        return (
            value.to_bytes(8, sys.byteorder)
            + enabled.to_bytes(8, sys.byteorder)
            + running.to_bytes(8, sys.byteorder)
        )

    def assert_refused(self, expected, *patches):
        write_table(self.table, {ENTRY: ROOMY_WORK})
        command = [sys.executable, "-c", f"open({str(self.out)!r}, 'w').close()"]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with self.assertRaises(runbudget.Unchecked) as caught:
                runbudget.run(command, wall_seconds=ROOMY, table=self.table, entry=ENTRY)
        self.assertIn(expected, str(caught.exception))
        self.assertFalse(self.out.exists())
        return str(caught.exception)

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

        message = self.assert_refused(
            "failed with EACCES (Permission denied), kernel.perf_event_paranoid ",
            mock.patch.object(runbudget._platform._libc, "syscall", refused),
        )
        self.assertIn("Among the causes", message)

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
        write_table(self.table, {ENTRY: ROOMY_WORK})
        started = time.monotonic()
        with (
            mock.patch.object(runbudget._platform, "_usage", counting_nothing),
            self.assertRaisesRegex(runbudget.Unchecked, "this Mac counts no instructions"),
        ):
            runbudget.run(
                [sys.executable, "-c", f"open({str(self.out)!r}, 'w').close()"],
                wall_seconds=ROOMY,
                table=self.table,
                entry=ENTRY,
            )
        self.assertLess(time.monotonic() - started, 15)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.labels(), labels)
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("runbudget-*")), directories)


class Records:
    """Records of the kernel trace in memory, as it hands them to its consumer."""

    PROVIDERS = {
        "thread": uuid.UUID("3d6fa8d1-fe05-11d0-9dda-00c04fd7ba7c").bytes_le,
        "process": uuid.UUID("3d6fa8d0-fe05-11d0-9dda-00c04fd7ba7c").bytes_le,
        "lost": uuid.UUID("6a399ae0-4bc6-4de9-870b-3657f8947e7e").bytes_le,
    }
    OPCODES = {"start": 1, "end": 2, "rundown": 3, "switch": 36}

    def __init__(self, events):
        self.events, self.kept = events, []

    def keep(self, data):
        buffer = ctypes.create_string_buffer(data, len(data))
        self.kept.append(buffer)
        return ctypes.addressof(buffer)

    def take(self, provider, opcode, cpu, data, counter=None, pointer=None):
        """Hand the trace's consumer a record; `pointer`, where given, is where the record says its counter is."""
        if counter is not None and pointer is None:
            pointer = self.keep(struct.pack("<Q", counter))
        extension = self.keep(struct.pack("<HHHHQ", 0, 8, 0, 8, pointer)) if counter is not None else 0
        header = bytearray(104)
        struct.pack_into("<H", header, 4, 0x200)
        header[24:40] = self.PROVIDERS[provider]
        header[45] = self.OPCODES[opcode]
        struct.pack_into(
            "<H2xHHQQ", header, 80, cpu, int(counter is not None), len(data), extension, self.keep(data)
        )
        self.events.on_event(self.keep(bytes(header)))

    def process(self, pid, parent, cpu=0, opcode="start"):
        self.take("process", opcode, cpu, struct.pack("<QII", 0, pid, parent))

    def thread(self, pid, tid, cpu=0):
        self.take("thread", "start", cpu, struct.pack("<II", pid, tid))

    def switch(self, cpu, incoming, outgoing, counter=None, pointer=None, state=0):
        """A context switch, with the state the thread switched out is left in: 4 when it has ended."""
        self.take(
            "thread", "switch", cpu, struct.pack("<II6xB9x", incoming, outgoing, state), counter, pointer
        )


@unittest.skipUnless(WINDOWS, "the kernel trace is Windows'")
class WindowsTraceTest(unittest.TestCase):
    """What the helper makes of the kernel trace's events, and what the supervisor makes of its answers."""

    def setUp(self):
        self.events = _helper.Events(2)
        self.records = Records(self.events)
        self.records.process(100, 4, opcode="rundown")
        self.records.process(200, 100)
        self.records.thread(200, 201)
        self.run = _helper._Run({})
        root = self.events.processes[200]
        self.run.processes.append(root)
        root.runs = (self.run,)
        self.records.switch(0, 201, 0, counter=1000)

    def test_a_threads_growth_counts_once_it_is_switched_out_for_its_run_and_runs_below(self):
        self.records.switch(0, 999, 201, counter=1500)
        self.records.process(300, 200, cpu=1)
        self.records.thread(300, 301, cpu=1)
        self.records.switch(1, 301, 0, counter=10)
        self.records.switch(1, 0, 301, counter=110)
        self.assertEqual(self.run.instructions, 600)
        self.assertEqual([process.pid for process in self.run.processes], [200, 300])

    def test_the_work_of_a_child_and_grandchild_whose_events_come_late_counts_for_the_run(self):
        # The grandchild's start, then its thread's work, then the child's thread, then the child's start.
        self.records.process(400, 300, cpu=1)
        self.records.switch(1, 401, 0, counter=10)
        self.records.switch(1, 0, 401, counter=60)
        self.records.thread(400, 401, cpu=1)
        self.records.switch(1, 301, 0, counter=100)
        self.records.switch(1, 0, 301, counter=300)
        self.records.thread(300, 301, cpu=1)
        self.assertEqual(self.run.instructions, 0)
        self.records.process(300, 200)
        self.assertEqual(self.run.instructions, 250)
        self.assertEqual([process.pid for process in self.run.processes], [200, 300, 400])

    def test_the_id_of_a_thread_that_ended_names_a_new_one_only_once_its_start_comes(self):
        self.records.switch(0, 999, 201, counter=1500, state=4)
        self.records.switch(0, 201, 999, counter=1600)
        self.records.switch(0, 0, 201, counter=2600)
        self.records.process(500, 100)
        self.records.thread(500, 201)
        self.assertEqual(self.run.instructions, 500)

    def test_a_process_started_outside_the_run_or_after_it_ended_is_not_counted(self):
        self.records.process(400, 100)
        self.records.thread(400, 401)
        self.records.switch(0, 401, 201, counter=1500)
        self.records.switch(0, 0, 401, counter=9000)
        self.run.active = False
        self.records.process(500, 200, cpu=1)
        self.assertEqual(self.run.instructions, 500)
        self.assertEqual([process.pid for process in self.run.processes], [200])

    def test_a_broken_chain_a_counter_going_down_a_switch_without_it_and_lost_events_are_noted(self):
        self.records.switch(0, 201, 777, counter=1500)
        self.records.switch(0, 0, 201, counter=900)
        self.records.switch(0, 201, 0)
        self.records.take("lost", "start", 1, b"")
        events = self.events
        self.assertEqual((events.broken, events.decreases, events.uncounted, events.lost), (1, 1, 1, 1))
        self.assertEqual(self.run.instructions, 0)

    def test_an_event_that_cannot_be_read_gives_no_thread_anothers_work_and_is_logged_once(self):
        self.records.switch(0, 999, 201, counter=1500)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            # The counter lies beyond the address space: the event fails once the processor's thread is noted.
            for _ in range(2):
                self.records.switch(0, 201, 999, counter=9000, pointer=1 << 48)
            # A switch too short to hold the state of the thread switched out.
            self.records.take("thread", "switch", 0, struct.pack("<II", 201, 999), 9500)
        self.records.switch(0, 999, 201, counter=10000)
        self.assertEqual(self.run.instructions, 500)
        self.assertEqual(
            (self.events.errors, self.events.failures), (3, {"struct.error": 2, "ValueError": 1})
        )
        self.assertEqual(stderr.getvalue().count("the helper failed to read an event"), 2)

    def test_the_supervisor_names_what_went_wrong_and_a_process_count_that_differs(self):
        tree = runbudget._platform.Tree()
        tree._helper = mock.Mock(ask=mock.Mock(return_value=(5, 3, _pipe.LATE, "")))
        with mock.patch.object(tree, "_accounting", return_value=mock.Mock(TotalProcesses=4)):
            self.assertEqual(
                tree.final(),
                (
                    5,
                    "the trace did not deliver the events up to the run's end in time; the trace saw 3 of its "
                    "processes start, its job 4",
                    False,
                ),
            )

    def test_a_count_that_may_hold_work_not_the_runs_is_no_floor(self):
        tree = runbudget._platform.Tree()
        for bits, failures, floor in (
            (_pipe.LATE, "", True),
            (_pipe.UNREAD, "", True),
            (_pipe.LOST | _pipe.PROFILER, "", False),
            (_pipe.UNWATCHED, "", False),
            (_pipe.ERRORS, "2 x struct.error", False),
        ):
            with self.subTest(bits):
                tree._helper = mock.Mock(ask=mock.Mock(return_value=(5, 1, bits, failures)))
                value, problem, counted_floor = tree.instructions()
                self.assertEqual(counted_floor, floor)
        self.assertEqual(problem, "the helper failed to read events (2 x struct.error)")

    def test_an_intel_processor_with_two_kinds_of_core_is_refused_before_the_helper_is_asked(self):
        tree = runbudget._platform.Tree()
        with (
            mock.patch.object(runbudget._platform, "_core_kinds", return_value={0, 1}),
            mock.patch.object(runbudget._platform, "_vendor", return_value="GenuineIntel"),
            mock.patch.object(_pipe, "Connection") as connection,
            self.assertRaisesRegex(runbudget.Unchecked, "Intel processor has cores of 2 kinds"),
        ):
            tree.start(["true"], None, {})
        connection.assert_not_called()


class AnywhereTest(Scratch):
    """What fails before any count, on every machine."""

    def test_a_platform_without_a_row_fails_the_run_before_it_starts(self):
        write_table(self.table, {ENTRY: ROOMY_WORK}, key="another-platform")
        command = [sys.executable, str(self.script("command.py", "Path(sys.argv[1]).touch()")), str(self.out)]
        with self.assertRaises(runbudget.Unchecked) as caught:
            runbudget.run(command, wall_seconds=ROOMY, table=self.table, entry=ENTRY)
        key = runbudget.platform_key()
        self.assertRegex(
            str(caught.exception),
            rf"^{ENTRY} has no instruction budget for {key}: {re.escape(str(self.table))} has no entry "
            rf'"{ENTRY}" in its \[{key}\] row\. Measure it with `runbudget measure -- ',
        )
        self.assertFalse(self.out.exists(), "the run started")

    def test_a_held_script_given_a_marker_not_its_supervisors_exits_unchecked_before_its_body(self):
        script = self.script("held.py", HELD)
        write_table(self.table, {f"held.py 60 exit {self.out}": ROOMY_WORK})
        for marker in ("", str(self.scratch / "no marker.json")):
            with self.subTest(marker):
                held = subprocess.run(
                    [sys.executable, str(script), "60", "exit", str(self.out)],
                    capture_output=True,
                    text=True,
                    timeout=PATIENCE,
                    env={**os.environ, runbudget.HELD: marker},
                )
                self.assertEqual(held.returncode, runbudget.UNCHECKED, held.stderr)
                self.assertEqual(held.stdout, "")
                self.assertIn(f"ERROR {runbudget.HELD} names {marker}, which is no marker", held.stderr)

    def test_measure_gives_no_number_for_a_command_that_holds_no_run_or_ignores_a_run_that_failed(self):
        ignoring = self.script(
            "ignoring.py",
            "import runbudget\ntry:\n    runbudget.run([sys.executable, '-c', 'pass'], wall_seconds=0, "
            "table='budgets.toml', entry='e')\nexcept ValueError:\n    pass\n",
        )
        for command, expected in (
            ([sys.executable, "-c", "pass"], "held no run"),
            ([sys.executable, ignoring], "failed: ValueError('wall_seconds must be"),
        ):
            with self.subTest(expected):
                measured = self.measure(*command)
                self.assertEqual(measured.returncode, runbudget.UNCHECKED, measured.stderr)
                self.assertIn(expected, measured.stderr)
                self.assertEqual(measured.stdout, "")


@unittest.skipIf(UNCOUNTED, "this machine counts no instructions; UncountedTest checks that runs fail")
class BudgetTest(Scratch):
    def run_quietly(self, body, work, wall_seconds):
        """run() a script given `self.out` within `work` instructions and return its exit code and what it
        reported on standard error; a breach raises."""
        stderr = io.StringIO()
        command = [sys.executable, str(self.script("command.py", body)), str(self.out)]
        write_table(self.table, {ENTRY: work})
        with contextlib.redirect_stderr(stderr):
            code = runbudget.run(command, wall_seconds=wall_seconds, table=self.table, entry=ENTRY)
        return code, stderr.getvalue()

    def count(self, body):
        """The instructions a run of `body` retired."""
        code, stderr = self.run_quietly(body, work=ROOMY_WORK, wall_seconds=ROOMY)
        self.assertEqual(code, 0, stderr)
        return reports(stderr)[ENTRY][0]

    def breach(self, body, work, wall_seconds):
        """run() a script that must break a budget; return the breach message and the seconds it took."""
        started = time.monotonic()
        with self.assertRaises(runbudget.BudgetExceeded) as caught:
            self.run_quietly(body, work, wall_seconds)
        return str(caught.exception), time.monotonic() - started

    def held(self, *arguments, entries=None, work=ROOMY_WORK):
        """Run HELD as a script with `arguments`, its table giving `entries` or the script's own name `work`,
        and return the finished process."""
        script = self.script("held.py", HELD)
        write_table(self.table, entries or {"held.py " + " ".join(map(str, arguments)): work})
        return subprocess.run(
            [sys.executable, str(script), *map(str, arguments)],
            capture_output=True,
            text=True,
            timeout=PATIENCE,
        )

    def assert_instruction_breach(self, message, name, limit, overshoot=OVERSHOOT):
        used = re.match(
            rf"{re.escape(name)} broke its instruction budget: ([\d_]+) instructions of {limit:_} "
            rf"\({limit:_} measured plus 0% and 0\) in ",
            message,
        )
        self.assertIsNotNone(used, message)
        self.assertGreaterEqual(int(used[1]), limit)
        self.assertLess(int(used[1]), limit + overshoot)

    def test_counts_add_up_over_a_known_loop_and_over_the_processes_of_a_tree(self):
        def loop(count):
            return f"sum(range({count}))\n"

        def tree(count):
            return f"for _ in range(2):\n    subprocess.run([sys.executable, '-c', 'sum(range({count}))'], check=True)\n"

        n = 10**7
        base, once, thrice = self.count(loop(0)), self.count(loop(n)), self.count(loop(3 * n))
        work = once - base
        self.assertGreater(work, 5 * 10**8)
        self.assertLess(abs((thrice - once) / (2 * work) - 1), ADDED_SHIFT, (base, once, thrice))
        bare, full = self.count(tree(0)), self.count(tree(n))
        self.assertLess(abs((full - bare) / (2 * work) - 1), ADDED_SHIFT, (bare, full, work))

    def test_many_short_processes_are_held_to_their_aggregate_instructions(self):
        message, _ = self.breach(MANY_SHORT, work=3e9, wall_seconds=ROOMY)
        self.assert_instruction_breach(message, ENTRY, 3 * 10**9)
        self.assertFalse(self.out.exists(), "the run went on past its budget")

    @mock.patch.object(runbudget, "STALL_STEP", 0.25)
    @mock.patch.object(runbudget, "STALL_SECONDS", 2.0)
    def test_a_busy_machine_neither_changes_the_count_nor_passes_for_a_stall(self):
        code, alone = self.run_quietly(FIXED_WORK, work=ROOMY_WORK, wall_seconds=ROOMY)
        self.assertEqual(code, 0, alone)
        # A loop on every processor, started by a process that leaves them, so that none is a child of this one,
        # which supervises.
        spawning = (
            "import subprocess, sys\nfor _ in range(int(sys.argv[1])):\n"
            "    print(subprocess.Popen(sys.argv[2:], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)"
        )
        burners = []
        try:
            spawned = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    spawning,
                    str(os.cpu_count()),
                    sys.executable,
                    "-c",
                    "while True: pass",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            burners = list(map(int, spawned.stdout.split()))
            code, crowded = self.run_quietly(FIXED_WORK, work=ROOMY_WORK, wall_seconds=ROOMY)
        finally:
            for burner in burners:
                os.kill(burner, signal.SIGTERM)
            deadline = time.monotonic() + ROOMY
            while any(map(alive, burners)) and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertEqual(code, 0, crowded)
        self.assertGreater(float(BUSY.search(crowded)[1]), os.cpu_count() / 2, crowded)
        alone, crowded = reports(alone)[ENTRY][0], reports(crowded)[ENTRY][0]
        self.assertGreater(alone, 1e9)
        self.assertLess(abs(crowded / alone - 1), BUSY_SHIFT, (alone, crowded))

    @mock.patch.object(runbudget, "STALL_STEP", 0.25)
    @mock.patch.object(runbudget, "STALL_SECONDS", 3.0)
    def test_a_run_that_stops_using_cpu_is_killed_as_stalled(self):
        message, took = self.breach(HUNG_APART, work=ROOMY_WORK, wall_seconds=ROOMY)
        self.assertRegex(message, rf"^{ENTRY} stalled: it used \d+\.\d s of CPU in the last \d+ s, ")
        self.assertIn("python", message.lower())
        self.assertFalse(alive(int(self.out.read_text())))
        self.assertLess(took, ROOMY / 2)

    def test_a_command_that_cannot_start_fails_at_once(self):
        write_table(self.table, {ENTRY: ROOMY_WORK})
        started = time.monotonic()
        with self.assertRaises(OSError), contextlib.redirect_stderr(io.StringIO()):
            runbudget.run(
                [str(self.scratch / "no such command")], wall_seconds=ROOMY, table=self.table, entry=ENTRY
            )
        self.assertLess(time.monotonic() - started, 15)

    def test_a_process_hung_in_a_session_of_its_own_is_killed(self):
        message, _ = self.breach(HUNG_APART, work=ROOMY_WORK, wall_seconds=2)
        self.assertRegex(message, rf"^{ENTRY} broke its wall budget: \d+\.\d s of 2 s")
        self.assertFalse(alive(int(self.out.read_text())))

    def test_a_launcher_deaf_to_the_stop_signal_is_killed_within_the_grace(self):
        message, took = self.breach(DEAF_LAUNCHER, work=ROOMY_WORK, wall_seconds=2)
        self.assertRegex(message, rf"^{ENTRY} broke its wall budget")
        self.assertLess(took, 2 + runbudget.GRACE + 5)
        for pid in map(int, self.out.read_text().split()):
            self.assertFalse(alive(pid))

    def test_a_launcher_removes_its_temporary_files_in_the_grace(self):
        _, took = self.breach(TIDY_LAUNCHER, work=ROOMY_WORK, wall_seconds=2)
        self.assertFalse(Path(self.out.read_text()).exists())
        self.assertLess(took, 2 + runbudget.GRACE + 3)

    def test_an_orphan_left_running_is_killed_and_the_report_goes_to_standard_error(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code, stderr = self.run_quietly(ORPHANING, work=ROOMY_WORK, wall_seconds=ROOMY)
        self.assertEqual(code, 0)
        self.assertFalse(alive(int(self.out.read_text())), stderr)
        self.assertRegex(stderr, rf"WARN {ENTRY} exited and left these running, which are killed now:\n")
        self.assertRegex(
            stderr,
            rf"INFO {ENTRY}: [\d_]+ instructions of 1_000_000_000_000, \d+\.\d s CPU, \d+\.\d s wall of 60 s; the "
            r"rest of the machine kept \d+\.\d of \d+ cores busy\n$",
        )
        self.assertEqual(stdout.getvalue(), "")

    def test_hold_runs_the_script_once_with_no_input_and_passes_on_its_exit_code(self):
        script = self.script(
            "held.py", HELD.replace('print("past hold()"', 'print("past hold()", sys.stdin.read()')
        )
        write_table(self.table, {f"held.py 60 exit {self.out}": SMALL_WORK})
        held = subprocess.run(
            [sys.executable, str(script), "60", "exit", str(self.out)],
            input="typed",
            capture_output=True,
            text=True,
            timeout=PATIENCE,
        )
        self.assertEqual(held.returncode, 3, held.stderr)
        self.assertEqual(held.stdout, "past hold() \n")
        self.assertIn(f"held.py 60 exit {self.out}", reports(held.stderr))

    def test_hold_kills_a_run_past_its_instruction_budget_with_a_child_apart(self):
        held = self.held(ROOMY, "burn", self.out, work=SMALL_WORK)
        self.assertEqual(held.returncode, runbudget.BROKE, held.stderr)
        self.assert_instruction_breach(
            first_error(held.stderr), f"held.py 60 burn {self.out}", SMALL_WORK, overshoot=APART_OVERSHOOT
        )
        self.assertFalse(alive(int(self.out.read_text())))

    @unittest.skipIf(WINDOWS, "a signal ends a process on Unix alone")
    def test_hold_passes_on_a_signal_that_killed_the_script_as_128_plus_its_number(self):
        script = self.script(
            "held.py", "import runbudget\nrunbudget.hold(60)\nos.kill(os.getpid(), signal.SIGKILL)\n"
        )
        write_table(self.table, {"held.py": SMALL_WORK})
        held = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=PATIENCE)
        self.assertEqual(held.returncode, 128 + signal.SIGKILL, held.stderr)

    @unittest.skipIf(WINDOWS, "a test cannot press Ctrl-C in a Windows console")
    def test_ctrl_c_kills_the_run_with_everything_below_it(self):
        script = self.script("held.py", HELD)
        write_table(self.table, {f"held.py 600 hang {self.out}": ROOMY_WORK})
        supervisor = subprocess.Popen(
            [sys.executable, str(script), "600", "hang", str(self.out)], stderr=subprocess.PIPE, text=True
        )
        deadline = time.monotonic() + ROOMY
        while not self.out.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.2)
        supervisor.send_signal(signal.SIGINT)
        _, stderr = supervisor.communicate(timeout=PATIENCE)
        self.assertEqual(supervisor.returncode, 128 + signal.SIGINT, stderr)
        for pid in map(int, self.out.read_text().split()):
            self.assertFalse(alive(pid))

    def test_three_nested_holds_count_each_level_once_and_the_innermost_breaks_its_own_budget(self):
        script = str(self.scratch / "held.py")
        innermost = self.scratch / "innermost"
        inner = ["60", "burn", str(innermost)]
        middle = ["60", "nest", str(self.out), "1000000", script, *inner]
        outer = ["60", "nest", str(self.out), "1000000", script, *middle]
        inner_name, middle_name, outer_name = (
            " ".join(["held.py", *level]) for level in (inner, middle, outer)
        )
        held = self.held(
            *outer, entries={outer_name: ROOMY_WORK, middle_name: ROOMY_WORK, inner_name: SMALL_WORK}
        )
        self.assertEqual(held.returncode, runbudget.BROKE, held.stderr)
        self.assert_instruction_breach(
            first_error(held.stderr), inner_name, SMALL_WORK, overshoot=APART_OVERSHOOT
        )
        used = reports(held.stderr)
        self.assertEqual(set(used), {inner_name, middle_name, outer_name}, held.stderr)
        # Each level adds its own work, Python's start, 1 M additions and a supervisor's, once: counted twice, the
        # innermost would add the more than SMALL_WORK it retired again.
        for below, above in ((inner_name, middle_name), (middle_name, outer_name)):
            self.assertGreater(used[above][0], used[below][0])
            self.assertLess(used[above][0] - used[below][0], SMALL_WORK)
        self.assertFalse(alive(int(innermost.read_text())))

    def test_an_outer_hold_kills_a_nested_one_with_everything_below_it(self):
        inner = self.scratch / "inner"
        nested = ["600", "hang", str(inner)]
        outer = ["2", "nest", str(self.out), "1", str(self.scratch / "held.py"), *nested]
        outer_name = " ".join(["held.py", *outer])
        held = self.held(*outer, entries={outer_name: ROOMY_WORK, " ".join(["held.py", *nested]): ROOMY_WORK})
        self.assertEqual(held.returncode, runbudget.BROKE, held.stderr)
        self.assertRegex(held.stderr, rf"ERROR {re.escape(outer_name)} broke its wall budget")
        for pid in map(int, inner.read_text().split()):
            self.assertFalse(alive(pid))

    def test_an_outer_budget_breaks_on_work_below_it_that_keeps_within_its_own(self):
        inner = ["60", "work", str(self.out), str(4 * 10**7)]
        outer = ["60", "nest", str(self.out), "1", str(self.scratch / "held.py"), *inner]
        outer_name = " ".join(["held.py", *outer])
        held = self.held(*outer, entries={outer_name: SMALL_WORK, " ".join(["held.py", *inner]): ROOMY_WORK})
        self.assertEqual(held.returncode, runbudget.BROKE, held.stderr)
        # The inner script finishes its sum, one call, in the grace: its SIGTERM handler runs after it.
        self.assert_instruction_breach(first_error(held.stderr), outer_name, SMALL_WORK, overshoot=10**10)

    def test_a_run_given_a_clean_environment_holds_a_nested_hold_once_within_it(self):
        launcher = self.script("launcher.py", CLEAN_LAUNCHER)
        self.script("held.py", HELD)
        inner = ["60", "work", str(self.out), str(4 * 10**7)]
        inner_name = " ".join(["held.py", *inner])
        write_table(self.table, {"outer": ROOMY_WORK, inner_name: ROOMY_WORK})
        done = subprocess.run(
            [sys.executable, str(launcher), str(self.table), str(self.scratch / "held.py"), *inner],
            capture_output=True,
            text=True,
            timeout=PATIENCE,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        used = reports(done.stderr)
        self.assertEqual(set(used), {"outer", inner_name}, done.stderr)
        self.assertGreater(used["outer"][0], used[inner_name][0])
        self.assertLess(used["outer"][0] - used[inner_name][0], SMALL_WORK)

    def test_the_command_line_passes_on_the_exit_code_and_reports_on_standard_error(self):
        write_table(self.table, {"job": ROOMY_WORK})
        done = self.command_line("job", "import sys; print('out'); sys.exit(3)")
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual(done.stdout, "out\n")
        self.assertEqual(reports(done.stderr)["job"][1], ROOMY_WORK)

    def test_the_command_line_exits_broke_past_a_budget_and_unchecked_without_a_row(self):
        write_table(self.table, {"job": SMALL_WORK})
        burnt = self.command_line("job", "while True: pass")
        self.assertEqual(burnt.returncode, runbudget.BROKE, burnt.stderr)
        self.assertRegex(
            burnt.stderr, rf"ERROR job broke its instruction budget: [\d_]+ instructions of {SMALL_WORK:_}"
        )
        missing = self.command_line("another job", "pass")
        self.assertEqual(missing.returncode, runbudget.UNCHECKED)
        self.assertRegex(
            missing.stderr,
            r"ERROR another job has no instruction budget for .* `runbudget measure -- runbudget --table .* "
            r"--entry ['\"]another job['\"] --wall-seconds 60 -- ",
        )

    def command_line(self, entry, code):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "runbudget",
                "--table",
                str(self.table),
                "--entry",
                entry,
                "--wall-seconds",
                "60",
                "--",
                sys.executable,
                "-c",
                code,
            ],
            capture_output=True,
            text=True,
            timeout=PATIENCE,
            env={**os.environ, "PYTHONPATH": str(SRC)},
        )

    def test_measure_prints_what_every_level_of_each_table_measured_at_most_keeping_a_margin_set_there(self):
        script = self.script("held.py", HELD)
        other = self.scratch / "other"
        other.mkdir()
        second = other / "held.py"
        second.write_text(script.read_text())
        key = runbudget.platform_key()
        outer = f"held.py 60 nest {self.out} 1000000 {second} 60 work {self.out} 10000000"
        inner = f"held.py 60 work {self.out} 10000000"
        # The inner entry's table sets it a margin of its own already.
        (other / "budgets.toml").write_text(
            f"[{key}]\n{json.dumps(inner)} = {{ measured = 1, percent = 7 }}\n"
        )
        command = [sys.executable, script, 60, "nest", self.out, 10**6, second, 60, "work", self.out, 10**7]
        measured = self.measure(*command, runs=2)
        self.assertEqual(measured.returncode, 0, measured.stderr)
        counts = {
            json.loads(match[1]): [int(count) for count in match[2].split(", ")]
            for match in re.finditer(
                r"INFO .* \[[\w-]+\] (\".*\"): measured ([\d_, ]+); limit ", measured.stderr
            )
        }
        self.assertEqual(set(counts), {outer, inner}, measured.stderr)
        self.assertTrue(all(len(runs) == 2 for runs in counts.values()), counts)
        self.assertIn(f"limit {_table.Budget(max(counts[inner]), 7, 2 * 10**9).limit:_}, ", measured.stderr)
        blocks = {}
        for block in measured.stdout.strip().split("\n\n"):
            path, *rows = block.splitlines()
            blocks[Path(path.removeprefix("# "))] = rows
        self.assertEqual(
            blocks,
            {
                self.table.resolve(): [f"[{key}]", f"{json.dumps(outer)} = {max(counts[outer]):_}"],
                (other / "budgets.toml").resolve(): [
                    f"[{key}]",
                    f"{json.dumps(inner)} = {{ measured = {max(counts[inner]):_}, percent = 7 }}",
                ],
            },
        )
        # What it prints holds the next run.
        for path, rows in blocks.items():
            path.write_text("\n".join(rows) + "\n")
        within = subprocess.run(
            [str(part) for part in command], capture_output=True, text=True, timeout=PATIENCE
        )
        self.assertEqual(within.returncode, 0, within.stderr)

    def test_measure_through_the_command_line_holds_the_same_entry_to_its_work_and_keeps_its_output_apart(
        self,
    ):
        def summing(count, *before):
            return [
                *before,
                sys.executable,
                "-m",
                "runbudget",
                "--entry",
                "sum",
                "--wall-seconds",
                "60",
                "--",
                sys.executable,
                "-c",
                f"print('said'); sum(range({count}))",
            ]

        measured = self.measure(*summing(10**7))
        self.assertEqual(measured.returncode, 0, measured.stderr)
        self.assertRegex(
            measured.stdout, rf'^# {re.escape(str(self.table.resolve()))}\n\[[\w-]+\]\n"sum" = [\d_]+\n\n$'
        )
        self.assertIn("said\n", measured.stderr)
        self.table.write_text(measured.stdout)
        env = {**os.environ, "PYTHONPATH": str(SRC)}
        for count, code in ((10**7, 0), (10**8, runbudget.BROKE)):
            done = subprocess.run(
                summing(count), capture_output=True, text=True, env=env, cwd=self.scratch, timeout=PATIENCE
            )
            self.assertEqual(done.returncode, code, done.stderr)

    def test_measure_gives_no_number_when_a_run_fails_is_stopped_or_never_finishes(self):
        script = self.script("held.py", HELD)
        failing = self.script(
            "failing.py", f"subprocess.run([sys.executable, {str(script)!r}, '60', 'exit', 'x'])\n"
        )
        stopped = self.script(
            "stopped.py",
            f"subprocess.run([sys.executable, {str(script)!r}, '1', 'hang', {str(self.out)!r}])\n",
        )
        # Kills the supervisor of a held run outright, then what it ran, and exits 0.
        killing = self.script(
            "killing.py",
            f"out = Path({str(self.out)!r})\n"
            f"supervisor = subprocess.Popen([sys.executable, {str(script)!r}, '600', 'hang', str(out)])\n"
            "while not out.exists():\n    time.sleep(0.05)\n"
            "time.sleep(0.2)\nsupervisor.kill()\nsupervisor.wait()\n"
            "for pid in map(int, out.read_text().split()):\n"
            "    subprocess.run(['taskkill', '/F', '/PID', str(pid)] if os.name == 'nt' else ['kill', '-9', str(pid)])\n",
        )
        for command, expected in (
            ([sys.executable, failing], "exited with 3"),
            ([sys.executable, stopped], "was stopped: held.py 1 hang"),
            ([sys.executable, killing], "never finished: its supervisor was killed"),
        ):
            with self.subTest(expected):
                self.out.unlink(missing_ok=True)
                measured = self.measure(*command)
                self.assertEqual(measured.returncode, runbudget.UNCHECKED, measured.stderr)
                self.assertIn(expected, measured.stderr)
                self.assertEqual(measured.stdout, "")

    def test_measure_gives_no_number_when_its_runs_hold_different_runs(self):
        script = self.script("held.py", HELD)
        # Holds a run once the first time it runs, twice the second.
        varying = self.script(
            "varying.py",
            f"times = Path({str(self.scratch / 'times')!r})\n"
            "times.write_text(str(int(times.read_text()) + 1 if times.exists() else 1))\n"
            "for _ in range(int(times.read_text())):\n"
            f"    subprocess.run([sys.executable, {str(script)!r}, '60', 'work', 'x', '1000'], check=True)\n",
        )
        measured = self.measure(sys.executable, varying, runs=2)
        self.assertEqual(measured.returncode, runbudget.UNCHECKED, measured.stderr)
        self.assertIn("its runs held different runs", measured.stderr)
        self.assertIn('"held.py 60 work x 1000": held 1, 2 times', measured.stderr)
        self.assertEqual(measured.stdout, "")

    def test_measure_still_stops_a_stalled_run(self):
        quick = "runbudget.STALL_SECONDS, runbudget.STALL_STEP = 2.0, 0.25\nrunbudget.hold("
        script = self.script("held.py", HELD.replace("runbudget.hold(", quick))
        measured = self.measure(sys.executable, script, 600, "hang", self.out)
        self.assertEqual(measured.returncode, runbudget.BROKE, measured.stderr)
        self.assertRegex(measured.stderr, r"was stopped: held\.py 600 hang .* stalled")
        self.assertNotIn(f"[{runbudget.platform_key()}]", measured.stdout)
        for pid in map(int, self.out.read_text().split()):
            self.assertFalse(alive(pid))


@unittest.skipUnless(UNCOUNTED, "this machine counts instructions; BudgetTest holds runs to budgets")
class UncountedTest(Scratch):
    """Where instructions cannot be counted, every way into runbudget fails, saying why."""

    def test_a_run_fails_unchecked_for_the_reason_given_before_its_command_starts(self):
        write_table(self.table, {ENTRY: ROOMY_WORK})
        command = [sys.executable, "-c", f"open({str(self.out)!r}, 'w').close()"]
        with self.assertRaises(runbudget.Unchecked) as caught, contextlib.redirect_stderr(io.StringIO()):
            runbudget.run(command, wall_seconds=ROOMY, table=self.table, entry=ENTRY)
        self.assertIn(UNCOUNTED, str(caught.exception))
        self.assertFalse(self.out.exists())

    def test_hold_the_command_line_and_measure_exit_unchecked(self):
        script = self.scratch / "held.py"
        script.write_text(
            f"import sys\nsys.path.insert(0, {str(SRC)!r})\nimport runbudget\nrunbudget.hold(60)\n"
        )
        write_table(self.table, {"held.py": ROOMY_WORK, "job": ROOMY_WORK})
        env = {**os.environ, "PYTHONPATH": str(SRC)}
        for command in (
            [sys.executable, str(script)],
            [
                sys.executable,
                "-m",
                "runbudget",
                "--table",
                str(self.table),
                "--entry",
                "job",
                "--wall-seconds",
                "60",
                "--",
                sys.executable,
                "-c",
                "pass",
            ],
            [sys.executable, "-m", "runbudget", "measure", "--", sys.executable, str(script)],
        ):
            with self.subTest(command[1:3]):
                done = subprocess.run(command, capture_output=True, text=True, env=env, timeout=PATIENCE)
                self.assertEqual(done.returncode, runbudget.UNCHECKED, done.stderr)
                self.assertIn(UNCOUNTED, done.stderr)


class CommandLineTest(unittest.TestCase):
    def test_platform_prints_this_machines_row(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(command_line.main(["platform"]), 0)
        self.assertEqual(stdout.getvalue(), runbudget.platform_key() + "\n")

    def test_platform_where_runbudget_cannot_count_exits_unchecked_saying_why(self):
        stderr = io.StringIO()
        with mock.patch("platform.machine", return_value="riscv64"), contextlib.redirect_stderr(stderr):
            self.assertEqual(command_line.main(["platform"]), runbudget.UNCHECKED)
        self.assertIn("ERROR runbudget counts instructions on x86_64 and arm64", stderr.getvalue())

    def test_wall_seconds_that_are_no_positive_finite_number_are_a_usage_error(self):
        for wall in ("nan", "-1", "0", "inf", "soon"):
            with self.subTest(wall), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    command_line.main(["--wall-seconds", wall, "--", "true"])
                self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
