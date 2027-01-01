"""A run's processes on macOS, and the instructions they retire.

The command runs as a one-shot launchd job in the user's domain, which gives it a resource coalition of its own:
every process it starts joins it, and the coalition's usage, which a user may read, sums the instructions and
CPU time of the processes that run and of those that have exited, until launchd removes the job. The job is
_job.py, which starts the command only once the supervisor has read the coalition's usage before it.

A run held under another one runs in a coalition of its own too: before its command starts, its supervisor
registers the coalition, with its usage then, in the directory of every supervisor above it, which
RUNBUDGET_OUTER names, and hands on its last reading once its processes have exited. A process launchd starts
for the run on another's request escapes, and so does a run whose command clears RUNBUDGET_OUTER.
"""

import ctypes
import errno
import json
import os
import plistlib
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from collections import namedtuple
from pathlib import Path

import runbudget
from runbudget._common import Count, Process, left_running, read_json, write_json

_libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
_PROC_PIDCOALITIONINFO = 20
# CTL_KERN, KERN_PROC, KERN_PROC_PID: sysctl can read root's process details when PROC_PIDTBSDINFO cannot.
_KERN_PROC_PID = (1, 14, 1)
# struct kinfo_proc: p_starttime in seconds and microseconds, p_stat, p_comm and e_ppid.
_KINFO_PROC = struct.Struct("<qi24xB206x17s300xi84x")
_SZOMB = 5
# struct coalition_resource_usage, as uint64_t fields.
_CPU_TIME = 3
_CPU_INSTRUCTIONS = 31
_USAGE_FIELDS = 64
_SOL_LOCAL = 0
_LOCAL_PEERPID = 2
_OUTER = "RUNBUDGET_OUTER"
_JOB = Path(__file__).with_name("_job.py")
# How long launchd may take to start the job, and the job to answer.
_START_PATIENCE = 30.0
_KILL_STEP = 0.02
_SIGKILL_PATIENCE = 10.0
_EXIT_PATIENCE = 10.0
# Every run waits for its job, which can exit in a millisecond.
_EXIT_STEP = 0.001


_Info = namedtuple("_Info", "start parent name")


class _RusageInfo(ctypes.Structure):
    # rusage_info_v0: what proc_pid_rusage gives every macOS release.
    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64),
        ("ri_system_time", ctypes.c_uint64),
        ("rest", ctypes.c_uint64 * 8),
    ]


class _Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


_timebase = _Timebase()
_libc.mach_timebase_info(ctypes.byref(_timebase))
# Seconds in one tick of mach_absolute_time, the unit of the coalition's and the processes' CPU time.
_TICK = _timebase.numer / _timebase.denom / 1e9


def emulated_on():
    """ "arm64" when this Python runs under Rosetta, None when it runs natively."""
    translated = ctypes.c_int(0)
    size = ctypes.c_size_t(ctypes.sizeof(translated))
    if _libc.sysctlbyname(b"sysctl.proc_translated", ctypes.byref(translated), ctypes.byref(size), None, 0):
        return None
    return "arm64" if translated.value else None


def started(pid):
    """When the process `pid` started, in microseconds, which tells it from a later process with its pid; None
    when it does not run."""
    info = _info(pid)
    return None if info is None else info.start


