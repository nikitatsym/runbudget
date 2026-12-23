"""Hold a run to an instruction budget, counted over every process it starts, and kill it when it stalls or
outlasts its wall budget.

Budgets live in a table next to the code they hold, one row per platform as platform_key() names it: what each
run retired when `runbudget measure -- COMMAND` measured it. A run's limit is that plus a margin, 3% and 2 G
unless its entry sets its own. A run is either counted and held to its budget, or it fails, saying why. An entry
script calls `hold()` first thing; a launcher that needs a budget of its own for one child calls `run()`; any
other program runs under the `runbudget` command.
"""

import contextlib
import functools
import json
import math
import os
import platform
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

from runbudget import _measure, _table
from runbudget._common import log

if sys.platform == "linux":
    from runbudget import _linux as _platform
elif sys.platform == "darwin":
    from runbudget import _macos as _platform
elif sys.platform == "win32":
    from runbudget import _windows as _platform
else:
    _platform = None

__all__ = ["BudgetExceeded", "Unchecked", "hold", "run", "platform_key", "TABLE"]

# The table an entry script's budgets come from, next to the script.
TABLE = "budgets.toml"
# How long a killed run has to exit on its stop signal, removing its temporary files, before it is killed outright.
GRACE = 2.0
# A run whose processes together use less than STALL_SHARE of one core over STALL_SECONDS has stalled.
STALL_SECONDS = 120.0
STALL_SHARE = 0.01
# How often the run's CPU time is read for the stall check.
STALL_STEP = 5.0
# Instructions a core retires in a second at most, 5 GHz at 4 a cycle: how soon a run may reach its budget, which
# spaces the reads of its count. A rough figure, which bounds no overshoot.
PEAK_RATE = 2e10
SHORTEST_WAIT = 0.05
# Exit codes of hold() and the command line: a run past a budget, and one that could not be checked.
BROKE = 124
UNCHECKED = 125
HELD = "RUNBUDGET_HELD"
CORES = os.cpu_count()
SHOWN_PROCESSES = 12
SHOWN_COMMAND = 160
_ARCHITECTURES = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}
_SYSTEMS = {"linux": "linux", "darwin": "macos", "win32": "windows"}

_held = False
# While a run is killed and cleaned up, the stop signals that arrive meanwhile; None otherwise.
_deferred = None


class BudgetExceeded(RuntimeError):
    """A run went past its instruction or wall budget, or stalled, and was killed with every process it
    started."""


class Unchecked(RuntimeError):
    """A run's work could not be checked against a budget: its platform has no row in the table, nothing
    counts instructions where it runs, or the count missed part of it."""


def platform_key():
    """This machine's row in a budget table: the operating system and the architecture Python runs as, such as
    "linux-x86_64", "macos-arm64" or "windows-x86_64". Unchecked when runbudget cannot count there."""
    machine = _ARCHITECTURES.get(platform.machine().lower())
    if _platform is None or machine is None:
        raise Unchecked(
            f"runbudget counts instructions on x86_64 and arm64 under Linux, macOS and Windows, not on "
            f"{platform.machine()} under {sys.platform}"
        )
    emulated = _platform.emulated_on()
    if emulated:
        raise Unchecked(
            f"this Python runs as {machine} under emulation on {emulated}, so the processor would count the "
            f"translated code; run runbudget with a native {emulated} Python"
        )
    return f"{_SYSTEMS[sys.platform]}-{machine}"


