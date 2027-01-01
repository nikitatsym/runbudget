"""A run's processes on Linux, and the user-space instructions they retire.

The supervisor opens one hardware counter of user-space instructions on the thread that starts the command:
inherited by everything below it and enabled by the command's exec, so the supervisor's own work never counts.
On exec, the kernel can detach the counter if the process gains privileges or cannot read the executable.
The supervisor checks perf records for this loss, which the instruction count alone cannot show.
It is the run's child subreaper, so it finds the run's orphans among its own children, which is why it supervises
only from a process that has no children of its own.
"""

import ctypes
import errno
import mmap
import os
import platform
import select
import signal
import struct
import subprocess
import threading
import time
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor

import runbudget
from runbudget._common import Count, Process, left_running

_TICK = os.sysconf("SC_CLK_TCK")
_libc = ctypes.CDLL(None, use_errno=True)
_PR_SET_CHILD_SUBREAPER = 36
_PR_GET_CHILD_SUBREAPER = 37
_PERF_EVENT_OPEN = {"x86_64": 298, "aarch64": 241}.get(platform.machine())
_PERF_TYPE_HARDWARE = 0
_PERF_COUNT_HW_INSTRUCTIONS = 1
_PERF_FORMAT_TIMES = 1 | 2  # total time enabled, total time running
# disabled, inherit, exclude_kernel, exclude_hv, enable_on_exec
_PERF_FLAGS = 1 << 0 | 1 << 1 | 1 << 5 | 1 << 6 | 1 << 12
_PERF_TYPE_SOFTWARE = 1
_PERF_COUNT_SW_DUMMY = 9
_PERF_SAMPLE_TIME = 4
# mmap, comm, task, watermark, sample_id_all, use_clockid
_PERF_RECORD_FLAGS = _PERF_FLAGS | 1 << 8 | 1 << 9 | 1 << 13 | 1 << 14 | 1 << 18 | 1 << 25
# With perf's default clock, timestamps from different CPUs can put an exit before the corresponding exec.
_PERF_CLOCK = time.CLOCK_MONOTONIC_RAW
_PERF_RECORD_MMAP, _PERF_RECORD_LOST, _PERF_RECORD_COMM, _PERF_RECORD_EXIT = 1, 2, 3, 4
_PERF_RECORD_MISC_COMM_EXEC = 1 << 13
_PERF_FLAG_FD_CLOEXEC = 8
_PERF_PARANOID = "/proc/sys/kernel/perf_event_paranoid"
_PMUS = "/sys/bus/event_source/devices"
_KILL_STEP = 0.02
_SIGKILL_PATIENCE = 10.0
# perf_event_attr through clockid. The 40 bytes after wakeup cover fields this counter does not use.
_ATTR = struct.Struct("IIQQQQQI40xi")
# A counter's value with the times it was enabled and running, in nanoseconds.
_READING = struct.Struct("QQQ")
# Ring sizes must be powers of two in pages. Concurrent runs share the user's perf memory allowance.
_RING = max(32 * 1024, mmap.PAGESIZE)
# In the metadata page, data_head is the kernel's write position and data_tail is ours to advance.
_ENDS = struct.Struct("QQ")
_ENDS_AT = 1024
_TAIL_AT = 1032
# After the header: pid, tid for COMM and MMAP; pid, ppid, tid for EXIT. LOST has no process ID.
_RECORD = struct.Struct("IHHIII")
_QUAD = struct.Struct("Q")
# Allow PATH_MAX plus overhead for an MMAP record when checking for possible overflow.
_LONGEST_RECORD = 4096 + 128
_DROPPED = "runbudget cannot verify the count because process records may be missing"
_UNWATCHED = "the run used an unmonitored CPU where Linux may have stopped counting instructions"
_EVERY_CPU = range(1 << 14)
# While watching the command via pidfd, we need another pidfd and a /proc file to signal a process.
_TO_STOP = 3
_NEEDED = (
    "Each run needs a file descriptor (`ulimit -n`) and locked memory (kernel.perf_event_mlock_kb, "
    "`ulimit -l`) per CPU. Raise the relevant limit or, for locked memory, try fewer runs at once"
)
_fence_lock = threading.Lock()
_fence_lock.acquire()
# `start`, ticks after boot, tells a process from a later one that reuses its pid.
_Stat = namedtuple("_Stat", "pid parent state cpu name start")