class Tree:
    """The processes of one run: a launchd job and everything in its resource coalition, with the coalitions
    of the runs held below it."""

    def __init__(self):
        # Check the size of kinfo_proc before starting a command we might not be able to stop.
        _info(os.getpid())
        self._outer = [Path(path) for path in os.environ.get(_OUTER, "").split(os.pathsep) if path]
        for directory in self._outer:
            _check_outer(directory)
        self._directory = Path(tempfile.mkdtemp(prefix="runbudget-"))
        (self._directory / "coalitions").mkdir()
        self._label = f"runbudget.{os.getpid()}.{time.monotonic_ns()}"
        self._domain = f"user/{os.getuid()}"
        self._loaded = False
        self._start_by = None
        self._act = None
        self._spec = None
        self._listener = None
        self._job_socket = None
        self._job = None
        self._job_info = None
        self._coalition = None
        self._before = None
        self._registered = []
        # What each run below used, by its registration's path, once that run is over.
        self._finished = {}
        self._final = None
        # Whether the job was told to start the command, and whether it said how the command ended or went away.
        self._went = False
        self._answered = False
        self._ended = None

    @property
    def returncode(self):
        if self._ended is None:
            raise runbudget.Unchecked(
                "the launchd job of the run exited without saying how its command ended"
            )
        return self._ended

    def start(self, command, cwd, env, act):
        """Ask launchd to start the job. The job starts `command` only when wait() gives the go-ahead, unless
        `act`, called just before that, raises."""
        self._act = act
        outer = [*map(str, self._outer), str(self._directory)]
        self._spec = {
            "command": [os.fspath(part) for part in command],
            # The job runs in launchd's working directory, not this process's.
            "cwd": os.path.abspath(cwd or os.getcwd()),
            "env": {**env, _OUTER: os.pathsep.join(outer)},
        }
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(self._directory / "socket"))
        self._listener.listen(1)
        plist = self._directory / "job.plist"
        plist.write_bytes(
            plistlib.dumps(
                {
                    "Label": self._label,
                    "ProgramArguments": [
                        sys.executable,
                        "-I",
                        "-B",
                        str(_JOB),
                        str(self._directory),
                        *([] if self._outer else [f"{self._domain}/{self._label}"]),
                    ],
                    "RunAtLoad": True,
                    "KeepAlive": False,
                    # The run leaves its own processes behind; runbudget, not launchd, kills them.
                    "AbandonProcessGroup": True,
                    "ProcessType": "Interactive",
                    "StandardInPath": "/dev/null",
                    "StandardErrorPath": str(self._directory / "job.err"),
                    # The user domain loads a job only for a Background session; the list fits a gui domain too.
                    "LimitLoadToSessionType": ["Aqua", "Background", "StandardIO"],
                }
            )
        )
        loaded = _launchctl("bootstrap", self._domain, str(plist))
        if loaded.returncode:
            raise runbudget.Unchecked(
                f"launchctl bootstrap {self._domain} failed with {loaded.returncode}, so the run gets no coalition "
                f"to be counted in: {loaded.stderr.strip()}"
            )
        self._loaded = True
        self._start_by = time.monotonic() + _START_PATIENCE

    def _go(self):
        """Register the job's coalition with every enclosing run before letting it start the command."""
        self._job_socket, _ = self._listener.accept()
        self._job_socket.settimeout(_START_PATIENCE)
        self._job = self._job_socket.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID)
        self._job_info = _info(self._job)
        self._message()
        # The standard output and error of this process, as a child of it would inherit them.
        socket.send_fds(self._job_socket, [b"\0"], [1, 2])
        self._coalition = _coalition(self._job)
        if self._coalition is None or self._coalition == _coalition(os.getpid()):
            raise runbudget.Unchecked(
                f"the run's job, process {self._job}, has no resource coalition of its own"
            )
        self._before = _usage(self._coalition)
        if self._before is None:
            raise runbudget.Unchecked(f"the usage of the run's coalition {self._coalition} cannot be read")
        if not self._before[_CPU_INSTRUCTIONS]:
            raise runbudget.Unchecked(
                "this Mac counts no instructions for its processes, as in a virtual machine without the "
                "processor's counters"
            )
        registration = {
            "coalition": self._coalition,
            "job": self._job,
            "label": self._label,
            "before": self._before,
        }
        for directory in self._outer:
            _check_outer(directory)
            path = directory / "coalitions" / f"{self._coalition}.json"
            write_json(path, registration)
            self._registered.append(path)
        self._act()
        try:
            # A killed supervisor could leave the command's environment on disk.
            self._job_socket.sendall(json.dumps(self._spec).encode() + b"\n")
        except TimeoutError as error:
            raise runbudget.Unchecked(
                f"could not send the command to launchd job {self._job} within {_START_PATIENCE:g} s"
            ) from error
        self._went = True
        self._job_socket.settimeout(None)

    def wait(self, timeout):
        """Wait up to `timeout` seconds for the job to connect or report the command's exit. On connection,
        tell it to start the command. Return True only after it reports an exit."""
        if self._job is None:
            if select.select([self._listener], [], [], timeout)[0]:
                self._go()
            elif time.monotonic() > self._start_by:
                raise runbudget.Unchecked(f"the launchd job did not connect within {_START_PATIENCE:g} s")
        elif not self._answered and select.select([self._job_socket], [], [], timeout)[0]:
            self._answer()
        return self._answered

    def instructions(self):
        """The instructions the run has retired so far."""
        return self._count()[0]

    def final(self):
        """The instructions the run retired, read once its processes had exited."""
        return self._final

    def running(self):
        jobs = self._jobs()
        return [
            Process(pid, info.parent, _cpu(pid), _command(pid, info))
            for pid, info in self._members()
            if pid not in jobs
        ]

    def kill(self):
        """Stop the run, save the final count and return CPU seconds. Leave this job for close() and
        record its coalition's usage for each enclosing run."""
        if not self._went:
            return 0.0
        self._kill()
        self._final, cpu = self._count()
        after = _usage(self._coalition)
        for path in self._registered:
            write_json(path, {**read_json(path), "after": after})
        return cpu

    def close(self):
        """Keep the socket open until the job exits so it knows we are handling cleanup."""
        connected = self._job_info is not None
        try:
            try:
                labels = self._labels()
                if not connected:
                    # Removing the socket first could make a job still starting try to remove itself too.
                    self._unload(labels)
            finally:
                shutil.rmtree(self._directory)
            if connected:
                # A suspended job cannot handle launchd's SIGTERM until it resumes.
                _signal(self._job, self._job_info, signal.SIGCONT)
                self._unload(labels)
                self._await_exit()
        finally:
            for connection in (self._job_socket, self._listener):
                if connection is not None:
                    connection.close()

    def _labels(self):
        """The launchd jobs this run has to remove."""
        labels = [self._label] if self._loaded else []
        if not self._outer:
            # The jobs of runs below whose supervisors were killed are left for the outermost to remove.
            labels += [registration["label"] for registration in self._below()]
        return labels

    def _unload(self, labels):
        failures = []
        for label in labels:
            unloaded = _launchctl("bootout", f"{self._domain}/{label}")
            # 3, ESRCH: launchd has removed the job already.
            if unloaded.returncode not in (0, 3):
                failures.append(f"{label} (exit {unloaded.returncode}): {unloaded.stderr.strip()}")
        if failures:
            raise RuntimeError(f"launchctl bootout failed: {'; '.join(failures)}")

    def _answer(self):
        """Take the job's word on how the command ended: its exit code, or the error that kept it from starting."""
        ended = self._message()
        self._answered = True
        if "error" in ended:
            number, reason, path = ended["error"]
            raise OSError(number, reason, path)
        self._ended = ended["code"]

    def _message(self):
        """The job's next line, as JSON."""
        line = b""
        while not line.endswith(b"\n"):
            try:
                chunk = self._job_socket.recv(4096)
            except TimeoutError as error:
                raise runbudget.Unchecked(
                    f"the run's job, process {self._job}, did not answer in {_START_PATIENCE:g} s"
                ) from error
            if not chunk:
                self._answered = True
                raise runbudget.Unchecked(
                    f"the run's job, process {self._job}, went away while the run was on"
                )
            line += chunk
        return json.loads(line)

    def _hear(self):
        """Collect the exit code during shutdown. A disconnect or startup error leaves it unknown."""
        if self._answered or not select.select([self._job_socket], [], [], 0)[0]:
            return
        word = self._job_socket.makefile("rb").readline()
        self._answered = True
        self._ended = json.loads(word).get("code") if word else None

    def _await_exit(self):
        deadline = time.monotonic() + _EXIT_PATIENCE
        while started(self._job) == self._job_info.start:
            if time.monotonic() > deadline:
                raise RuntimeError(f"job {self._job} still running {_EXIT_PATIENCE:g} s after removal")
            time.sleep(_EXIT_STEP)

    def _registrations(self):
        """The paths of the registrations of the coalitions of the runs held below this one."""
        directory = self._directory / "coalitions"
        return [directory / name for name in sorted(os.listdir(directory)) if name.endswith(".json")]

    def _below(self):
        """The registrations of the coalitions of the runs held below this one."""
        return [read_json(path) for path in self._registrations()]

    def _jobs(self):
        """Job PIDs for this run and all nested runs."""
        return {self._job, *(registration["job"] for registration in self._below())}

    def _count(self):
        """The instructions retired so far, as a Count, and the CPU seconds used, over this run's coalition
        and those of the runs below it."""
        if self._coalition is None:
            return Count(0, "the run never started"), 0.0
        parts = [_used(self._coalition, self._before, _usage(self._coalition))]
        parts += [self._used_below(path) for path in self._registrations()]
        instructions, ticks, problems = zip(*parts)
        return Count(sum(instructions), "; ".join(filter(None, problems)) or None), sum(ticks) * _TICK

    def _used_below(self, path):
        """What the run below that `path` registers used, as _used() gives it."""
        # A run that holds hundreds of others would otherwise read all their files again at every look.
        if path in self._finished:
            return self._finished[path]
        registration = read_json(path)
        after = registration.get("after")
        now = after or _usage(registration["coalition"])
        if now is None:
            # The run below may have handed on its last reading and removed its coalition meanwhile.
            now = after = read_json(path).get("after")
        used = _used(registration["coalition"], registration["before"], now)
        if after:
            self._finished[path] = used
        return used

    def _members(self):
        """Live (pid, _Info) pairs in the run's coalitions, oldest first. If a child exits first, its parent
        may start cleanup just before SIGTERM interrupts it."""
        coalitions = {self._coalition, *(registration["coalition"] for registration in self._below())}
        members = []
        for pid in _all_pids():
            if pid in (0, os.getpid()) or _coalition(pid) not in coalitions:
                continue
            info = _info(pid)
            if info is not None:
                members.append((pid, info))
        return sorted(members, key=lambda member: member[1].start)

    def _kill(self):
        """Send SIGTERM to non-job processes, then SIGKILL after GRACE seconds. Until this job replies it
        might still start the command. Wait for nested jobs to exit. If permission to send SIGKILL is denied
        for every remaining non-job process, ask the nested jobs to stop and raise Unchecked."""
        term_until = time.monotonic() + runbudget.GRACE
        sent = set()
        empty = stuck = False
        while True:
            self._hear()
            members = [(pid, info) for pid, info in self._members() if pid != self._job or not self._answered]
            if not members:
                # Recheck: a parent can fork and exit during the scan, hiding both processes.
                if empty:
                    return
                empty = True
                continue
            empty = False
            now = time.monotonic()
            if now > term_until + _SIGKILL_PATIENCE:
                raise RuntimeError(
                    f"{len(members)} processes still running {_SIGKILL_PATIENCE:g} s after the SIGKILL deadline: "
                    + ", ".join(f"{pid} {info.name.decode(errors='replace')}" for pid, info in members)
                )
            numbers = (signal.SIGTERM, signal.SIGCONT) if now < term_until else (signal.SIGKILL,)
            # A nested run may register its job while we list the members.
            jobs = self._jobs()
            alive = [(pid, info) for pid, info in members if pid not in jobs]
            for pid, info in members:
                if pid in jobs:
                    # A suspended job cannot react to command exit or supervisor disconnect.
                    _signal(pid, info, signal.SIGCONT)
            refused = []
            for pid, info in alive:
                for number in numbers:
                    if (pid, info.start, number) in sent:
                        continue
                    if not _signal(pid, info, number):
                        # A process may drop privileges, letting us signal it on the next pass.
                        refused.append((pid, info))
                        break
                    sent.add((pid, info.start, number))
            # A single scan may miss a child we can still kill.
            if now >= term_until and refused and refused == alive:
                if stuck:
                    below = [(pid, info) for pid, info in members if pid in jobs and pid != self._job]
                    if not below:
                        raise left_running((pid, info.name) for pid, info in refused)
                    # A job waits for its command even if we cannot stop it. After SIGKILL it could not clean up.
                    for pid, info in below:
                        _signal(pid, info, signal.SIGTERM)
                stuck = True
            else:
                stuck = False
            time.sleep(_KILL_STEP)


