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
import json
import os
import plistlib
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import runbudget
from runbudget._common import Count, Process, read_json, write_json

_libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
_PROC_PIDTBSDINFO = 3
_PROC_PIDCOALITIONINFO = 20
_ESRCH = 3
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


class _BsdInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("ids", ctypes.c_uint32 * 6),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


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
    return None if info is None else info.pbi_start_tvsec * 1_000_000 + info.pbi_start_tvusec


class Tree:
    """The processes of one run: a launchd job and everything in its resource coalition, with the coalitions
    of the runs held below it."""

    def __init__(self):
        self._outer = [Path(path) for path in os.environ.get(_OUTER, "").split(os.pathsep) if path]
        self._directory = Path(tempfile.mkdtemp(prefix="runbudget-"))
        (self._directory / "coalitions").mkdir()
        self._label = f"runbudget.{os.getpid()}.{time.monotonic_ns()}"
        self._domain = f"user/{os.getuid()}"
        self._loaded = False
        self._listener = None
        self._job_socket = None
        self._job = None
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

    def start(self, command, cwd, env):
        outer = [*map(str, self._outer), str(self._directory)]
        spec = {
            "command": [os.fspath(part) for part in command],
            # The job runs in launchd's working directory, not this process's.
            "cwd": os.path.abspath(cwd or os.getcwd()),
            "env": {**env, _OUTER: os.pathsep.join(outer)},
            "outer": outer,
        }
        (self._directory / "spec.json").write_text(json.dumps(spec))
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(str(self._directory / "socket"))
        self._listener.listen(1)
        self._listener.settimeout(_START_PATIENCE)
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
                        self._label,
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
        loaded = subprocess.run(
            ["launchctl", "bootstrap", self._domain, str(plist)], capture_output=True, text=True
        )
        if loaded.returncode:
            raise runbudget.Unchecked(
                f"launchctl bootstrap {self._domain} failed with {loaded.returncode}, so the run gets no coalition "
                f"to be counted in: {loaded.stderr.strip()}"
            )
        self._loaded = True
        try:
            self._job_socket, _ = self._listener.accept()
        except TimeoutError as error:
            raise runbudget.Unchecked(
                f"launchd did not start the run's job in {_START_PATIENCE:g} s"
            ) from error
        self._job_socket.settimeout(_START_PATIENCE)
        self._job = self._job_socket.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID)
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
            if not directory.is_dir():
                raise runbudget.Unchecked(
                    f"the supervisor of the run above this one, at {directory}, is gone"
                )
            path = directory / "coalitions" / f"{self._coalition}.json"
            write_json(path, registration)
            self._registered.append(path)
        self._job_socket.sendall(b"go\n")
        self._went = True
        self._job_socket.settimeout(None)

    def wait(self, timeout):
        """Whether the command exits within `timeout` seconds."""
        if not self._answered and select.select([self._job_socket], [], [], timeout)[0]:
            self._answer()
        return self._answered

    def instructions(self):
        """The instructions the run has retired so far."""
        return self._count()[0]

    def final(self):
        """The instructions the run retired, read once its processes had exited."""
        return self._final

    def running(self):
        jobs = {self._job, *(below["job"] for below in self._below())}
        return [
            Process(pid, info.pbi_ppid, _cpu(pid), _command(pid, info))
            for pid, info in self._members()
            if pid not in jobs
        ]

    def kill(self):
        """Kill every process of the run but the jobs, which exit once their commands have, read the run's
        count a last time, after the jobs, and hand it to the runs above; return the CPU seconds it used. A job
        that has not started its command is told to stop instead."""
        if self._job is None:
            return 0.0
        if not self._went:
            if not self._answered and started(self._job) is not None:
                self._job_socket.sendall(b"stop\n")
            self._await_exit({self._job})
            return 0.0
        self._kill(spared={self._job, *(registration["job"] for registration in self._below())})
        if not self._answered:
            # The command is gone, so the job says how it ended.
            self._job_socket.settimeout(_START_PATIENCE)
            self._answer()
        self._await_exit({self._job, *(registration["job"] for registration in self._below())})
        self._final, cpu = self._count()
        after = _usage(self._coalition)
        for path in self._registered:
            write_json(path, {**read_json(path), "after": after})
        return cpu

    def close(self):
        if self._job_socket is not None:
            self._job_socket.close()
        if self._listener is not None:
            self._listener.close()
        labels = [self._label] if self._loaded else []
        if not self._outer:
            # The jobs of runs below whose supervisors were killed are left for the outermost to remove.
            labels += [registration["label"] for registration in self._below()]
        for label in labels:
            unloaded = subprocess.run(
                ["launchctl", "bootout", f"{self._domain}/{label}"], capture_output=True, text=True
            )
            # 3, ESRCH: launchd has removed the job already.
            if unloaded.returncode not in (0, 3):
                raise RuntimeError(
                    f"launchctl bootout {label} failed with {unloaded.returncode}: {unloaded.stderr.strip()}"
                )
        shutil.rmtree(self._directory)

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

    def _await_exit(self, jobs):
        deadline = time.monotonic() + _EXIT_PATIENCE
        while any(started(job) is not None for job in jobs):
            if time.monotonic() > deadline:
                raise RuntimeError(f"the jobs of the run outlived their commands by {_EXIT_PATIENCE:g} s")
            time.sleep(_KILL_STEP)

    def _registrations(self):
        """The paths of the registrations of the coalitions of the runs held below this one."""
        directory = self._directory / "coalitions"
        return [directory / name for name in sorted(os.listdir(directory)) if name.endswith(".json")]

    def _below(self):
        """The registrations of the coalitions of the runs held below this one."""
        return [read_json(path) for path in self._registrations()]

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
        """(pid, BSD info) of every live process in the run's coalitions."""
        coalitions = {self._coalition, *(registration["coalition"] for registration in self._below())}
        members = []
        for pid in _all_pids():
            if pid in (0, os.getpid()) or _coalition(pid) not in coalitions:
                continue
            info = _info(pid)
            if info is not None:
                members.append((pid, info))
        return members

    def _kill(self, spared):
        """SIGTERM every process of the run but `spared`, and SIGKILL those left GRACE seconds later, until
        none is left."""
        term_until = time.monotonic() + runbudget.GRACE
        sent = set()
        while True:
            members = [(pid, info) for pid, info in self._members() if pid not in spared]
            if not members:
                return
            now = time.monotonic()
            if now > term_until + _SIGKILL_PATIENCE:
                raise RuntimeError(
                    f"{len(members)} processes outlived SIGKILL by {_SIGKILL_PATIENCE:g} s: "
                    + ", ".join(f"{pid} {info.pbi_comm.decode(errors='replace')}" for pid, info in members)
                )
            numbers = (signal.SIGTERM, signal.SIGCONT) if now < term_until else (signal.SIGKILL,)
            for pid, info in members:
                if (pid, info.pbi_start_tvsec, info.pbi_start_tvusec, numbers[0]) not in sent:
                    sent.add((pid, info.pbi_start_tvsec, info.pbi_start_tvusec, numbers[0]))
                    _signal(pid, info, numbers)
            time.sleep(_KILL_STEP)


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
    if number != _ESRCH:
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
    """The BSD info of the process `pid`, or None once it is gone or a zombie."""
    info = _BsdInfo()
    if (
        _libc.proc_pidinfo(
            pid, _PROC_PIDTBSDINFO, ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info)
        )
        > 0
    ):
        return info
    return _gone(f"proc_pidinfo({pid}, PROC_PIDTBSDINFO)")


def _cpu(pid):
    """The CPU seconds the process `pid` has used, or 0 once it is gone."""
    usage = _RusageInfo()
    if _libc.proc_pid_rusage(pid, 0, ctypes.byref(usage)):
        return _gone(f"proc_pid_rusage({pid})") or 0.0
    return (usage.ri_user_time + usage.ri_system_time) * _TICK


def _command(pid, info):
    path = ctypes.create_string_buffer(4096)
    if _libc.proc_pidpath(pid, path, ctypes.sizeof(path)) > 0:
        return path.value.decode(errors="replace")
    return f"[{info.pbi_comm.decode(errors='replace')}]"


def _signal(pid, info, numbers):
    """Send `numbers` to `pid` while it is still the process `info` describes."""
    now = _info(pid)
    if now is None or (now.pbi_start_tvsec, now.pbi_start_tvusec) != (
        info.pbi_start_tvsec,
        info.pbi_start_tvusec,
    ):
        return
    for number in numbers:
        if _libc.kill(pid, number):
            _gone(f"kill({pid}, {number})")