def hold(wall_seconds, *, table=None, entry=None):
    """Hold the rest of this script's run, with every process it starts, to its instruction budget and to
    `wall_seconds` of wall time.

    The budget is this platform's row in `table`, by default `budgets.toml` next to the script, for `entry`, by
    default the script's name and arguments, as in "dev.py check". Call it first thing in an entry script, from
    the main thread, before heavy imports: this process becomes the run's supervisor and starts the script
    again, from the top, as its child, where hold() returns. The child's standard input is the null device, and
    it takes the one-time marker its supervisor leaves it in RUNBUDGET_HELD; a marker that is not its own
    supervisor's, as one an environment carried on to another process, fails it with UNCHECKED. Once the run is
    over the supervisor reports on standard error the instructions, CPU and wall time it used and exits with the
    child's exit code (128 + N when signal N killed it). Past a budget or stalled it kills the whole run and exits
    BROKE; a run that cannot be checked exits UNCHECKED; either way it says why. In the child, SIGTERM
    (CTRL_BREAK on Windows) raises SystemExit, so `finally` blocks get the grace before the kill. A held script
    that runs another held script holds that one to its own budget as well.
    """
    global _held
    if _held:
        raise RuntimeError("hold() was already called in this process")
    _held = True
    marker = os.environ.pop(HELD, None)
    if marker is not None:
        code = _exit_code(lambda: _claim(marker))
        if code:
            sys.exit(code)
        signal.signal(_STOP, _terminated)
        return
    script = Path(sys.argv[0]).resolve()
    name = " ".join([script.name, *sys.argv[1:]])

    def supervise():
        with _marker() as path:
            return _supervise(
                [sys.executable, *sys.orig_argv[1:]],
                wall_seconds=wall_seconds,
                table=Path(table) if table else script.with_name(TABLE),
                entry=entry or name,
                name=name,
                cwd=None,
                env={**os.environ, HELD: path},
                stops=_STOPS,
                hint=sys.orig_argv,
            )

    sys.exit(_exit_code(supervise))


def run(command, *, wall_seconds, table, entry, name=None, cwd=None, env=None):
    """Run `command` within its instruction budget, the row for `entry` in `table` for this platform, and
    `wall_seconds` of wall time, counted over every process it starts, and return its exit code as
    subprocess.Popen.returncode gives it.

    The command runs in `cwd` with `env`, by default this process's, and the null device as its standard input.
    The calling process supervises the run from its main thread, and on Linux must have no other children and
    start none meanwhile: it adopts every process orphaned below it. Runs side by side go through separate
    processes, such as the `runbudget` command. Reports `name`, by default `entry`, with the instructions, CPU
    and wall time used, on standard error. Past a budget or stalled, the run is killed with everything it started
    and BudgetExceeded says which, its limit, what was used and what was running. Unchecked says why a run could
    not be checked; a missing budget names the command that measures it, by the command line this process was
    started with. Whatever the command leaves running when it exits is killed too.
    """
    code, breach = _supervise(
        command,
        wall_seconds=wall_seconds,
        table=Path(table),
        entry=entry,
        name=name or entry,
        cwd=cwd,
        env=os.environ if env is None else env,
        stops=(_STOP,),
        hint=sys.orig_argv,
    )
    if breach:
        raise BudgetExceeded(breach)
    return code


_STOP = signal.SIGBREAK if sys.platform == "win32" else signal.SIGTERM
# Ctrl-C reaches the run as well, which shows it as it likes; the supervisor only kills the run.
_STOPS = (_STOP, signal.SIGINT)


def _exit_code(supervise):
    """The exit code a process that ends once `supervise()` is over ends with; `supervise` returns a run's exit
    code and its breach message or None."""
    try:
        code, breach = supervise()
    except Unchecked as unchecked:
        # no-report: hold() and the runbudget command end their process here, passing the error to the parent through standard error and exit code 125
        log("ERROR", unchecked)
        return UNCHECKED
    if breach:
        log("ERROR", breach)
        return BROKE
    return 128 - code if code < 0 else code


def _identity():
    """This process's pid and when it started, which no later process with its pid shares; Unchecked where
    runbudget cannot run."""
    platform_key()
    return {"pid": os.getpid(), "started": _platform.started(os.getpid())}


def _runs(identity):
    """Whether the process `identity`, as _identity() gave it, still runs."""
    platform_key()
    return _platform.started(identity["pid"]) == identity["started"]


@contextlib.contextmanager
def _marker():
    """The path of a one-time marker for the run's child, naming this process as its supervisor."""
    identity = _identity()
    descriptor, path = tempfile.mkstemp(prefix="runbudget-held-", suffix=".json")
    with os.fdopen(descriptor, "w") as file:
        json.dump(identity, file)
    try:
        yield path
    finally:
        Path(path).unlink(missing_ok=True)