def _check_outer(directory):
    """Check that we can stat the outer run's coalitions directory and that its owner matches our UID."""
    try:
        owner = (directory / "coalitions").stat().st_uid
    except OSError as error:
        raise runbudget.Unchecked(f"cannot check the outer run at {directory}: {error}") from error
    if owner != os.getuid():
        raise runbudget.Unchecked(
            f"nested runs on macOS must use the same user: outer run at {directory} has UID {owner}, "
            f"inner run has UID {os.getuid()}"
        )


def _launchctl(*arguments):
    # launchctl inherits the mask so a terminal hangup or an outer supervisor's SIGTERM cannot interrupt it.
    unblocked = signal.pthread_sigmask(signal.SIG_BLOCK, runbudget._stops_and_ctrl_c())
    try:
        return subprocess.run(["launchctl", *arguments], capture_output=True, text=True)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, unblocked)


def _used(coalition, before, now):
    """The instructions and the ticks of CPU time `coalition` used between the readings `before` and `now`, None when
    it went unread, and why they fall short of its work, if they do."""
    what = f"coalition {coalition} of its run or one below"
    if now is None:
        return 0, 0, f"{what} went unread"
    retired = now[_CPU_INSTRUCTIONS] - before[_CPU_INSTRUCTIONS]
    problem = None if retired > 0 else f"{what} counted {retired} instructions"
    return max(retired, 0), max(now[_CPU_TIME] - before[_CPU_TIME], 0), problem


