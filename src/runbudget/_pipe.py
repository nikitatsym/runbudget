"""The pipe between runbudget's supervisors and its helper on Windows: fixed messages, one connection a run.

A supervisor sends OPEN, then REGISTER with the pid of the run's root, created suspended, then POLL as often as
it likes and END once every process of the run has exited, with the performance counter at that moment. The
helper answers each with a status, the instructions the run has retired, its number of processes, the
problems that make its count fall short, and a reason when it refuses.

SYSTEM owns the pipe, and its access list lets no one else create an instance of it, so whoever serves a
connection runs as SYSTEM. The account the helper serves may read and write a connection, and set its read mode.
"""

import ctypes
import struct
import threading
from ctypes import wintypes as wt

import runbudget
from runbudget import _win32 as w

PIPE = r"\\.\pipe\runbudget"
SYSTEM = "S-1-5-18"
# FILE_GENERIC_READ, FILE_WRITE_DATA and FILE_WRITE_ATTRIBUTES; not FILE_APPEND_DATA, which on a pipe is the
# right to create an instance of it, and so to serve its clients.
CLIENT_ACCESS = 0x120089 | 0x2 | 0x100
REQUEST = struct.Struct("<IQ")
REPLY = struct.Struct("<IQQQ256s")
OPEN, REGISTER, POLL, END = 1, 2, 3, 4
OK, REFUSED = 0, 1
LOST, CHAIN, DECREASE, NO_COUNTER, PROFILER, LATE, ERRORS, UNWATCHED, UNREAD = (1 << bit for bit in range(9))
PROBLEMS = {
    LOST: "the kernel trace lost events",
    CHAIN: "a processor's chain of context switches broke",
    DECREASE: "a processor's instruction counter went down, as after sleep or a reset by another program",
    NO_COUNTER: "context switches came without the instruction counter",
    PROFILER: "another kernel trace sampled the processors, whose work counts against the run",
    LATE: "the trace did not deliver the events up to the run's end in time",
    ERRORS: "the helper failed to read events",
    UNWATCHED: "the helper stopped watching the other kernel traces, so a profiler may have added its work",
    UNREAD: "the helper stopped reading the kernel trace",
}
# The problems after which a count proves no breach: it may hold work that was not the run's, or it stands still.
NOT_A_FLOOR = LOST | PROFILER | ERRORS | UNWATCHED | UNREAD
# How long the helper may take to answer: END waits for the trace to catch up with the run's end.
ANSWER_PATIENCE = 60.0
_BUSY_PATIENCE_MS = 5000


def problems(bits, failures=""):
    """What the problem `bits` stand for, with the kinds of `failures` to read events, or None when there are
    none."""
    texts = [
        f"{text} ({failures})" if bit == ERRORS and failures else text
        for bit, text in PROBLEMS.items()
        if bits & bit
    ]
    return "; ".join(texts) or None


