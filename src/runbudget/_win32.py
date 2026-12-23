"""The Windows API runbudget calls through ctypes, for the client and the helper alike."""

import ctypes
from ctypes import wintypes as wt

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

INVALID_HANDLE = wt.HANDLE(-1).value
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x102
WAIT_FAILED = 0xFFFFFFFF
ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_PIPE_BUSY = 231
ERROR_PIPE_CONNECTED = 535
ERROR_MORE_DATA = 234
ERROR_WMI_INSTANCE_NOT_FOUND = 4201
SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
SECURITY_SQOS_PRESENT = 0x00100000
SECURITY_IDENTIFICATION = 0x00010000
SE_KERNEL_OBJECT = 6
SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION = 1
DACL_SECURITY_INFORMATION = 4
PIPE_ACCESS_DUPLEX = 3
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_MESSAGE = 4
PIPE_READMODE_MESSAGE = 2
PIPE_REJECT_REMOTE_CLIENTS = 8
PIPE_UNLIMITED_INSTANCES = 255
CREATE_SUSPENDED = 0x4
CREATE_NEW_PROCESS_GROUP = 0x200
CREATE_UNICODE_ENVIRONMENT = 0x400
EXTENDED_STARTUPINFO_PRESENT = 0x80000
STARTF_USESTDHANDLES = 0x100
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x20002
PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x2000D
DUPLICATE_SAME_ACCESS = 2
STD_OUTPUT_HANDLE = -11
STD_ERROR_HANDLE = -12
CTRL_BREAK_EVENT = 1
TH32CS_SNAPPROCESS = 2
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JobObjectBasicAccountingInformation = 1
JobObjectBasicProcessIdList = 3
JobObjectExtendedLimitInformation = 9
HIGH_PRIORITY_CLASS = 0x80
THREAD_PRIORITY_HIGHEST = 2
IMAGE_FILE_MACHINE_ARM64 = 0xAA64
IMAGE_FILE_MACHINE_AMD64 = 0x8664
ACCESS_ALLOWED_ACE_TYPE = 0
ACCESS_DENIED_ACE_TYPE = 1
INHERIT_ONLY_ACE = 0x08
ACL_SIZE_INFORMATION_CLASS = 2
CPU_SET_INFORMATION = 0

LPDWORD = ctypes.POINTER(wt.DWORD)
PHANDLE = ctypes.POINTER(wt.HANDLE)


def function(library, name, restype, *argtypes):
    call = getattr(library, name)
    call.restype, call.argtypes = restype, argtypes
    return call


def error(what):
    """OSError for the failed call `what`, from the thread's last error."""
    number = ctypes.get_last_error()
    return OSError(None, f"{what} failed: {ctypes.FormatError(number).strip()}", None, number)


def check(result, what):
    """`result` of the call `what`, which fails when it is false."""
    if not result:
        raise error(what)
    return result


class GUID(ctypes.Structure):
    _fields_ = [("bytes", ctypes.c_ubyte * 16)]


class WNODE_HEADER(ctypes.Structure):
    _fields_ = [
        ("BufferSize", ctypes.c_ulong),
        ("ProviderId", ctypes.c_ulong),
        ("HistoricalContext", ctypes.c_uint64),
        ("TimeStamp", ctypes.c_int64),
        ("Guid", GUID),
        ("ClientContext", ctypes.c_ulong),
        ("Flags", ctypes.c_ulong),
    ]


class EVENT_TRACE_PROPERTIES(ctypes.Structure):
    _fields_ = (
        [("Wnode", WNODE_HEADER)]
        + [
            (name, ctypes.c_ulong)
            for name in (
                "BufferSize",
                "MinimumBuffers",
                "MaximumBuffers",
                "MaximumFileSize",
                "LogFileMode",
                "FlushTimer",
                "EnableFlags",
                "AgeLimit",
                "NumberOfBuffers",
                "FreeBuffers",
                "EventsLost",
                "BuffersWritten",
                "LogBuffersLost",
                "RealTimeBuffersLost",
            )
        ]
        + [
            ("LoggerThreadId", wt.HANDLE),
            ("LogFileNameOffset", ctypes.c_ulong),
            ("LoggerNameOffset", ctypes.c_ulong),
        ]
    )