def _gone(what):
    """None, when the call `what` failed because its process or coalition is gone; OSError otherwise."""
    number = ctypes.get_errno()
    if number != errno.ESRCH:
        raise OSError(number, f"{what}: {os.strerror(number)}")
    return None


def _all_pids():
    """Every pid on the machine, from a list known to be whole."""
    room = _libc.proc_listallpids(None, 0)
    while True:
        if room < 0:
            number = ctypes.get_errno()
            raise OSError(number, f"proc_listallpids: {os.strerror(number)}")
        pids = (ctypes.c_int * (room + 64))()
        count = _libc.proc_listallpids(pids, ctypes.sizeof(pids))
        # A list that fills the room may have been cut short.
        if 0 <= count < len(pids):
            return pids[:count]
        room = count if count < 0 else 2 * len(pids)


def _coalition(pid):
    """The resource coalition of `pid`, or None once it is gone."""
    ids = (ctypes.c_uint64 * 5)()
    if _libc.proc_pidinfo(pid, _PROC_PIDCOALITIONINFO, ctypes.c_uint64(0), ids, ctypes.sizeof(ids)) > 0:
        return ids[0]
    return _gone(f"proc_pidinfo({pid}, PROC_PIDCOALITIONINFO)")


def _usage(coalition):
    """The resource usage of `coalition`, or None once it is gone."""
    fields = (ctypes.c_uint64 * _USAGE_FIELDS)()
    if _libc.coalition_info_resource_usage(
        ctypes.c_uint64(coalition), fields, ctypes.c_size_t(ctypes.sizeof(fields))
    ):
        return _gone(f"coalition_info_resource_usage({coalition})")
    return list(fields)