def emulated_on():
    """None: runbudget does not tell emulation apart on Linux."""
    return None


def started(pid):
    """When the process `pid` started, in ticks after boot, which tells it from a later process with its pid; None
    when it does not run."""
    stat = _stat(pid)
    return None if stat is None or stat.state in (b"Z", b"X") else stat.start


class Tree:
    """The processes of one run: the command and every process below this one it led to."""

    def __init__(self):
        if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
            raise runbudget.Unchecked(
                "this process ignores SIGCHLD, by its own choice or its parent's, so the kernel would throw away the "
                "command's exit code: give the signal its default action first, as `env --default-signal=CHLD` does"
            )
        self._me = os.getpid()
        own = f"/proc/{self._me}/task/{threading.get_native_id()}/children"
        if not os.path.exists(own):
            raise runbudget.Unchecked(
                f"runbudget finds a run's processes through {own}, which needs a kernel with CONFIG_PROC_CHILDREN"
            )
        kinds = _core_pmus()
        if len(kinds) > 1:
            raise runbudget.Unchecked(
                f"this processor has cores of {len(kinds)} kinds ({', '.join(kinds)}), and runbudget does not hold "
                "runs on such a processor yet: its counter counts on one kind of core alone"
            )
        try:
            os.close(os.pidfd_open(self._me))
        except OSError as error:
            raise runbudget.Unchecked(
                f"runbudget signals a run's processes through pidfd_open, which this kernel refuses: {error}"
            ) from error
        stats = [stat for stat in map(_stat, _children(self._me)) if stat]
        live = [str(stat.pid) for stat in stats if stat.state != b"Z"]
        if live:
            raise runbudget.Unchecked(
                f"the supervising process has children already ({', '.join(live)}), whose orphans it could not "
                "tell from the run's: supervise from a process with none, such as the runbudget command"
            )
        # Exited children the caller has yet to reap are not the run's.
        self._foreign = {(stat.pid, stat.start) for stat in stats}
        subreaper = ctypes.c_int()
        _prctl(_PR_GET_CHILD_SUBREAPER, ctypes.byref(subreaper))
        self._was_subreaper = subreaper.value
        _prctl(_PR_SET_CHILD_SUBREAPER, ctypes.c_ulong(1))
        self._reaped = _reaped_cpu()
        self.child = None
        self._pidfd = None
        self._counter = None
        self._timer = None
        self._rings = []
        self._late = []
        self._newest = 0
        self._starting = {}
        self._lost = None

    @property
    def returncode(self):
        return self.child.returncode

    def start(self, command, cwd, env, act):
        """Set up counting, then start `command` unless `act` raises."""
        self._counter = _instruction_counter()
        opening = "the perf timer"
        try:
            self._timer = _dummy_event(-1, _PERF_FLAGS)  # on any CPU
            for cpu in _cpus():
                opening = f"the perf buffer for CPU {cpu}"
                self._rings.append(_Ring(cpu))
        except OSError as error:
            self._release()
            raise runbudget.Unchecked(f"cannot open {opening}: {error}. {_NEEDED}") from error
        act()
        try:
            # Starting the command can take fewer descriptors than stopping it.
            _check_free(_TO_STOP)
            self.child = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL)
            self._pidfd = os.pidfd_open(self.child.pid)
        except OSError as error:
            self._release()
            if self.child is not None:
                raise runbudget.Unchecked(
                    f"cannot watch the command with pidfd_open (PID {self.child.pid}): {error}"
                ) from error
            if error.errno == errno.EMFILE:
                raise runbudget.Unchecked(f"cannot start the command: {error}. {_NEEDED}") from error
            raise
        self._exit = select.poll()
        for descriptor in (self._pidfd, *(ring.descriptor for ring in self._rings)):
            self._exit.register(descriptor, select.POLLIN)

    def wait(self, timeout):
        """Wait up to `timeout` seconds. Return True if the command exited, False on timeout or perf activity."""
        if self._pidfd not in dict(self._exit.poll(timeout * 1000)):
            return False
        try:
            # Not Popen.wait(), which gives 0 for an exit code that something else took.
            _, status = os.waitpid(self.child.pid, 0)
        except ChildProcessError as error:
            raise runbudget.Unchecked(
                "something else in this process, such as a SIGCHLD handler that waits for every child, took the "
                "command's exit code"
            ) from error
        self.child.returncode = os.waitstatus_to_exitcode(status)
        # The next pass judges the records this one defers. If kill() fails, only that pass is left.
        self._look()
        return True

    def instructions(self):
        """The instructions the run has retired so far."""
        self._look()
        try:
            reading = os.read(self._counter, _READING.size)
        except OSError as error:
            raise runbudget.Unchecked(f"the run's instruction counter cannot be read: {error}") from error
        return Count(count(reading).value, self._lost, lost=True) if self._lost else count(reading)

    def final(self):
        """The instructions the run retired, once all of its processes have exited."""
        # The second pass handles any records the first one defers.
        self._look()
        self._look()
        # Time missing from the per-CPU total means the run used a CPU with no perf buffer.
        if self._lost is None and sum(_ran(ring.descriptor) for ring in self._rings) < _ran(self._timer):
            self._lost = _UNWATCHED
        # Each exec should have a matching code mapping or exit by now.
        if self._lost is None and (self._starting or any(ring.full for ring in self._rings)):
            self._lost = _DROPPED
        return self.instructions()

    def _look(self):
        """When perf detaches on exec, it reports EXIT before the program maps any code."""
        records = self._late
        # Free space in every ring before spending time parsing records.
        for data in [ring.read() for ring in self._rings]:
            records += _records(data)
        # A dropped MMAP can make a normal exit look like a detached counter.
        if self._lost is None and any(record[1] == _PERF_RECORD_LOST for record in records):
            self._lost = _DROPPED
        records.sort()
        # Defer new timestamps for one pass: a process can switch to a CPU whose ring we already read.
        until = self._newest
        self._late = [record for record in records if record[0] > until]
        if records:
            self._newest = records[-1][0]
        for _, kind, process, program in records[: len(records) - len(self._late)]:
            if kind == _PERF_RECORD_COMM:
                self._starting[process] = program
                continue
            program = self._starting.pop(process, None)
            if program is not None and kind == _PERF_RECORD_EXIT and self._lost is None:
                self._lost = (
                    f"Linux stopped counting instructions at {program} (the process may have gained privileges "
                    "or lacked read permission on the executable)"
                )

    def running(self):
        return [
            Process(stat.pid, stat.parent, stat.cpu, _command_line(stat))
            for stat in self._walk()
            if stat.state != b"Z"
        ]

    def kill(self):
        """Send SIGTERM, then SIGKILL after GRACE seconds. Raise Unchecked if SIGKILL is denied for every
        remaining process. Otherwise reap the children and return the run's CPU time in seconds."""
        term_until = time.monotonic() + runbudget.GRACE
        sent = set()
        empty = stuck = False
        while True:
            if self.child is not None:
                self.child.poll()
            processes = self._walk()
            if not processes:
                # A walk may miss a child while one of its siblings exits (proc_tid_children(5)), so only a second
                # empty one shows that none is left.
                if empty:
                    return _reaped_cpu() - self._reaped
                empty = True
                continue
            empty = False
            now = time.monotonic()
            if now > term_until + _SIGKILL_PATIENCE:
                raise RuntimeError(
                    f"{len(processes)} processes outlived SIGKILL by {_SIGKILL_PATIENCE:g} s: "
                    + ", ".join(f"{stat.pid} {stat.name.decode(errors='replace')}" for stat in processes)
                )
            # SIGCONT lets a stopped process act on its SIGTERM.
            numbers = (signal.SIGTERM, signal.SIGCONT) if now < term_until else (signal.SIGKILL,)
            alive = [stat for stat in processes if stat.state != b"Z"]
            refused = []
            for stat in alive:
                for number in numbers:
                    if (stat.pid, stat.start, number) in sent:
                        continue
                    if not _signal(stat, number):
                        # A process may drop privileges, letting us signal it on the next pass.
                        refused.append(stat)
                        break
                    sent.add((stat.pid, stat.start, number))
            # A single walk may miss a child we can still kill.
            if now >= term_until and refused and refused == alive:
                if stuck:
                    raise left_running((stat.pid, stat.name) for stat in refused)
                stuck = True
            else:
                stuck = False
            time.sleep(_KILL_STEP)

    def close(self):
        _prctl(_PR_SET_CHILD_SUBREAPER, ctypes.c_ulong(self._was_subreaper))
        if self._pidfd is not None:
            os.close(self._pidfd)
        self._release()

    def _release(self):
        """Free perf descriptors so kill() can open /proc files even if startup hit the descriptor limit."""
        for ring in self._rings:
            ring.close()
        self._rings.clear()
        for event in (self._counter, self._timer):
            if event is not None:
                os.close(event)
        self._counter = self._timer = None

    def _walk(self):
        """Every process of the run, each after its parent. Reaps the exited orphans this process adopted,
        whose CPU time then counts among its reaped children's."""
        child = self.child.pid if self.child is not None else None
        found = []
        seen = set()
        stack = [(pid, self._me) for pid in _children(self._me)]
        while stack:
            pid, parent = stack.pop()
            stat = None if pid in seen else _stat(pid)
            seen.add(pid)
            # Gone, the caller's own, or a later process that reused the pid outside the run. One reparented
            # meanwhile to a supervisor below is found under it next time.
            if stat is None or stat.parent not in (parent, self._me) or (pid, stat.start) in self._foreign:
                continue
            if stat.state == b"Z" and stat.parent == self._me and pid != child:
                os.waitpid(pid, 0)
                continue
            found.append(stat)
            stack += [(below, pid) for below in _children(pid)]
        return found