class TRACE_PROPERTIES(ctypes.Structure):
    """EVENT_TRACE_PROPERTIES with room for the session's name and log file after it."""

    _fields_ = [
        ("p", EVENT_TRACE_PROPERTIES),
        ("logger", ctypes.c_wchar * 1024),
        ("logfile", ctypes.c_wchar * 1024),
    ]

    def __init__(self):
        super().__init__()
        self.p.Wnode.BufferSize = ctypes.sizeof(self)
        self.p.Wnode.Flags = 0x20000  # WNODE_FLAG_TRACED_GUID
        self.p.LoggerNameOffset = TRACE_PROPERTIES.logger.offset
        self.p.LogFileNameOffset = TRACE_PROPERTIES.logfile.offset


class CLASSIC_EVENT_ID(ctypes.Structure):
    _fields_ = [("EventGuid", GUID), ("Type", ctypes.c_ubyte), ("Reserved", ctypes.c_ubyte * 7)]


EVENT_RECORD_CALLBACK = ctypes.WINFUNCTYPE(None, ctypes.c_void_p)


class EVENT_TRACE_LOGFILEW(ctypes.Structure):
    _fields_ = [
        ("LogFileName", wt.LPWSTR),
        ("LoggerName", wt.LPWSTR),
        ("CurrentTime", ctypes.c_int64),
        ("BuffersRead", ctypes.c_ulong),
        ("ProcessTraceMode", ctypes.c_ulong),
        ("CurrentEvent", ctypes.c_uint64 * 11),
        ("LogfileHeader", ctypes.c_uint64 * 35),
        ("BufferCallback", ctypes.c_void_p),
        ("BufferSize", ctypes.c_ulong),
        ("Filled", ctypes.c_ulong),
        ("EventsLost", ctypes.c_ulong),
        ("EventRecordCallback", EVENT_RECORD_CALLBACK),
        ("IsKernelTrace", ctypes.c_ulong),
        ("Context", ctypes.c_void_p),
    ]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = (
        [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR)]
        + [
            (name, wt.DWORD)
            for name in (
                "dwX",
                "dwY",
                "dwXSize",
                "dwYSize",
                "dwXCountChars",
                "dwYCountChars",
                "dwFillAttribute",
                "dwFlags",
            )
        ]
        + [
            ("wShowWindow", wt.WORD),
            ("cbReserved2", wt.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wt.HANDLE),
            ("hStdOutput", wt.HANDLE),
            ("hStdError", wt.HANDLE),
        ]
    )


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wt.HANDLE),
        ("hThread", wt.HANDLE),
        ("dwProcessId", wt.DWORD),
        ("dwThreadId", wt.DWORD),
    ]


class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", wt.DWORD),
        ("TotalProcesses", wt.DWORD),
        ("ActiveProcesses", wt.DWORD),
        ("TotalTerminatedProcesses", wt.DWORD),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class GROUP_AFFINITY(ctypes.Structure):
    _fields_ = [("Mask", ctypes.c_size_t), ("Group", wt.WORD), ("Reserved", wt.WORD * 3)]


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wt.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", wt.BOOL)]


class ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [("AceCount", wt.DWORD), ("AclBytesInUse", wt.DWORD), ("AclBytesFree", wt.DWORD)]


class ACE_HEADER(ctypes.Structure):
    _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", wt.WORD)]


class ACCESS_ALLOWED_ACE(ctypes.Structure):
    _fields_ = [("Header", ACE_HEADER), ("Mask", wt.DWORD), ("SidStart", wt.DWORD)]


