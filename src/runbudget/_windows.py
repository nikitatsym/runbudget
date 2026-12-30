"""A run's processes on native Windows, and the instructions they retire.

Windows lets no process read the processor's instruction counter without administrator rights, so a helper,
installed once by an administrator, reads it for one account's runs from a kernel event trace (see _helper). The
supervisor creates the command suspended, in a process group of its own and inside a job object that kills
whatever is left when it closes, has the helper find it, and only then lets it run.
"""

import ctypes
import errno
import os
import struct
import subprocess
import sysconfig
import time
import winreg
from ctypes import wintypes as wt

import runbudget
from runbudget import _pipe
from runbudget import _win32 as w
from runbudget._common import Count, Process, log

_KILL_STEP = 0.02
_TERMINATE_PATIENCE = 10.0
_LISTED = 4096
_MACHINES = {w.IMAGE_FILE_MACHINE_ARM64: "arm64", w.IMAGE_FILE_MACHINE_AMD64: "x86_64"}
_PYTHONS = {"win-arm64": "arm64", "win-amd64": "x86_64", "win32": "x86"}
_PROCESSOR = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
# The extensions a command's name may leave out, where the command's environment has no PATHEXT.
_PATHEXT = ".COM;.EXE;.BAT;.CMD"
_BATCH = (".bat", ".cmd")


def emulated_on():
    """The machine's architecture when this Python runs as another one under emulation, or None."""
    process, native = wt.USHORT(), wt.USHORT()
    w.check(
        w.IsWow64Process2(w.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)),
        "IsWow64Process2",
    )
    machine = _MACHINES.get(native.value)
    return machine if machine and _PYTHONS.get(sysconfig.get_platform()) != machine else None


def started(pid):
    """When the process `pid` was created, which tells it from a later process with its pid; None when it does
    not run."""
    handle = w.OpenProcess(w.PROCESS_QUERY_LIMITED_INFORMATION | w.SYNCHRONIZE, False, pid)
    if not handle:
        if ctypes.get_last_error() == w.ERROR_INVALID_PARAMETER:
            return None
        raise w.error(f"OpenProcess({pid})")
    try:
        if w.WaitForSingleObject(handle, 0) != w.WAIT_TIMEOUT:
            return None
        times = [ctypes.c_uint64() for _ in range(4)]
        w.check(w.GetProcessTimes(handle, *map(ctypes.byref, times)), f"GetProcessTimes({pid})")
        return times[0].value
    finally:
        w.CloseHandle(handle)


