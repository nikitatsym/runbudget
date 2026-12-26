"""Hold a run, with every process it starts, to a budget of processor instructions.

A run is either counted and held to its number, or it fails, saying why it could not be.
"""

import contextlib
import math
import os
import platform
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from runbudget._common import log

if sys.platform == "linux":
    from runbudget import _linux as _platform
elif sys.platform == "darwin":
    from runbudget import _macos as _platform
elif sys.platform == "win32":
    from runbudget import _windows as _platform
else:
    _platform = None

__all__ = ["BudgetExceeded", "Unchecked", "hold", "run", "platform_key"]

# The margin a measured number gets unless the run sets its own.
PERCENT = 20
EXTRA = 2_000_000_000
# Seconds between two reads of a run's count, however fast the processor and far the limit.
READ_STEP = 0.05
# How long a killed run has to exit on its stop signal, removing its temporary files, before it is killed outright.
GRACE = 2.0
# Exit codes of hold() and the command line: a run past its budget, and one that could not be checked.
BROKE = 124
UNCHECKED = 125
# Each names a process that must still run, as _token() gives it: the supervisor of a held script, which the
# script takes out of its environment, and `runbudget measure`, for every run below it. HELD goes on with "@" and
# the file the script removes to tell its supervisor that it reached hold().
HELD = "RUNBUDGET_HELD"
MEASURE = "RUNBUDGET_MEASURE"
SHOWN_PROCESSES = 12
SHOWN_COMMAND = 160
_ARCHITECTURES = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64"}
_SYSTEMS = {"linux": "linux", "darwin": "macos", "win32": "windows"}
_STOP = signal.SIGBREAK if sys.platform == "win32" else signal.SIGTERM
# Ctrl-C reaches the run as well, which shows it as it likes; the supervisor only kills the run.
_STOPS = (_STOP, signal.SIGINT)

_held = False


class BudgetExceeded(RuntimeError):
    """A run went past its instructions or its wall limit; whatever still ran was killed."""


class Unchecked(RuntimeError):
    """A run could not be checked: it has no number for this platform, nothing counts instructions here, or the
    count is not the run's whole work."""