class _Ring:
    """A per-CPU perf buffer for this thread and the descendants that inherit its event."""

    def __init__(self, cpu):
        self.full = False
        self.descriptor = _dummy_event(cpu, _PERF_RECORD_FLAGS)
        try:
            self._memory = mmap.mmap(self.descriptor, mmap.PAGESIZE + _RING, trackfd=False)
        except OSError:
            os.close(self.descriptor)
            raise

    def read(self):
        """Return new records. `full` flags possible loss after the last batch, even on an empty read.

        The kernel can report LOST only when it has room to write another record.
        """
        head, tail = _ENDS.unpack_from(self._memory, _ENDS_AT)
        if head == tail:
            return b""
        # perf_event.h: a barrier between loading data_head and the records, another before storing data_tail.
        _fence()
        self.full = _RING - (head - tail) < _LONGEST_RECORD
        start = tail % _RING
        end = start + head - tail
        data = self._memory[mmap.PAGESIZE + start : mmap.PAGESIZE + min(end, _RING)]
        if end > _RING:
            data += self._memory[mmap.PAGESIZE : mmap.PAGESIZE + end - _RING]
        _fence()
        _QUAD.pack_into(self._memory, _TAIL_AT, head)
        return data

    def close(self):
        self._memory.close()
        os.close(self.descriptor)