class Tree:
    """The processes of one run: a job object, and the root and its descendants as the helper's trace sees
    them."""

    def __init__(self):
        self._helper = None
        self._job = None
        self._process = None
        self._thread = None
        self._root = None
        self._resumed = False
        self.returncode = None

    def start(self, command, cwd, env, act):
        """Start `command`, unless `act`, called just before, raises."""
        kinds = _core_kinds()
        if len(kinds) > 1 and _vendor() == "GenuineIntel":
            raise runbudget.Unchecked(
                f"this Intel processor has cores of {len(kinds)} kinds, and runbudget does not hold runs on such a "
                "processor yet"
            )
        self._helper = _pipe.Connection()
        self._helper.ask(_pipe.OPEN)
        self._job = w.check(w.CreateJobObjectW(None, None), "CreateJobObjectW")
        limits = w.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limits.BasicLimitInformation.LimitFlags = w.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        w.check(
            w.SetInformationJobObject(
                self._job, w.JobObjectExtendedLimitInformation, ctypes.byref(limits), ctypes.sizeof(limits)
            ),
            "SetInformationJobObject",
        )
        info = _create_suspended(command, cwd, env, self._job)
        self._process, self._thread, self._root = info.hProcess, info.hThread, info.dwProcessId
        self._helper.ask(_pipe.REGISTER, self._root)
        act()
        if w.ResumeThread(self._thread) == 0xFFFFFFFF:
            raise w.error("ResumeThread")
        self._resumed = True

    def wait(self, timeout):
        """Whether the command exits within `timeout` seconds."""
        waited = w.WaitForSingleObject(self._process, int(timeout * 1000))
        if waited == w.WAIT_FAILED:
            raise w.error("WaitForSingleObject")
        return waited == w.WAIT_OBJECT_0

    def instructions(self):
        """The instructions the run has retired so far."""
        value, _, bits, failures = self._helper.ask(_pipe.POLL)
        return Count(value, _pipe.problems(bits, failures), not bits & _pipe.NOT_A_FLOOR)

    def final(self):
        """The instructions the run retired, once the trace has caught up with the moment its last process
        exited."""
        value, processes, bits, failures = self._helper.ask(_pipe.END, w.qpc())
        problems = [_pipe.problems(bits, failures)] if bits else []
        started = self._accounting().TotalProcesses
        if processes != started:
            problems.append(f"the trace saw {processes} of its processes start, its job {started}")
        if not value:
            problems.append("the trace counted no instructions")
        floor = not bits & _pipe.NOT_A_FLOOR and processes == started
        return Count(value, "; ".join(problems) or None, floor)

    def cpu(self):
        """The CPU seconds the run has used so far."""
        accounting = self._accounting()
        return (accounting.TotalUserTime + accounting.TotalKernelTime) / 1e7

    def running(self):
        pids = self._pids()
        return [
            Process(pid, parent, _process_cpu(pid), name)
            for pid, (parent, name) in _processes().items()
            if pid in pids
        ]

    def _pids(self):
        """The pids of the job's processes that run."""
        listed = (ctypes.c_size_t * (2 + _LISTED))()
        w.check(
            w.QueryInformationJobObject(
                self._job, w.JobObjectBasicProcessIdList, listed, ctypes.sizeof(listed), None
            ),
            "QueryInformationJobObject(JobObjectBasicProcessIdList)",
        )
        # NumberOfAssignedProcesses and NumberOfProcessIdsInList share the first word.
        return set(listed[1 : 1 + (listed[0] >> 32)])

    def kill(self):
        """Kill every process of the run, CTRL_BREAK first and the job's termination GRACE seconds later,
        wait until none is left and return the CPU seconds the run used."""
        if self._job is None:
            return 0.0
        graceless = None
        if self._resumed and self._accounting().ActiveProcesses:
            # The root leads its process group, so the break reaches the group alone, even once the root has
            # exited: the handle held keeps its pid.
            if w.GenerateConsoleCtrlEvent(w.CTRL_BREAK_EVENT, self._root):
                deadline = time.monotonic() + runbudget.GRACE
                while self._accounting().ActiveProcesses and time.monotonic() < deadline:
                    time.sleep(_KILL_STEP)
            else:
                graceless = w.error("GenerateConsoleCtrlEvent")
        if self._accounting().ActiveProcesses:
            w.check(w.TerminateJobObject(self._job, 1), "TerminateJobObject")
        deadline = time.monotonic() + _TERMINATE_PATIENCE
        while self._accounting().ActiveProcesses:
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"the run's processes outlived the termination of its job by {_TERMINATE_PATIENCE:g} s"
                )
            time.sleep(_KILL_STEP)
        if graceless:
            # Only now: whoever reads standard error may keep a report waiting.
            log("WARN", f"{graceless}, so the run was terminated without its grace")
        if self._process:
            code = wt.DWORD()
            w.check(w.GetExitCodeProcess(self._process, ctypes.byref(code)), "GetExitCodeProcess")
            self.returncode = code.value
        return self.cpu()

    def close(self):
        for handle in (self._thread, self._process, self._job):
            if handle:
                w.CloseHandle(handle)
        if self._helper is not None:
            self._helper.close()

    def _accounting(self):
        accounting = w.JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        w.check(
            w.QueryInformationJobObject(
                self._job,
                w.JobObjectBasicAccountingInformation,
                ctypes.byref(accounting),
                ctypes.sizeof(accounting),
                None,
            ),
            "QueryInformationJobObject(JobObjectBasicAccountingInformation)",
        )
        return accounting


def _core_kinds():
    """The efficiency classes of the processor's cores: more than one where its cores come in kinds."""
    size = wt.ULONG()
    if not w.GetSystemCpuSetInformation(None, 0, ctypes.byref(size), None, 0):
        if ctypes.get_last_error() != w.ERROR_INSUFFICIENT_BUFFER:
            raise w.error("GetSystemCpuSetInformation")
    buffer = ctypes.create_string_buffer(size.value)
    w.check(
        w.GetSystemCpuSetInformation(buffer, size, ctypes.byref(size), None, 0), "GetSystemCpuSetInformation"
    )
    kinds, offset = set(), 0
    # SYSTEM_CPU_SET_INFORMATION: its size and type, then for a CPU set its efficiency class at byte 18.
    while offset < size.value:
        entry, kind = struct.unpack_from("<II", buffer, offset)
        if kind == w.CPU_SET_INFORMATION:
            kinds.add(buffer.raw[offset + 18])
        offset += entry
    return kinds


def _vendor():
    """The processor's vendor, such as "GenuineIntel" or "AuthenticAMD"."""
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _PROCESSOR) as key:
        return winreg.QueryValueEx(key, "VendorIdentifier")[0]


def _program(command, cwd, env):
    """The file `command` names, found as on the other systems: a name alone in the PATH of `env`, a relative path
    from `cwd`, either without its extension if the PATHEXT of `env` has it; in one directory a file of exactly the
    name given comes first, if that has an extension. OSError when what is found is a batch file.
    Windows itself would look first beside the program of this process, which in a virtual environment is the
    Python the environment was made from, and would start a relative path from this process's directory."""
    variables = {name.upper(): value for name, value in env.items()}
    extensions = [
        extension for extension in (variables.get("PATHEXT") or _PATHEXT).split(os.pathsep) if extension
    ]
    names = [command + extension for extension in extensions]
    by_path = os.path.dirname(command)
    if os.path.splitext(command)[1]:
        names.insert(0, command)
    elif by_path:
        # Last: beside npm.cmd lies npm, a shell script Windows cannot start.
        names.append(command)
    directories = [""] if by_path else filter(None, variables.get("PATH", "").split(os.pathsep))
    for directory in directories:
        for name in names:
            # abspath() drops the dots and spaces at a name's end, as Windows does when it opens the file.
            path = os.path.abspath(os.path.join(cwd or "", directory, name))
            if not os.path.isfile(path):
                continue
            if path.lower().endswith(_BATCH):
                raise OSError(
                    errno.ENOEXEC,
                    f"it is a batch file, {path}, which Windows runs through cmd, and cmd reads the arguments by "
                    "rules of its own: %NAME% becomes a variable's value, & starts another command. To run it that "
                    "way, put `cmd /c` in front of the same command",
                    command,
                )
            return path
    raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), command)