def platform_key():
    """This machine's key in a budget: the operating system and the architecture Python runs as, such as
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


def hold(budget=None, *, limit=None, percent=PERCENT, extra=EXTRA, wall_seconds=None):
    """Hold the rest of this script's run, with every process it starts, to a number of instructions.

    `budget` is what the run took when it was measured, by platform: {"linux-x86_64": 12_660_000_000}. The run may
    take `percent` of that and `extra` instructions more. `limit`, given instead and by platform too, is an assigned
    number, with no margin. `wall_seconds` limits the run's wall time as well.

    Call it once, first thing in the script, from the main thread and before heavy imports: this process becomes
    the run's supervisor and starts the script again, from the top, as its child, where hold() returns. The child's
    standard input is the null device; SIGTERM (CTRL_BREAK on Windows) raises SystemExit in it, so `finally` blocks
    get GRACE seconds before the kill. The supervisor reports on standard error and exits with the child's exit code
    (128 + N when signal N killed it), BROKE past the budget, or UNCHECKED when the run could not be checked, as
    when the script came through standard input and so cannot start again.
    """
    global _held
    if _held:
        raise RuntimeError("hold() was already called in this process")
    _held = True
    budget = _Budget(budget, limit, percent, extra, wall_seconds)
    supervisor = os.environ.pop(HELD, None)
    if supervisor is None:
        sys.exit(_exit_code(lambda: _start_again(budget)))
    code = _exit_code(lambda: _go_on(supervisor))
    if code:
        sys.exit(code)
    signal.signal(_STOP, _terminated)


def run(
    command,
    budget=None,
    *,
    limit=None,
    percent=PERCENT,
    extra=EXTRA,
    wall_seconds=None,
    name=None,
    cwd=None,
    env=None,
):
    """Run `command` held to a number of instructions, given as to hold(), and return its exit code as
    subprocess.Popen.returncode gives it.

    The command runs in `cwd` with `env`, by default this process's, and the null device as its standard input. What
    it leaves running when it exits is killed. BudgetExceeded says what a run went past, Unchecked why it could not
    be checked; both and the report on standard error call it `name`, by default its command line. Call it from the
    main thread. On Linux this process must not ignore SIGCHLD, and must have no other children and start none
    meanwhile: it adopts every process orphaned below it. Runs side by side go through separate processes, such as
    the `runbudget` command.
    """
    code, breach = _supervise(
        command,
        _Budget(budget, limit, percent, extra, wall_seconds),
        name=name or _line(command),
        env=os.environ if env is None else env,
        stops=(_STOP,),
        cwd=cwd,
    )
    if breach:
        raise BudgetExceeded(breach)
    return code


class _Budget:
    """What a run is held to: `numbers` of instructions by platform, measured, which get a margin, or assigned,
    and the seconds of wall time it may take, or None."""

    def __init__(self, budget, limit=None, percent=PERCENT, extra=EXTRA, wall_seconds=None):
        if (budget is None) == (limit is None):
            raise ValueError("a run takes either a budget, which is what it measured, or an assigned limit")
        self.assigned = budget is None
        self.numbers = limit if self.assigned else budget
        for key, number in self.numbers.items():
            if type(number) is not int or number <= 0:
                raise ValueError(f"{key}: {number!r} is not a positive whole number of instructions")
        if self.assigned and (percent, extra) != (PERCENT, EXTRA):
            raise ValueError("a limit takes no margin: percent and extra go with a measured budget")
        if not (0 <= percent < math.inf and 0 <= extra < math.inf):
            raise ValueError(f"a margin is at least 0% and 0 instructions, not {percent}% and {extra}")
        if wall_seconds is not None and not 0 < wall_seconds < math.inf:
            raise ValueError(f"wall_seconds must be a positive finite number, not {wall_seconds!r}")
        self.percent, self.extra, self.wall_seconds = percent, extra, wall_seconds

    def most(self, key):
        """The most instructions the run may take on the platform `key`."""
        number = self.numbers[key]
        return number if self.assigned else number + math.ceil(number * self.percent / 100 + self.extra)

    def beside(self, key, used):
        """How the instructions `used` compare with the number for `key`, if there is one."""
        number = self.numbers.get(key)
        if number is None:
            return ""
        if self.assigned:
            return f", {used / number:.0%} of its limit of {number:_}"
        return f", was {number:_} ({used / number - 1:+.1%})"

    def missing(self, key):
        """What a run without a number for `key` lacks, and how to measure it."""
        kind = "limit" if self.assigned else "budget"
        others = f", only for {', '.join(self.numbers)}" if self.numbers else ""
        return f"has no {kind} for {key}{others}. Measure it: put `runbudget measure --` in front of the same command"

    def advice(self, key):
        """The limit of a run that went past it, and what to do about that."""
        if self.assigned:
            return (
                f"Its limit of {self.numbers[key]:_} is assigned, not measured: make the run cheaper, cutting its "
                "checks down to the key ones, and leave the limit as it is."
            )
        return (
            f"Its limit is {self.most(key):_}: {self.numbers[key]:_} measured before + {self.percent:g}% + "
            f"{self.extra:_}. Find what got dearer and make it cheaper, or raise the number on purpose: "
            "`runbudget measure --` in front of the same command prints the new one beside the old."
        )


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
    return _status(code)


def _status(code):
    """`code`, a Popen.returncode, as a shell gives it."""
    return 128 - code if code < 0 else code


def _token():
    """This process's pid and when it started, which no later process with its pid shares."""
    platform_key()
    return f"{os.getpid()}:{_platform.started(os.getpid())}"


def _check_live(variable, token):
    """Unchecked unless the process that `token`, the value of `variable`, names still runs."""
    pid, _, started = token.partition(":")
    now = _platform.started(int(pid)) if pid.isdecimal() else None
    if now is None or str(now) != started:
        raise Unchecked(
            f"{variable} is {token!r}, which names no runbudget that still runs: it was carried over from another "
            "run. Unset it"
        )


def _start_again(budget):
    """Supervise this script, started again from the top, and return its exit code and breach as _supervise() does."""
    # Started again, Python would take Windows' null device for a terminal and wait there for a program forever.
    if sys.argv[0] in ("", "-"):
        raise Unchecked(
            "hold() starts its script again from the top, and this one came through standard input, which cannot be "
            "read twice: put it in a file, or pass it to `python -c`"
        )
    name = " ".join([Path(sys.argv[0]).name, *sys.argv[1:]])
    descriptor, unreached = tempfile.mkstemp(prefix="runbudget-held-")
    os.close(descriptor)
    try:
        code, breach = _supervise(
            [sys.executable, *sys.orig_argv[1:]],
            budget,
            name=name,
            env={**os.environ, HELD: f"{_token()}@{unreached}"},
            stops=_STOPS,
        )
        if code == 0 and breach is None and os.path.exists(unreached):
            raise Unchecked(
                f"{name}: hold() started the script again, from the top and with empty standard input, and it exited "
                "before it reached hold(), so its work was not done. A script that comes through standard input goes "
                "in a file, or to `python -c`"
            )
        return code, breach
    finally:
        Path(unreached).unlink(missing_ok=True)