def _dummy_event(cpu, flags):
    """Track CPU time without counting instructions. Use -1 for all CPUs combined."""
    attr = _ATTR.pack(
        _PERF_TYPE_SOFTWARE,
        _ATTR.size,
        _PERF_COUNT_SW_DUMMY,
        0,
        _PERF_SAMPLE_TIME,
        _PERF_FORMAT_TIMES,
        flags,
        _RING // 4,
        _PERF_CLOCK,
    )
    event = _perf_event_open(attr, cpu)
    if event < 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))
    return event


def _ran(event):
    """CPU time in nanoseconds. All timers share a clock, so the per-CPU times should sum to the total."""
    _, _, running = _READING.unpack(os.read(event, _READING.size))
    return running


def _records(data):
    """Yield time, type, PID (undefined for LOST) and name (exec only) for the records used by the supervisor."""
    at = 0
    while at < len(data):
        kind, misc, size, process, _, third = _RECORD.unpack_from(data, at)
        time_at = at + size - _QUAD.size
        program = None
        if kind == _PERF_RECORD_COMM and misc & _PERF_RECORD_MISC_COMM_EXEC:
            program = data[at + 16 : time_at].rstrip(b"\0").decode(errors="replace")
        at += size
        # The thread that calls exec takes the process ID, so only its EXIT can match the exec.
        exited = kind == _PERF_RECORD_EXIT and third == process
        if exited or program is not None or kind in (_PERF_RECORD_MMAP, _PERF_RECORD_LOST):
            yield *_QUAD.unpack_from(data, time_at), kind, process, program