def _create_suspended(command, cwd, env, job):
    """Create `command` suspended, inside the job object `job` from the start, in a process group of its own, with
    the null device as its standard input and this process's standard output and error, which alone it
    inherits."""
    null = w.SECURITY_ATTRIBUTES(ctypes.sizeof(w.SECURITY_ATTRIBUTES), None, True)
    stdin = w.check(
        w.CreateFileW(
            "NUL", w.GENERIC_READ | w.GENERIC_WRITE, 3, ctypes.byref(null), w.OPEN_EXISTING, 0, None
        ),
        "CreateFileW(NUL)",
    )
    handles = [stdin]
    try:
        for which in (w.STD_OUTPUT_HANDLE, w.STD_ERROR_HANDLE):
            own = w.GetStdHandle(which)
            if own in (None, 0, w.INVALID_HANDLE):
                handles.append(stdin)
                continue
            copy = wt.HANDLE()
            w.check(
                w.DuplicateHandle(
                    w.GetCurrentProcess(),
                    own,
                    w.GetCurrentProcess(),
                    ctypes.byref(copy),
                    0,
                    True,
                    w.DUPLICATE_SAME_ACCESS,
                ),
                "DuplicateHandle",
            )
            handles.append(copy.value)
        inherited = sorted(set(handles))
        listed = (wt.HANDLE * len(inherited))(*inherited)
        jobs = (wt.HANDLE * 1)(job)
        size = ctypes.c_size_t()
        w.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
        attributes = ctypes.create_string_buffer(size.value)
        w.check(
            w.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)),
            "InitializeProcThreadAttributeList",
        )
        try:
            for attribute, value in (
                (w.PROC_THREAD_ATTRIBUTE_HANDLE_LIST, listed),
                (w.PROC_THREAD_ATTRIBUTE_JOB_LIST, jobs),
            ):
                w.check(
                    w.UpdateProcThreadAttribute(
                        attributes, 0, attribute, value, ctypes.sizeof(value), None, None
                    ),
                    "UpdateProcThreadAttribute",
                )
            startup = w.STARTUPINFOEXW()
            startup.StartupInfo.cb = ctypes.sizeof(startup)
            startup.StartupInfo.dwFlags = w.STARTF_USESTDHANDLES
            startup.StartupInfo.hStdInput, startup.StartupInfo.hStdOutput, startup.StartupInfo.hStdError = (
                handles
            )
            startup.lpAttributeList = ctypes.addressof(attributes)
            block = "".join(
                f"{name}={value}\0" for name, value in sorted(env.items(), key=lambda item: item[0].upper())
            )
            name = str(command[0])
            program = _program(name, cwd, env)
            line = subprocess.list2cmdline([str(part) for part in command])
            info = w.PROCESS_INFORMATION()
            created = w.CreateProcessW(
                program,
                ctypes.create_unicode_buffer(line),
                None,
                None,
                True,
                w.CREATE_SUSPENDED
                | w.CREATE_NEW_PROCESS_GROUP
                | w.CREATE_UNICODE_ENVIRONMENT
                | w.EXTENDED_STARTUPINFO_PRESENT,
                ctypes.create_unicode_buffer(block + "\0"),
                None if cwd is None else str(cwd),
                ctypes.byref(startup),
                ctypes.byref(info),
            )
            if not created:
                number = ctypes.get_last_error()
                raise OSError(None, ctypes.FormatError(number).strip(), name, number)
            return info
        finally:
            w.DeleteProcThreadAttributeList(attributes)
    finally:
        for handle in set(handles):
            w.CloseHandle(handle)


def _processes():
    """{pid: (parent pid, executable name)} of every process on the machine."""
    snapshot = w.CreateToolhelp32Snapshot(w.TH32CS_SNAPPROCESS, 0)
    if snapshot == w.INVALID_HANDLE:
        raise w.error("CreateToolhelp32Snapshot")
    try:
        entry = w.PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        found = {}
        more = w.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            found[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            more = w.Process32NextW(snapshot, ctypes.byref(entry))
        return found
    finally:
        w.CloseHandle(snapshot)


def _process_cpu(pid):
    """The CPU seconds the process `pid` has used, or 0 once it is gone."""
    handle = w.OpenProcess(w.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return 0.0
    try:
        times = [ctypes.c_uint64() for _ in range(4)]
        w.GetProcessTimes(handle, *map(ctypes.byref, times))
        return (times[2].value + times[3].value) / 1e7
    finally:
        w.CloseHandle(handle)