class Connection:
    """A supervisor's connection to the helper, which SYSTEM must serve."""

    def __init__(self):
        while True:
            self._handle = w.CreateFileW(
                PIPE,
                CLIENT_ACCESS,
                0,
                None,
                w.OPEN_EXISTING,
                w.SECURITY_SQOS_PRESENT | w.SECURITY_IDENTIFICATION,
                None,
            )
            if self._handle != w.INVALID_HANDLE:
                break
            number = ctypes.get_last_error()
            if number == w.ERROR_PIPE_BUSY and w.WaitNamedPipeW(PIPE, _BUSY_PATIENCE_MS):
                continue
            if number == w.ERROR_FILE_NOT_FOUND:
                raise runbudget.Unchecked(
                    "Windows lets no process read the processor's instruction counter without administrator "
                    "rights, and the helper that reads it for runbudget is not running. Install it, as an "
                    "administrator: runbudget windows install --user USER"
                )
            if number == w.ERROR_ACCESS_DENIED:
                raise runbudget.Unchecked(
                    "the runbudget helper serves another account; an administrator installs it for this one with "
                    "`runbudget windows install --user USER`"
                )
            raise runbudget.Unchecked(
                f"the runbudget helper's pipe {PIPE} cannot be opened: {ctypes.FormatError(number)}"
            )
        ready = False
        try:
            self._check_server()
            mode = wt.DWORD(w.PIPE_READMODE_MESSAGE)
            w.check(
                w.SetNamedPipeHandleState(self._handle, ctypes.byref(mode), None, None),
                "SetNamedPipeHandleState",
            )
            ready = True
        finally:
            if not ready:
                w.CloseHandle(self._handle)

    def _check_server(self):
        """Unchecked unless SYSTEM owns the pipe and no one else may create an instance of it."""
        owner, entries = _security(self._handle)
        if owner != SYSTEM:
            raise runbudget.Unchecked(
                f"the pipe {PIPE} belongs to {owner}, not to SYSTEM as the runbudget helper's does: another program "
                "holds the helper's name"
            )
        loose = [
            f"{sid or 'an entry of type ' + str(kind)} may take {rights:#x}"
            for kind, _, rights, sid in entries
            if kind != w.ACCESS_DENIED_ACE_TYPE
            and (kind != w.ACCESS_ALLOWED_ACE_TYPE or sid != SYSTEM and rights & ~CLIENT_ACCESS)
        ]
        if loose:
            raise runbudget.Unchecked(
                f"the pipe {PIPE} lets others than SYSTEM serve it ({'; '.join(loose)}), unlike the helper of this "
                "runbudget: an administrator installs it again with `runbudget windows install --user USER`"
            )

    def ask(self, operation, argument=0):
        """The helper's answer to `operation` with `argument`: instructions, processes, problem bits and the
        kinds of its failures to read events. Unchecked when it refuses or does not answer in time."""
        request = REQUEST.pack(operation, argument)
        reply = ctypes.create_string_buffer(REPLY.size)
        size = wt.DWORD()
        outcome = []

        def transact():
            done = w.TransactNamedPipe(
                self._handle, request, len(request), reply, len(reply), ctypes.byref(size), None
            )
            outcome.append(0 if done else ctypes.get_last_error())

        asking = threading.Thread(target=transact, daemon=True)
        asking.start()
        asking.join(ANSWER_PATIENCE)
        if asking.is_alive():
            w.CancelIoEx(self._handle, None)
            asking.join()
            raise runbudget.Unchecked(f"the runbudget helper did not answer in {ANSWER_PATIENCE:g} s")
        if outcome[0]:
            raise runbudget.Unchecked(f"asking the runbudget helper failed: {ctypes.FormatError(outcome[0])}")
        if size.value != REPLY.size:
            raise runbudget.Unchecked(f"the runbudget helper answered {size.value} bytes, not {REPLY.size}")
        status, instructions, processes, bits, text = REPLY.unpack(reply.raw)
        text = text.rstrip(b"\0").decode()
        if status != OK:
            raise runbudget.Unchecked(f"the runbudget helper refused: {text}")
        return instructions, processes, bits, text

    def close(self):
        w.CloseHandle(self._handle)


def _security(handle):
    """The owner of the kernel object `handle` and the entries of its access list, as _win32.aces gives them."""
    owner, acl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    failed = w.GetSecurityInfo(
        handle,
        w.SE_KERNEL_OBJECT,
        w.OWNER_SECURITY_INFORMATION | w.DACL_SECURITY_INFORMATION,
        ctypes.byref(owner),
        None,
        ctypes.byref(acl),
        None,
        ctypes.byref(descriptor),
    )
    if failed:
        raise runbudget.Unchecked(f"the security of {PIPE} cannot be read: {ctypes.FormatError(failed)}")
    try:
        # No access list at all would let everyone do everything.
        entries = w.aces(acl) if acl else [(w.ACCESS_ALLOWED_ACE_TYPE, 0, 0xFFFFFFFF, "everyone")]
        return w.sid_text(owner), entries
    finally:
        w.LocalFree(descriptor)