def _fence():
    """Keep memory accesses on opposite sides of the lock operations in order, even on Arm."""
    _fence_lock.release()
    _fence_lock.acquire()


def _check_free(count):
    """Raise OSError unless this process can open `count` more file descriptors."""
    opened = []
    try:
        for _ in range(count):
            opened.append(os.open(os.devnull, os.O_RDONLY))
    finally:
        for descriptor in opened:
            os.close(descriptor)


def _cpus():
    """Find CPUs the command could switch to without changing the supervisor's affinity."""

    def widen():
        os.sched_setaffinity(0, _EVERY_CPU)
        return os.sched_getaffinity(0)

    with ThreadPoolExecutor(1) as another_thread:
        try:
            return another_thread.submit(widen).result()
        except OSError as error:
            raise runbudget.Unchecked(f"cannot find the CPUs the command could switch to: {error}") from error


def count(reading):
    """The count that a `reading` of the run's counter gives: the instructions, and why they fall short of the
    run's work, if they do."""
    if len(reading) != _READING.size:
        return Count(0, f"its counter read {len(reading)} bytes, not {_READING.size}")
    value, enabled, running = _READING.unpack(reading)
    if not value:
        return Count(value, "its instruction counter counted nothing")
    if running < enabled:
        return Count(
            value,
            f"its instructions were counted for {running / enabled:.4%} of the time its processes ran: the "
            "counter was shared with other perf users",
        )
    return Count(value, None)


def _instruction_counter():
    """A counter of the user-space instructions that every process this thread starts from now on, and
    everything they start in turn, retires from its exec on. Unchecked says why there is none."""
    if _PERF_EVENT_OPEN is None:
        raise runbudget.Unchecked(f"runbudget does not know perf_event_open's number on {platform.machine()}")
    attr = _ATTR.pack(
        _PERF_TYPE_HARDWARE,
        _ATTR.size,
        _PERF_COUNT_HW_INSTRUCTIONS,
        0,
        0,
        _PERF_FORMAT_TIMES,
        _PERF_FLAGS,
        0,
        0,
    )
    fd = _perf_event_open(attr, -1)  # on any CPU
    if fd >= 0:
        return fd
    number = ctypes.get_errno()
    reason = f"perf_event_open failed with {errno.errorcode.get(number, number)} ({os.strerror(number)})"
    if os.path.exists(_PERF_PARANOID):
        reason += f", kernel.perf_event_paranoid {_contents(_PERF_PARANOID).decode().strip()}"
    raise runbudget.Unchecked(
        f"user-space instructions cannot be counted here: {reason}. Among the causes: "
        "kernel.perf_event_paranoid above 2 for a process without CAP_PERFMON (or CAP_SYS_ADMIN, which "
        "Debian's level 3 asks for); a container whose seccomp profile or runtime refuses perf_event_open; a "
        "machine, virtual machine or container without a hardware instruction counter (ENOENT)."
    )