def _go_on(supervisor):
    """The exit code and breach, 0 and None, of a script that goes on under `supervisor`, the value of HELD."""
    token, _, unreached = supervisor.partition("@")
    _check_live(HELD, token)
    Path(unreached).unlink(missing_ok=True)
    return 0, None


def _supervise(command, budget, *, name, env, stops, cwd=None):
    """Run `command` as run() does and return its exit code and the breach message or None. The signals in `stops`
    raise SystemExit meanwhile."""
    key = platform_key()
    measuring = os.environ.get(MEASURE)
    limit = None
    if measuring is not None:
        _check_live(MEASURE, measuring)
        env = {**env, MEASURE: measuring}
    elif key in budget.numbers:
        limit = budget.most(key)
    else:
        raise Unchecked(f"{name} {budget.missing(key)}")
    started = time.monotonic()
    wall = None
    with _Signals(stops) as signals:
        tree = _platform.Tree()
        try:
            tree.start(command, cwd, env)
            stopped = _watch(tree, limit, budget.wall_seconds, started)
            wall = time.monotonic() - started
            if stopped is None and (left := tree.running()):
                log("WARN", f"{name} exited and left these running, which are killed now:\n{_listing(left)}")
        finally:
            # Each step runs even when one before it failed: the last failure is raised, with those before it in
            # its context.
            with signals.waiting():
                try:
                    cpu = tree.kill()
                    count = None if wall is None else tree.final()
                finally:
                    tree.close()
    spent = f"{count.value:_} instructions on {key}"
    took = f"{cpu:.1f} s CPU, {wall:.1f} s wall"
    running = (
        f"\nRunning when it was stopped, with the CPU seconds of each:\n{_listing(stopped)}"
        if stopped
        else ""
    )
    if _past(count, limit):
        end = "exited" if stopped is None else "was stopped"
        advice = budget.advice(key)
        return tree.returncode, f"{name} broke its budget: {spent} when it {end}, {took}. {advice}{running}"
    if budget.wall_seconds is not None and wall >= budget.wall_seconds:
        return tree.returncode, (
            f"{name} broke its wall limit of {budget.wall_seconds:g} s: {spent}, {took}.{running}"
        )
    if count.problem:
        end = "is not checked" if stopped is None else "was stopped unchecked"
        raise Unchecked(f"{name}: {count.problem}, so the run {end}")
    if tree.returncode:
        log("INFO", f"{name} exited with {_status(tree.returncode)} after {spent}; {took}")
    else:
        log("INFO", f"{name}: {spent}{budget.beside(key, count.value)}; {took}")
    return tree.returncode, None


def _watch(tree, limit, wall_seconds, started):
    """Wait until the command exits and return None, or until the run is past `limit` instructions or
    `wall_seconds`, None being no limit, or its count is lost for good, and return the processes running then."""
    while not tree.wait(READ_STEP):
        late = wall_seconds is not None and time.monotonic() - started >= wall_seconds
        count = tree.instructions()
        if _past(count, limit) or not count.floor or late:
            return tree.running()
    return None


def _past(count, limit):
    """Whether `count` proves a run past `limit`. One that missed part of the run does; one that may hold work that
    was not the run's proves nothing."""
    return limit is not None and count.floor and count.value > limit


def _line(command):
    """`command` as a line for this system's shell."""
    parts = [str(part) for part in command]
    return subprocess.list2cmdline(parts) if sys.platform == "win32" else shlex.join(parts)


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


class _Signals:
    """For the duration, the signals `stops` raise SystemExit, so that the run is killed before this process exits,
    and SIGINT, when it is not one of them, does what it did."""

    def __init__(self, stops):
        self._stops = stops
        self._arrived = None

    def __enter__(self):
        self._previous = {number: signal.getsignal(number) for number in {*self._stops, signal.SIGINT}}
        for number in self._previous:
            signal.signal(number, self._handle)
        return self

    def __exit__(self, *error):
        for number, handler in self._previous.items():
            signal.signal(number, handler)

    @contextlib.contextmanager
    def waiting(self):
        """For the duration, the signals wait, and the first that came acts at its end."""
        self._arrived = []
        try:
            yield
        finally:
            arrived, self._arrived = self._arrived, None
            for number in arrived[:1]:
                signal.raise_signal(number)

    def _handle(self, number, frame):
        previous = self._previous[number]
        if self._arrived is not None:
            self._arrived.append(number)
        elif number in self._stops:
            raise SystemExit(128 + number)
        elif callable(previous):
            previous(number, frame)
        elif previous != signal.SIG_IGN:
            raise KeyboardInterrupt