def _info(pid):
    """Return _Info for a live process, None for a zombie or a missing PID."""
    name = (ctypes.c_int * 4)(*_KERN_PROC_PID, pid)
    found = ctypes.create_string_buffer(_KINFO_PROC.size)
    size = ctypes.c_size_t(_KINFO_PROC.size)
    if _libc.sysctl(name, len(name), found, ctypes.byref(size), None, ctypes.c_size_t(0)):
        number = ctypes.get_errno()
        raise OSError(number, f"sysctl(kern.proc.pid.{pid}): {os.strerror(number)}")
    # For a missing pid, sysctl returns zero bytes rather than ESRCH.
    if not size.value:
        return None
    if size.value != _KINFO_PROC.size:
        raise runbudget.Unchecked(
            f"cannot identify processes safely: macOS returned {size.value} bytes for kinfo_proc, "
            f"expected {_KINFO_PROC.size}"
        )
    seconds, microseconds, status, command, parent = _KINFO_PROC.unpack(found)
    if status == _SZOMB:
        return None
    return _Info(seconds * 1_000_000 + microseconds, parent, command.partition(b"\0")[0])


def _cpu(pid):
    """CPU time in seconds, 0 if the process is gone or None if access is denied."""
    usage = _RusageInfo()
    if _libc.proc_pid_rusage(pid, 0, ctypes.byref(usage)):
        if ctypes.get_errno() == errno.EPERM:
            return None
        return _gone(f"proc_pid_rusage({pid})") or 0.0
    return (usage.ri_user_time + usage.ri_system_time) * _TICK


def _command(pid, info):
    path = ctypes.create_string_buffer(4096)
    if _libc.proc_pidpath(pid, path, ctypes.sizeof(path)) > 0:
        return path.value.decode(errors="replace")
    return f"[{info.name.decode(errors='replace')}]"


def _signal(pid, info, number):
    """Check the start time before signalling `pid`. Return False if permission was denied, True if the signal
    was sent or the process is gone."""
    now = _info(pid)
    if now is None or now.start != info.start:
        return True
    if _libc.kill(pid, number):
        if ctypes.get_errno() == errno.EPERM:
            return False
        _gone(f"kill({pid}, {number})")
    return True