def _claim(marker):
    """Take the one-time marker that the hold() supervising this process left it, and return the exit code and
    breach of a run that goes on: 0 and None. Unchecked when it is no such marker or its supervisor has exited."""
    try:
        supervisor = json.loads(Path(marker).read_text())
        os.unlink(marker)
        running = _runs(supervisor)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Unchecked(
            f"{HELD} names {marker}, which is no marker a supervising hold() left for this process ({error!r}): "
            f"the environment of a held script reached a process its supervisor did not start. Unset {HELD} there"
        ) from error
    if not running:
        raise Unchecked(f"{HELD} names a supervisor, process {supervisor['pid']}, that has exited")
    return 0, None


def _supervise(command, *, wall_seconds, table, entry, name, cwd, env, stops, hint):
    """Run `command` as run() does and return its exit code and the breach message, if any. The signals in
    `stops` raise SystemExit meanwhile, so that the run is killed before this process exits."""
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("a run is supervised from the main thread, where stop signals arrive")
    measuring = _measure.current()
    if measuring is None:
        _check_wall(wall_seconds)
        budget = _table.budget(table, platform_key(), entry, name, _measure_command(hint))
        code, breach, _ = _hold_to(budget, command, wall_seconds, name=name, cwd=cwd, env=env, stops=stops)
        return code, breach
    # Recorded before anything can fail, so that a failure its command ignores leaves the measure without a number.
    record = measuring.start(table, entry)
    key = ended = None
    try:
        _check_wall(wall_seconds)
        key = platform_key()
        ended = _hold_to(None, command, wall_seconds, name=name, cwd=cwd, env=env, stops=stops)
        return ended[:2]
    finally:
        record.end(key, ended, sys.exception())


def _check_wall(wall_seconds):
    if not (type(wall_seconds) in (int, float) and math.isfinite(wall_seconds) and wall_seconds > 0):
        raise ValueError(f"wall_seconds must be a positive finite number of seconds, not {wall_seconds!r}")


def _hold_to(budget, command, wall_seconds, *, name, cwd, env, stops):
    """Run `command` held to `budget`, a _table.Budget or None under a measure, and `wall_seconds`, and return its
    exit code, the breach message or None, and its count."""
    global _deferred
    limit = None if budget is None else budget.limit
    env = {**env, **_measure.passed_on()}
    started = time.monotonic()
    busy = _platform.machine_busy()
    arrived = []
    with _stopping(stops):
        tree = _platform.Tree()
        watched = False
        try:
            try:
                tree.start(command, cwd, env)
                broken = _watch(tree, limit, wall_seconds, started)
                wall = time.monotonic() - started
                if broken is None:
                    left = tree.running()
                    if left:
                        log(
                            "WARN",
                            f"{name} exited and left these running, which are killed now:\n{_listing(left)}",
                        )
                watched = True
            finally:
                # Stop signals wait until the run is killed and cleaned up. Each step runs even when one before it
                # failed: the last failure is raised, with those before it in its context.
                _deferred = arrived
                try:
                    try:
                        cpu = tree.kill()
                        counted = tree.final() if watched else None
                    finally:
                        tree.close()
                finally:
                    _deferred = None
        finally:
            for number in arrived[:1]:
                signal.raise_signal(number)
    code = tree.returncode
    elapsed = time.monotonic() - started
    other = max(0.0, _platform.machine_busy() - busy - cpu) / elapsed
    rest = (
        f"{cpu:.1f} s CPU, {wall:.1f} s wall of {wall_seconds:g} s; the rest of the machine kept {other:.1f} of "
        f"{CORES} cores busy"
    )
    work = f"{counted.value:_} instructions" + (" measured" if limit is None else f" of {limit:_}")
    log("INFO", f"{name}: {work}, {rest}")
    # A count that fell short is still a floor, so reaching the budget is a breach; one that may hold work that
    # was not the run's proves none, even when a live read seemed to.
    if broken is not None and broken[0] == "instruction" and not counted.floor:
        broken = None
    if broken is None and limit is not None and counted.floor and counted.value >= limit:
        broken = "instruction", limit, []
    if broken is None and wall >= wall_seconds:
        broken = "wall", wall_seconds, []
    breach = _breach(name, *broken, counted.value, wall, cpu, other, budget) if broken else None
    if breach is None and counted.problem:
        raise Unchecked(f"{name}: {counted.problem}, so the run is not checked")
    return code, breach, counted