def _perf_event_open(attr, cpu):
    """Open a perf event on this thread. On failure return -1 and leave errno in ctypes."""
    return _libc.syscall(
        ctypes.c_long(_PERF_EVENT_OPEN),
        attr,
        ctypes.c_long(0),  # this thread
        ctypes.c_long(cpu),
        ctypes.c_long(-1),  # in no group
        ctypes.c_ulong(_PERF_FLAG_FD_CLOEXEC),
    )


def _core_pmus():
    """The names of the processor's core PMUs: more than one where its cores come in kinds. Like perf, takes
    "cpu" and every PMU that lists the CPUs it counts on."""
    if not os.path.isdir(_PMUS):
        return []
    return [
        name for name in sorted(os.listdir(_PMUS)) if name == "cpu" or os.path.exists(f"{_PMUS}/{name}/cpus")
    ]


def _prctl(option, argument):
    if _libc.prctl(option, argument, ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)):
        number = ctypes.get_errno()
        raise runbudget.Unchecked(
            f"prctl({option}), which makes the supervisor the run's child subreaper, failed: {os.strerror(number)}"
        )


def _unless_gone(function, *arguments):
    """`function(*arguments)` on a process, or None when it has exited and been reaped meanwhile."""
    try:
        return function(*arguments)
    except (FileNotFoundError, ProcessLookupError):
        # no-report: any process of a run may exit and be reaped at any moment, leaving nothing to read or kill
        return None


def _contents(path):
    with open(path, "rb") as file:
        return file.read()


def _read(path):
    """The contents of a /proc file, or None once its process is gone."""
    return _unless_gone(_contents, path)


def _children(pid):
    """The children of every thread of `pid`; a child belongs to the thread that started it."""
    found = []
    for thread in _unless_gone(os.listdir, f"/proc/{pid}/task") or []:
        found += map(int, (_read(f"/proc/{pid}/task/{thread}/children") or b"").split())
    return found


def _stat(pid):
    line = _read(f"/proc/{pid}/stat")
    if not line:
        return None
    name, _, rest = line.partition(b" (")[2].rpartition(b") ")
    fields = rest.split()
    # Its own user and system time, with those of the children it reaped.
    cpu = sum(map(int, fields[11:15])) / _TICK
    return _Stat(pid, int(fields[1]), fields[0], cpu, name, int(fields[19]))


def _reaped_cpu():
    """CPU seconds of the children this process has reaped, with those they reaped in turn."""
    times = os.times()
    return times.children_user + times.children_system


def _signal(stat, number):
    """Signal the process identified by PID and start time. Return False if permission was denied, True if
    the signal was sent or the process is gone."""
    pidfd = _unless_gone(os.pidfd_open, stat.pid)
    if pidfd is None:
        return True
    try:
        # Alive at this read, the process the pid names now is the one the pidfd holds.
        now = _stat(stat.pid)
        if now is None or now.start != stat.start:
            return True
        try:
            _unless_gone(signal.pidfd_send_signal, pidfd, number)
        except PermissionError:
            # no-report: kill() goes on to the other processes and names the ones it could not kill in its error
            return False
        return True
    finally:
        os.close(pidfd)


def _command_line(stat):
    line = _read(f"/proc/{stat.pid}/cmdline")
    if not line:
        return f"[{stat.name.decode(errors='replace')}]"
    return line.rstrip(b"\0").replace(b"\0", b" ").decode(errors="replace")