CloseHandle = function(kernel32, "CloseHandle", wt.BOOL, wt.HANDLE)
GetCurrentProcess = function(kernel32, "GetCurrentProcess", wt.HANDLE)
GetCurrentThread = function(kernel32, "GetCurrentThread", wt.HANDLE)
OpenProcess = function(kernel32, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
WaitForSingleObject = function(kernel32, "WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
GetExitCodeProcess = function(kernel32, "GetExitCodeProcess", wt.BOOL, wt.HANDLE, LPDWORD)
GetProcessTimes = function(
    kernel32, "GetProcessTimes", wt.BOOL, wt.HANDLE, *(ctypes.POINTER(ctypes.c_uint64),) * 4
)
GetSystemTimes = function(kernel32, "GetSystemTimes", wt.BOOL, *(ctypes.POINTER(ctypes.c_uint64),) * 3)
QueryPerformanceCounter = function(
    kernel32, "QueryPerformanceCounter", wt.BOOL, ctypes.POINTER(ctypes.c_int64)
)
QueryPerformanceFrequency = function(
    kernel32, "QueryPerformanceFrequency", wt.BOOL, ctypes.POINTER(ctypes.c_int64)
)
IsWow64Process2 = function(
    kernel32, "IsWow64Process2", wt.BOOL, wt.HANDLE, ctypes.POINTER(wt.USHORT), ctypes.POINTER(wt.USHORT)
)
CreateJobObjectW = function(kernel32, "CreateJobObjectW", wt.HANDLE, ctypes.c_void_p, wt.LPCWSTR)
SetInformationJobObject = function(
    kernel32, "SetInformationJobObject", wt.BOOL, wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD
)
QueryInformationJobObject = function(
    kernel32,
    "QueryInformationJobObject",
    wt.BOOL,
    wt.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wt.DWORD,
    LPDWORD,
)
TerminateJobObject = function(kernel32, "TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
GetSystemCpuSetInformation = function(
    kernel32,
    "GetSystemCpuSetInformation",
    wt.BOOL,
    ctypes.c_void_p,
    wt.ULONG,
    ctypes.POINTER(wt.ULONG),
    wt.HANDLE,
    wt.ULONG,
)
GetSystemDirectoryW = function(kernel32, "GetSystemDirectoryW", wt.UINT, wt.LPWSTR, wt.UINT)
CreateProcessW = function(
    kernel32,
    "CreateProcessW",
    wt.BOOL,
    wt.LPCWSTR,
    wt.LPWSTR,
    ctypes.c_void_p,
    ctypes.c_void_p,
    wt.BOOL,
    wt.DWORD,
    ctypes.c_void_p,
    wt.LPCWSTR,
    ctypes.c_void_p,
    ctypes.POINTER(PROCESS_INFORMATION),
)
ResumeThread = function(kernel32, "ResumeThread", wt.DWORD, wt.HANDLE)
GenerateConsoleCtrlEvent = function(kernel32, "GenerateConsoleCtrlEvent", wt.BOOL, wt.DWORD, wt.DWORD)
GetStdHandle = function(kernel32, "GetStdHandle", wt.HANDLE, wt.DWORD)
DuplicateHandle = function(
    kernel32,
    "DuplicateHandle",
    wt.BOOL,
    wt.HANDLE,
    wt.HANDLE,
    wt.HANDLE,
    PHANDLE,
    wt.DWORD,
    wt.BOOL,
    wt.DWORD,
)
CreateFileW = function(
    kernel32,
    "CreateFileW",
    wt.HANDLE,
    wt.LPCWSTR,
    wt.DWORD,
    wt.DWORD,
    ctypes.c_void_p,
    wt.DWORD,
    wt.DWORD,
    wt.HANDLE,
)
InitializeProcThreadAttributeList = function(
    kernel32,
    "InitializeProcThreadAttributeList",
    wt.BOOL,
    ctypes.c_void_p,
    wt.DWORD,
    wt.DWORD,
    ctypes.POINTER(ctypes.c_size_t),
)
UpdateProcThreadAttribute = function(
    kernel32,
    "UpdateProcThreadAttribute",
    wt.BOOL,
    ctypes.c_void_p,
    wt.DWORD,
    ctypes.c_size_t,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.c_void_p,
    ctypes.c_void_p,
)
DeleteProcThreadAttributeList = function(kernel32, "DeleteProcThreadAttributeList", None, ctypes.c_void_p)
CreateToolhelp32Snapshot = function(kernel32, "CreateToolhelp32Snapshot", wt.HANDLE, wt.DWORD, wt.DWORD)
Process32FirstW = function(kernel32, "Process32FirstW", wt.BOOL, wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
Process32NextW = function(kernel32, "Process32NextW", wt.BOOL, wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
WaitNamedPipeW = function(kernel32, "WaitNamedPipeW", wt.BOOL, wt.LPCWSTR, wt.DWORD)
SetNamedPipeHandleState = function(
    kernel32, "SetNamedPipeHandleState", wt.BOOL, wt.HANDLE, LPDWORD, LPDWORD, LPDWORD
)
TransactNamedPipe = function(
    kernel32,
    "TransactNamedPipe",
    wt.BOOL,
    wt.HANDLE,
    ctypes.c_void_p,
    wt.DWORD,
    ctypes.c_void_p,
    wt.DWORD,
    LPDWORD,
    ctypes.c_void_p,
)
CancelIoEx = function(kernel32, "CancelIoEx", wt.BOOL, wt.HANDLE, ctypes.c_void_p)
CreateNamedPipeW = function(
    kernel32,
    "CreateNamedPipeW",
    wt.HANDLE,
    wt.LPCWSTR,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    ctypes.c_void_p,
)
ConnectNamedPipe = function(kernel32, "ConnectNamedPipe", wt.BOOL, wt.HANDLE, ctypes.c_void_p)
DisconnectNamedPipe = function(kernel32, "DisconnectNamedPipe", wt.BOOL, wt.HANDLE)
ReadFile = function(
    kernel32, "ReadFile", wt.BOOL, wt.HANDLE, ctypes.c_void_p, wt.DWORD, LPDWORD, ctypes.c_void_p
)
WriteFile = function(
    kernel32, "WriteFile", wt.BOOL, wt.HANDLE, ctypes.c_void_p, wt.DWORD, LPDWORD, ctypes.c_void_p
)
GetNamedPipeClientProcessId = function(
    kernel32, "GetNamedPipeClientProcessId", wt.BOOL, wt.HANDLE, ctypes.POINTER(wt.ULONG)
)
GetActiveProcessorGroupCount = function(kernel32, "GetActiveProcessorGroupCount", wt.WORD)
GetActiveProcessorCount = function(kernel32, "GetActiveProcessorCount", wt.DWORD, wt.WORD)
SetThreadGroupAffinity = function(
    kernel32,
    "SetThreadGroupAffinity",
    wt.BOOL,
    wt.HANDLE,
    ctypes.POINTER(GROUP_AFFINITY),
    ctypes.POINTER(GROUP_AFFINITY),
)
SwitchToThread = function(kernel32, "SwitchToThread", wt.BOOL)
SetPriorityClass = function(kernel32, "SetPriorityClass", wt.BOOL, wt.HANDLE, wt.DWORD)
SetThreadPriority = function(kernel32, "SetThreadPriority", wt.BOOL, wt.HANDLE, ctypes.c_int)
LocalFree = function(kernel32, "LocalFree", ctypes.c_void_p, ctypes.c_void_p)

StartTraceW = function(
    advapi32, "StartTraceW", wt.ULONG, ctypes.POINTER(ctypes.c_uint64), wt.LPCWSTR, ctypes.c_void_p
)
ControlTraceW = function(
    advapi32, "ControlTraceW", wt.ULONG, ctypes.c_uint64, wt.LPCWSTR, ctypes.c_void_p, wt.ULONG
)
TraceSetInformation = function(
    advapi32, "TraceSetInformation", wt.ULONG, ctypes.c_uint64, ctypes.c_int, ctypes.c_void_p, wt.ULONG
)
TraceQueryInformation = function(
    advapi32,
    "TraceQueryInformation",
    wt.ULONG,
    ctypes.c_uint64,
    ctypes.c_int,
    ctypes.c_void_p,
    wt.ULONG,
    ctypes.POINTER(wt.ULONG),
)
OpenTraceW = function(advapi32, "OpenTraceW", ctypes.c_uint64, ctypes.POINTER(EVENT_TRACE_LOGFILEW))
ProcessTrace = function(
    advapi32,
    "ProcessTrace",
    wt.ULONG,
    ctypes.POINTER(ctypes.c_uint64),
    wt.ULONG,
    ctypes.c_void_p,
    ctypes.c_void_p,
)
CloseTrace = function(advapi32, "CloseTrace", wt.ULONG, ctypes.c_uint64)
QueryAllTracesW = function(
    advapi32, "QueryAllTracesW", wt.ULONG, ctypes.c_void_p, wt.ULONG, ctypes.POINTER(wt.ULONG)
)
OpenProcessToken = function(advapi32, "OpenProcessToken", wt.BOOL, wt.HANDLE, wt.DWORD, PHANDLE)
OpenThreadToken = function(advapi32, "OpenThreadToken", wt.BOOL, wt.HANDLE, wt.DWORD, wt.BOOL, PHANDLE)
GetTokenInformation = function(
    advapi32, "GetTokenInformation", wt.BOOL, wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, LPDWORD
)
ConvertSidToStringSidW = function(
    advapi32, "ConvertSidToStringSidW", wt.BOOL, ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR)
)
ConvertStringSecurityDescriptorToSecurityDescriptorW = function(
    advapi32,
    "ConvertStringSecurityDescriptorToSecurityDescriptorW",
    wt.BOOL,
    wt.LPCWSTR,
    wt.DWORD,
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.c_void_p,
)
ImpersonateNamedPipeClient = function(advapi32, "ImpersonateNamedPipeClient", wt.BOOL, wt.HANDLE)
RevertToSelf = function(advapi32, "RevertToSelf", wt.BOOL)
# Owner, group, DACL, SACL and the security descriptor holding them.
_SECURITY_PARTS = (ctypes.POINTER(ctypes.c_void_p),) * 5
GetSecurityInfo = function(
    advapi32, "GetSecurityInfo", wt.DWORD, wt.HANDLE, ctypes.c_int, wt.DWORD, *_SECURITY_PARTS
)
GetNamedSecurityInfoW = function(
    advapi32, "GetNamedSecurityInfoW", wt.DWORD, wt.LPCWSTR, ctypes.c_int, wt.DWORD, *_SECURITY_PARTS
)
GetAclInformation = function(
    advapi32, "GetAclInformation", wt.BOOL, ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.c_int
)
GetAce = function(advapi32, "GetAce", wt.BOOL, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p))
LookupAccountNameW = function(
    advapi32,
    "LookupAccountNameW",
    wt.BOOL,
    wt.LPCWSTR,
    wt.LPCWSTR,
    ctypes.c_void_p,
    LPDWORD,
    wt.LPWSTR,
    LPDWORD,
    ctypes.POINTER(ctypes.c_int),
)
IsUserAnAdmin = function(shell32, "IsUserAnAdmin", wt.BOOL)


def sid_text(sid):
    """The string form, S-1-..., of the SID at `sid`."""
    text = wt.LPWSTR()
    check(ConvertSidToStringSidW(sid, ctypes.byref(text)), "ConvertSidToStringSidW")
    try:
        return text.value
    finally:
        LocalFree(text)


def aces(acl):
    """(type, flags, rights, SID as text or None) of each entry of the access list at `acl`; the SID only of the
    entries that allow or deny."""
    size = ACL_SIZE_INFORMATION()
    check(
        GetAclInformation(acl, ctypes.byref(size), ctypes.sizeof(size), ACL_SIZE_INFORMATION_CLASS),
        "GetAclInformation",
    )
    found = []
    for index in range(size.AceCount):
        entry = ctypes.c_void_p()
        check(GetAce(acl, index, ctypes.byref(entry)), "GetAce")
        ace = ACCESS_ALLOWED_ACE.from_address(entry.value)
        kind = ace.Header.AceType
        sid = (
            sid_text(entry.value + ACCESS_ALLOWED_ACE.SidStart.offset)
            if kind in (ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE)
            else None
        )
        found.append((kind, ace.Header.AceFlags, ace.Mask, sid))
    return found


def system_directory():
    """The Windows system directory, where the system's own programs are."""
    buffer = ctypes.create_unicode_buffer(260)
    check(GetSystemDirectoryW(buffer, len(buffer)), "GetSystemDirectoryW")
    return buffer.value


def token_user(token):
    """The SID, as text, of the user `token` stands for."""
    buffer = ctypes.create_string_buffer(512)
    size = wt.DWORD()
    check(
        GetTokenInformation(token, 1, buffer, len(buffer), ctypes.byref(size)),
        "GetTokenInformation(TokenUser)",
    )
    return sid_text(ctypes.c_void_p.from_buffer(buffer).value)


def process_user(pid):
    """The SID, as text, of the user the process `pid` runs as."""
    process = check(OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid), f"OpenProcess({pid})")
    try:
        token = wt.HANDLE()
        check(OpenProcessToken(process, TOKEN_QUERY, ctypes.byref(token)), f"OpenProcessToken({pid})")
        try:
            return token_user(token)
        finally:
            CloseHandle(token)
    finally:
        CloseHandle(process)


def qpc():
    """The performance counter now, the clock of the kernel trace's events."""
    now = ctypes.c_int64()
    QueryPerformanceCounter(ctypes.byref(now))
    return now.value


def processors():
    """(group, number in the group) of every active logical processor, in the order the kernel trace numbers
    them."""
    return [
        (group, number)
        for group in range(GetActiveProcessorGroupCount())
        for number in range(GetActiveProcessorCount(group))
    ]