def _measure_command(hint):
    """The command that measures the budgets of the runs `hint`, a command line, holds."""
    join = subprocess.list2cmdline if sys.platform == "win32" else shlex.join
    return f"runbudget measure -- {join(hint)}"


def _watch(tree, budget, wall_seconds, started):
    """Wait until the command exits and return None, or until a budget runs out or the run stalls and
    return the budget or "stall", its limit and the processes running."""
    used = 0
    # Seconds since the start and the run's CPU seconds then, the oldest at least STALL_SECONDS back once
    # the run has gone on that long.
    samples = deque([(0.0, 0.0)])
    while True:
        wall = time.monotonic() - started
        timeout = min(wall_seconds, samples[-1][0] + STALL_STEP) - wall
        if budget is not None:
            timeout = min(timeout, (budget - used) / (CORES * PEAK_RATE))
        if tree.wait(max(SHORTEST_WAIT, timeout)):
            return None
        wall = time.monotonic() - started
        if budget is not None:
            count = tree.instructions()
            used = count.value
            if count.floor and used >= budget:
                return "instruction", budget, tree.running()
        if wall >= wall_seconds:
            return "wall", wall_seconds, tree.running()
        if wall >= samples[-1][0] + STALL_STEP:
            samples.append((wall, tree.cpu()))
            while len(samples) > 1 and wall - samples[1][0] >= STALL_SECONDS:
                samples.popleft()
            since, before = samples[0]
            if wall - since >= STALL_SECONDS and samples[-1][1] - before < STALL_SHARE * (wall - since):
                return ("stall", (wall - since, samples[-1][1] - before), tree.running())


def _breach(name, kind, limit, running, instructions, wall, cpu, other, budget):
    if kind == "stall":
        start = f"{name} stalled: it used {limit[1]:.1f} s of CPU in the last {limit[0]:.0f} s"
    elif kind == "instruction":
        start = (
            f"{name} broke its instruction budget: {instructions:_} instructions of {limit:_} ({budget}) in "
            f"{cpu:.1f} s CPU"
        )
    else:
        start = f"{name} broke its wall budget: {wall:.1f} s of {limit:g} s"
    message = f"{start}, while the rest of the machine kept {other:.1f} of {CORES} cores busy."
    if not running:
        return message + " It had exited by then."
    return (
        f"{message} It was killed with every process it started; running at that moment, with the CPU "
        f"seconds each had used:\n{_listing(running)}"
    )


def _listing(processes):
    """One line per process, each under its parent."""
    pids = {process.pid for process in processes}
    below = {}
    for process in processes:
        below.setdefault(process.parent if process.parent in pids else None, []).append(process)
    lines = []
    stack = [(0, process) for process in reversed(below.get(None, []))]
    while stack:
        depth, process = stack.pop()
        lines.append(f"{process.cpu:8.1f}  {'  ' * depth}{process.command[:SHOWN_COMMAND]}")
        stack += [(depth + 1, child) for child in reversed(below.get(process.pid, []))]
    if len(lines) > SHOWN_PROCESSES:
        lines[SHOWN_PROCESSES:] = [f"... and {len(lines) - SHOWN_PROCESSES} more"]
    return "\n".join(lines)


def _terminated(number, frame):
    # Once only: a run's processes get the stop signal from every supervisor above them.
    signal.signal(number, signal.SIG_IGN)
    raise SystemExit(128 + number)


@contextlib.contextmanager
def _stopping(stops):
    """For the duration, the signals `stops` raise SystemExit, so that the run is killed before this process
    exits, and SIGINT, when it is not one of them, does what it did; while the run is killed, they wait."""
    previous = {number: signal.getsignal(number) for number in {*stops, signal.SIGINT}}
    for number, handler in previous.items():
        signal.signal(number, functools.partial(_stopped, number in stops, handler))
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _stopped(stop, previous, number, frame):
    if _deferred is not None:
        _deferred.append(number)
    elif stop:
        raise SystemExit(128 + number)
    elif callable(previous):
        previous(number, frame)
    elif previous != signal.SIG_IGN:
        raise KeyboardInterrupt
