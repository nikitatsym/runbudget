"""runbudget's helper on Windows: `python -I -B helper.pyz --user SID --home DIRECTORY`, from a scheduled task that
runs as SYSTEM.

It serves the pipe \\\\.\\pipe\\runbudget to the account SID alone, and while that account has runs on, keeps a
kernel event trace, the system logger session "runbudget", with the processor's InstructionRetired counter on
every context switch: the counter's growth on a processor between two switches belongs to the thread switched
out. For each run it sums what the threads of the run's root and of every process started below it retired,
those that have exited included, and tells the run's supervisor that sum, its number of processes and what made
it fall short. It starts no process, opens no path a client names, kills nothing and stops no trace but its own.
Its log, DIRECTORY/helper.log, holds what has no caller: its own failures.
"""

import argparse
import ctypes
import os
import struct
import sys
import threading
import time
import traceback
import uuid
from ctypes import wintypes as wt
from pathlib import Path

from runbudget import _pipe, _windows
from runbudget import _win32 as w
from runbudget._common import log, write_json

SESSION = "runbudget"
# The GUID of the helper's trace, which tells it from another program's trace of the same name.
SESSION_GUID = uuid.UUID("8d3a7f52-6c1e-4b9a-9e47-2f5d0c8b1a63")
# The files the helper keeps in its directory: its log, and the one that says which process serves the pipe.
LOG = "helper.log"
SERVING = "serving.json"
# Thread and Process events of the kernel trace, by the first 8 bytes of their provider GUIDs, and the event a
# real-time consumer gets for every buffer the kernel dropped.
_THREAD = int.from_bytes(uuid.UUID("3d6fa8d1-fe05-11d0-9dda-00c04fd7ba7c").bytes_le[:8], "little")
_PROCESS = int.from_bytes(uuid.UUID("3d6fa8d0-fe05-11d0-9dda-00c04fd7ba7c").bytes_le[:8], "little")
_LOST = int.from_bytes(uuid.UUID("6a399ae0-4bc6-4de9-870b-3657f8947e7e").bytes_le[:8], "little")
_THREAD_GUID = uuid.UUID("3d6fa8d1-fe05-11d0-9dda-00c04fd7ba7c").bytes_le
_CSWITCH = 36
_START, _END, _RUNDOWN = 1, 2, 3
# A context switch's thread ids, and the state of the thread switched out at byte 14; 4 is Terminated.
_SWITCH = struct.Struct("<II6xB")
_TERMINATED = 4
_PMC_COUNTERS = 8  # EVENT_HEADER_EXT_TYPE_PMC_COUNTERS
_PROCESSOR_INDEX = 0x200  # EVENT_HEADER_FLAG_PROCESSOR_INDEX
_REAL_TIME = 0x100
_SYSTEM_LOGGER = 0x02000000
_MS_FLUSH_TIMER = 0x10
_PROCESS_THREAD_CSWITCH = 0x1 | 0x2 | 0x10
_PROFILE = 0x01000000  # EVENT_TRACE_FLAG_PROFILE: a trace that samples the processors
_CONTROL_QUERY, _CONTROL_STOP = 0, 1
_TRACE_PROFILE_SOURCES, _TRACE_PMC_EVENTS, _TRACE_PMC_COUNTERS = 7, 8, 9
_REAL_TIME_EVENT_RECORD_RAW = 0x100 | 0x10000000 | 0x1000
_ERROR_CANCELLED = 1223
_KERNEL_LOGGERS = {"NT Kernel Logger"}
# The whole address space as one buffer: struct reads each event in place, with no ctypes call per field,
# which keeps a Python reader ahead of 800 thousand context switches a second.
_MEMORY = memoryview((ctypes.c_ubyte * (1 << 47)).from_address(0))
# EVENT_RECORD: flags, time stamp, provider, opcode, processor, extended items, user data size and pointers.
_HEADER = struct.Struct("<4xH10xqQ13xB34xH2xHHQQ").unpack_from
_PAIR = struct.Struct("<II").unpack_from
# EVENT_HEADER_EXTENDED_DATA_ITEM, 16 bytes: type, size, pointer.
_EXTENSION = struct.Struct("<2xH2xHQ").unpack_from
_QUAD = struct.Struct("<Q").unpack_from
_READY_PATIENCE = 10.0
_REGISTER_PATIENCE = 30.0
_BARRIER_PATIENCE = 30.0
_IDLE_SECONDS = 60.0
_WATCH_STEP = 0.25
_TICK_SECONDS = 0.05
_FORGET_AFTER_SECONDS = 60
_PRUNE_EVERY = 512
# The most supervisors served at once.
_CONVERSATIONS = 64


def main(argv=None):
    parser = argparse.ArgumentParser(prog="runbudget helper")
    parser.add_argument("--user", required=True, help="the SID of the account whose runs it counts")
    parser.add_argument("--home", required=True, type=Path, help="the helper's directory, for its log")
    args = parser.parse_args(argv)
    sys.stderr = open(args.home / LOG, "a", encoding="utf-8", buffering=1)
    w.check(w.SetPriorityClass(w.GetCurrentProcess(), w.HIGH_PRIORITY_CLASS), "SetPriorityClass")
    # A helper that was killed leaves its trace running with no one to read it.
    stop_trace()
    _Server(args.user, args.home / SERVING).serve()


class _Server:
    def __init__(self, user, serving):
        self.user = user
        self.serving = serving
        self.trace = _Trace()
        self.slots = threading.BoundedSemaphore(_CONVERSATIONS)

    def serve(self):
        descriptor = ctypes.c_void_p()
        w.check(
            w.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                f"D:P(A;;GA;;;SY)(A;;{_pipe.CLIENT_ACCESS:#x};;;{self.user})",
                1,
                ctypes.byref(descriptor),
                None,
            ),
            "ConvertStringSecurityDescriptorToSecurityDescriptorW",
        )
        attributes = w.SECURITY_ATTRIBUTES(ctypes.sizeof(w.SECURITY_ATTRIBUTES), descriptor, False)
        first = w.FILE_FLAG_FIRST_PIPE_INSTANCE
        while True:
            self.slots.acquire()
            pipe = w.CreateNamedPipeW(
                _pipe.PIPE,
                w.PIPE_ACCESS_DUPLEX | first,
                w.PIPE_TYPE_MESSAGE | w.PIPE_READMODE_MESSAGE | w.PIPE_REJECT_REMOTE_CLIENTS,
                w.PIPE_UNLIMITED_INSTANCES,
                _pipe.REPLY.size,
                _pipe.REQUEST.size,
                0,
                ctypes.byref(attributes),
            )
            if pipe == w.INVALID_HANDLE:
                raise w.error(f"CreateNamedPipeW({_pipe.PIPE})")
            if first:
                write_json(self.serving, {"pid": os.getpid(), "started": _windows.started(os.getpid())})
                first = 0
            if not w.ConnectNamedPipe(pipe, None) and ctypes.get_last_error() != w.ERROR_PIPE_CONNECTED:
                raise w.error("ConnectNamedPipe")
            threading.Thread(target=self.converse, args=(pipe,), daemon=True).start()

    def converse(self, pipe):
        """Answer one supervisor until it disconnects; the conversation lasts as long as its process does."""
        run = None
        opened = False
        try:
            client = wt.ULONG()
            w.check(w.GetNamedPipeClientProcessId(pipe, ctypes.byref(client)), "GetNamedPipeClientProcessId")
            user = None
            request = ctypes.create_string_buffer(_pipe.REQUEST.size + 1)
            size = wt.DWORD()
            while w.ReadFile(pipe, request, len(request), ctypes.byref(size), None):
                if size.value != _pipe.REQUEST.size:
                    return
                # A server may take on its client's identity only once it has read from the pipe.
                user = user or _client_user(pipe)
                operation, argument = _pipe.REQUEST.unpack(request.raw[: size.value])
                if user != self.user:
                    refusal = f"this helper counts the runs of {self.user} alone, not of {user}"
                elif operation == _pipe.OPEN and not opened:
                    refusal = self.trace.acquire()
                    opened = refusal is None
                elif operation == _pipe.REGISTER and opened and run is None:
                    run, refusal = self.trace.register(argument, client.value, user)
                elif operation == _pipe.POLL and run is not None:
                    refusal = None
                elif operation == _pipe.END and run is not None:
                    refusal = self.trace.end(run, argument)
                else:
                    refusal = f"request {operation} does not fit the conversation"
                if refusal:
                    reply = _pipe.REPLY.pack(_pipe.REFUSED, 0, 0, 0, refusal.encode()[:256])
                elif run is None:
                    reply = _pipe.REPLY.pack(_pipe.OK, 0, 0, 0, b"")
                else:
                    bits = self.trace.problems(run)
                    failures = self.trace.failures() if bits & _pipe.ERRORS else ""
                    reply = _pipe.REPLY.pack(
                        _pipe.OK, run.instructions, len(run.processes), bits, failures.encode()[:256]
                    )
                written = wt.DWORD()
                if not w.WriteFile(pipe, reply, len(reply), ctypes.byref(written), None) or refusal:
                    return
        finally:
            try:
                if run is not None:
                    run.active = False
                if opened:
                    self.trace.release()
            finally:
                w.DisconnectNamedPipe(pipe)
                w.CloseHandle(pipe)
                self.slots.release()


def _client_user(pipe):
    """The SID of the user the client of `pipe` runs as."""
    w.check(w.ImpersonateNamedPipeClient(pipe), "ImpersonateNamedPipeClient")
    try:
        token = wt.HANDLE()
        w.check(
            w.OpenThreadToken(w.GetCurrentThread(), w.TOKEN_QUERY, True, ctypes.byref(token)),
            "OpenThreadToken",
        )
    finally:
        w.check(w.RevertToSelf(), "RevertToSelf")
    try:
        return w.token_user(token)
    finally:
        w.CloseHandle(token)


class _Run:
    __slots__ = ("instructions", "processes", "marks", "active")

    def __init__(self, marks):
        self.instructions, self.processes, self.marks, self.active = 0, [], marks, True


class _Process:
    # A process is resolved once the runs it is in are known: when its own event and its parent's have come. Until
    # then the work of its threads waits in `pending`. `parent` is None for a process known so far only from the
    # event of one of its threads.
    __slots__ = ("pid", "parent", "start", "end", "runs", "pending", "resolved")

    def __init__(self, pid, parent, start):
        self.pid, self.parent, self.start, self.end = pid, parent, start, None
        self.runs, self.pending, self.resolved = (), 0, False


class _Trace:
    """The kernel trace, kept while some supervisor has opened it and a minute longer, and what its events
    add up to."""

    def __init__(self):
        self.lock = threading.Lock()
        self.users = 0
        # Counts the times the trace was left without users, so that a timer stops only the idleness it began with.
        self.idle = 0
        self.reader = None

    def acquire(self):
        """None once the trace runs, or why it cannot."""
        with self.lock:
            if self.reader is None:
                failure = self._start()
                if failure:
                    return f"the kernel trace cannot start: {failure}"
            self.users += 1
            return None

    def release(self):
        with self.lock:
            self.users -= 1
            if not self.users:
                self.idle += 1
                threading.Timer(_IDLE_SECONDS, self._stop_if_idle, args=(self.idle,)).start()

    def register(self, root, client, user):
        """The run whose root is the process `root`, which the client process `client` created for `user`,
        and None; or None and why there is none."""
        reader = self.reader
        deadline = time.monotonic() + _REGISTER_PATIENCE
        while True:
            process = reader.processes.get(root)
            if process is not None and process.resolved and process.start is not None and process.end is None:
                break
            if time.monotonic() > deadline:
                return None, f"the trace showed no start of process {root} in {_REGISTER_PATIENCE:g} s"
            time.sleep(0.002)
        if process.parent != client:
            return None, f"process {root} is not a child of the client, process {client}"
        if w.process_user(root) != user:
            return None, f"process {root} runs as another user"
        reader.note_sessions()
        run = _Run(self.marks())
        if reader.profiling():
            # A profiler that already runs is no change among the traces, and adds its work all the same.
            run.marks = {**run.marks, "profiler": -1}
        run.processes.append(process)
        process.runs = (*process.runs, run)
        return run, None

    def end(self, run, moment):
        """Wait until the trace has delivered every processor's events up to `moment`, the performance counter
        when the run's last process had exited, or mark the run late; look at the other traces once more;
        None."""
        if not self.reader.barrier(moment):
            run.marks = {**run.marks, "late": -1}
        self.reader.note_sessions()
        run.active = False
        return None

    def marks(self):
        """What the trace has seen go wrong so far, to tell what went wrong during a run."""
        reader = self.reader
        session = self._query()
        return {
            "lost": session.EventsLost + session.RealTimeBuffersLost + reader.lost,
            "chain": reader.broken,
            "decrease": reader.decreases,
            "no counter": reader.uncounted,
            "profiler": reader.profiled,
            "errors": reader.errors,
            "late": 0,
        }

    def failures(self):
        """How often the reader failed on events of each kind of failure: no more than a client may know."""
        return ", ".join(f"{count} x {kind}" for kind, count in sorted(self.reader.failures.items()))

    def problems(self, run):
        now = self.marks()
        bits = {
            "lost": _pipe.LOST,
            "chain": _pipe.CHAIN,
            "decrease": _pipe.DECREASE,
            "no counter": _pipe.NO_COUNTER,
            "profiler": _pipe.PROFILER,
            "errors": _pipe.ERRORS,
            "late": _pipe.LATE,
        }
        found = sum(bit for name, bit in bits.items() if now[name] != run.marks[name])
        if not self.reader.watcher.is_alive():
            found |= _pipe.UNWATCHED
        if not self.reader.thread.is_alive():
            found |= _pipe.UNREAD
        return found

    def _start(self):
        """Start the trace and its reader; None once they run, or why they cannot. A trace that did not get going
        is stopped again."""
        _control(_CONTROL_STOP)
        properties = w.TRACE_PROPERTIES()
        properties.p.Wnode.Guid.bytes[:] = SESSION_GUID.bytes_le
        properties.p.Wnode.ClientContext = 1  # the performance counter as the clock
        properties.p.LogFileMode = _REAL_TIME | _SYSTEM_LOGGER | _MS_FLUSH_TIMER
        properties.p.EnableFlags = _PROCESS_THREAD_CSWITCH
        properties.p.BufferSize, properties.p.MinimumBuffers, properties.p.MaximumBuffers = 1024, 64, 128
        properties.p.FlushTimer = 100
        properties.p.LogFileNameOffset = 0
        handle = ctypes.c_uint64()
        failed = w.StartTraceW(ctypes.byref(handle), SESSION, ctypes.byref(properties))
        if failed:
            return f"StartTraceW: {ctypes.FormatError(failed).strip()}"
        going = False
        reader = None
        try:
            source = _profile_sources().get("InstructionRetired")
            if source is None:
                return "the processor offers no InstructionRetired counter to the kernel trace"
            counters = (ctypes.c_ulong * 1)(source)
            event = w.CLASSIC_EVENT_ID()
            event.EventGuid.bytes[:] = _THREAD_GUID
            event.Type = _CSWITCH
            for kind, value, size in (
                (_TRACE_PMC_COUNTERS, counters, ctypes.sizeof(counters)),
                (_TRACE_PMC_EVENTS, ctypes.byref(event), ctypes.sizeof(event)),
            ):
                failed = w.TraceSetInformation(handle.value, kind, value, size)
                if failed:
                    return f"TraceSetInformation({kind}): {ctypes.FormatError(failed).strip()}"
            reader = _Reader()
            if not reader.ready.wait(_READY_PATIENCE) or reader.failure:
                return reader.failure or f"no context switch with the counter came in {_READY_PATIENCE:g} s"
            self.reader = reader
            going = True
            return None
        finally:
            if not going:
                _control(_CONTROL_STOP)
                if reader is not None:
                    reader.close()

    def _stop_if_idle(self, idle):
        with self.lock:
            if self.users or idle != self.idle or self.reader is None:
                return
            reader, self.reader = self.reader, None
            _control(_CONTROL_STOP)
            reader.close()

    def _query(self):
        properties = w.TRACE_PROPERTIES()
        failed = w.ControlTraceW(0, SESSION, ctypes.byref(properties), _CONTROL_QUERY)
        if failed:
            raise OSError(None, f"ControlTraceW(query): {ctypes.FormatError(failed).strip()}", None, failed)
        return properties.p


class Events:
    """What the kernel trace's events add up to: which process each thread belongs to, which runs each process is
    in, and the counter's growth on each processor, given to the thread switched out; and what went wrong.

    The trace hands on each processor's events in order, but those of different processors only as their buffers
    are flushed, so the switch of a new thread may come before the start of the thread, of its process or of its
    parent. What is not yet known waits until the event that tells it comes, for as long as the trace may take."""

    def __init__(self, cpus):
        self.last = [-1] * cpus
        self.current = [-1] * cpus
        self.clock = [0] * cpus
        self.threads = {}
        self.processes = {}
        # {thread id: (instructions, time of its first switch)} of threads whose start has not come yet.
        self.unnamed = {}
        # {parent pid: [processes it started]} of processes whose parent's start has not come yet.
        self.orphans = {}
        self.lost = self.broken = self.decreases = self.uncounted = self.errors = self.profiled = 0
        self.process_events = 0
        self.failures = {}
        self.ready = threading.Event()

    def on_event(self, record):
        try:
            self.take(record)
        except Exception as error:
            # no-report: an exception cannot cross the ctypes callback; the run's state and the pipe carry the failure to its client
            self.failed(error)

    def failed(self, error):
        """Note an event that could not be read: forget what the processors' counters stood at, which the event
        may have left half updated, so that no thread is given another's work; keep the first traceback of each
        kind of failure in the helper's log, and the number of each for the clients."""
        self.errors += 1
        self.last = [-1] * len(self.last)
        self.current = [-1] * len(self.current)
        kind = (
            type(error).__qualname__
            if type(error).__module__ == "builtins"
            else f"{type(error).__module__}.{type(error).__qualname__}"
        )
        if kind not in self.failures:
            log("ERROR", "the helper failed to read an event:\n" + "".join(traceback.format_exception(error)))
        self.failures[kind] = self.failures.get(kind, 0) + 1

    def take(self, record):
        flags, moment, provider, opcode, processor, extensions, size, items, data = _HEADER(_MEMORY, record)
        cpu = processor if flags & _PROCESSOR_INDEX else processor & 0xFF
        self.clock[cpu] = moment
        if provider == _THREAD:
            if opcode == _CSWITCH:
                self.switch(cpu, moment, data, size, _counter(extensions, items))
            elif opcode in (_START, _RUNDOWN):
                self.name_thread(*_pair(data, size, 0))
        elif provider == _PROCESS and opcode in (_START, _RUNDOWN, _END):
            pid, parent = _pair(data, size, 8)
            if opcode != _END:
                self.name_process(pid, parent, moment if opcode == _START else None)
            elif pid in self.processes:
                self.processes[pid].end = moment
            self.process_events += 1
            if self.process_events % _PRUNE_EVERY == 0:
                self.prune(moment)
        elif provider == _LOST:
            self.lost += 1

    def name_process(self, pid, parent, start):
        """A process that started at `start`, or ran when the trace began (None)."""
        process = self.processes.get(pid)
        if process is None or process.parent is not None or process.end is not None:
            process = self.processes[pid] = _Process(pid, parent, start)
        else:
            # Known so far from the event of one of its threads, which came first.
            process.parent, process.start = parent, start
        above = self.processes.get(parent)
        if start is None:
            self.resolve(process, ())
        elif above is not None and above.resolved and above.end is None:
            self.resolve(process, above.runs)
        else:
            self.orphans.setdefault(parent, []).append(process)

    def resolve(self, process, runs):
        """Put `process`, and the processes it started whose events came before its own, in those of `runs`
        that are on."""
        waiting = [(process, runs)]
        while waiting:
            process, runs = waiting.pop()
            process.runs = tuple(run for run in runs if run.active)
            for run in process.runs:
                run.processes.append(process)
            process.resolved = True
            pending, process.pending = process.pending, 0
            self.give(process, pending)
            waiting += [(child, process.runs) for child in self.orphans.pop(process.pid, [])]

    def name_thread(self, pid, tid):
        process = self.processes.get(pid)
        if process is None:
            process = self.processes[pid] = _Process(pid, None, None)
        self.threads[tid] = process
        work, _ = self.unnamed.pop(tid, (0, 0))
        self.give(process, work)

    def give(self, process, instructions):
        """Count `instructions` that the threads of `process` retired for the runs it is in, or keep them until
        its own event names its runs."""
        if not process.resolved:
            process.pending += instructions
            return
        for run in process.runs:
            run.instructions += instructions

    def switch(self, cpu, moment, data, size, value):
        if size < _SWITCH.size:
            raise ValueError(f"a context switch of {size} bytes")
        incoming, outgoing, state = _SWITCH.unpack_from(_MEMORY, data)
        current, self.current[cpu] = self.current[cpu], incoming
        if value is None:
            if self.ready.is_set():
                self.uncounted += 1
            self.last[cpu] = -1
            return
        last, self.last[cpu] = self.last[cpu], value
        if last < 0:
            self.ready.set()
            return
        if current != outgoing:
            self.broken += 1
            return
        if value < last:
            self.decreases += 1
            return
        # Thread 0 is a processor's idle thread.
        if not outgoing:
            return
        process = self.threads.get(outgoing)
        if process is None:
            work, first = self.unnamed.get(outgoing, (0, moment))
            self.unnamed[outgoing] = (work + value - last, first)
            return
        self.give(process, value - last)
        if state == _TERMINATED:
            # Its id may name a new thread from now on.
            del self.threads[outgoing]

    def prune(self, now):
        """Forget the processes that ended a minute ago and are in no run that is on, and their threads, and the
        work of threads that went unnamed for as long: threads that ran before the trace began, none of a run's."""
        frequency = ctypes.c_int64()
        w.QueryPerformanceFrequency(ctypes.byref(frequency))
        horizon = now - _FORGET_AFTER_SECONDS * frequency.value
        gone = {
            pid
            for pid, process in self.processes.items()
            if process.end is not None
            and process.end < horizon
            and not any(run.active for run in process.runs)
        }
        for pid in gone:
            del self.processes[pid]
        for tid in [tid for tid, process in self.threads.items() if process.pid in gone]:
            del self.threads[tid]
        self.unnamed = {tid: (work, first) for tid, (work, first) in self.unnamed.items() if first >= horizon}
        self.orphans = {
            parent: kept
            for parent, children in self.orphans.items()
            if (kept := [child for child in children if child.start >= horizon])
        }


def _pair(data, size, offset):
    """The two 32-bit numbers at `offset` in an event's `size` bytes of data at `data`."""
    if size < offset + 8:
        raise ValueError(f"an event of {size} bytes, not the {offset + 8} it should have")
    return _PAIR(_MEMORY, data + offset)


def _counter(count, items):
    """The InstructionRetired reading among an event's `count` extended data items at `items`, or None."""
    for index in range(count):
        kind, size, pointer = _EXTENSION(_MEMORY, items + 16 * index)
        if kind == _PMC_COUNTERS:
            if size < 8:
                raise ValueError(f"a counter reading of {size} bytes")
            return _QUAD(_MEMORY, pointer)[0]
    return None


class _Reader(Events):
    """The consumer of the kernel trace, on a thread of its own, with the threads that watch the other traces and
    switch every processor's thread out now and then."""

    def __init__(self):
        super().__init__(len(w.processors()))
        self.failure = None
        self.sessions = _foreign_sessions()
        self.sessions_lock = threading.Lock()
        self.callback = w.EVENT_RECORD_CALLBACK(self.on_event)
        self.watching = threading.Event()
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.watcher = threading.Thread(target=self.watch_sessions, daemon=True)
        self.ticker = threading.Thread(target=self.tick, daemon=True)
        for thread in (self.thread, self.watcher, self.ticker):
            thread.start()

    def read(self):
        trace = w.EVENT_TRACE_LOGFILEW()
        trace.LoggerName = SESSION
        trace.ProcessTraceMode = _REAL_TIME_EVENT_RECORD_RAW
        trace.EventRecordCallback = self.callback
        handle = w.OpenTraceW(ctypes.byref(trace))
        if handle == 0xFFFFFFFFFFFFFFFF:
            self.failure = f"OpenTraceW: {ctypes.FormatError(ctypes.get_last_error()).strip()}"
            self.ready.set()
            return
        w.check(w.SetThreadPriority(w.GetCurrentThread(), w.THREAD_PRIORITY_HIGHEST), "SetThreadPriority")
        status = w.ProcessTrace((ctypes.c_uint64 * 1)(handle), 1, None, None)
        w.CloseTrace(handle)
        if status not in (0, _ERROR_CANCELLED):
            raise OSError(None, f"ProcessTrace: {ctypes.FormatError(status).strip()}", None, status)

    def barrier(self, moment):
        """Whether every processor delivers an event stamped after `moment` in time: a thread visits each, then
        the trace flushes on its timer. None comes once the reading thread has ended."""
        visitor = threading.Thread(target=_visit_processors)
        visitor.start()
        visitor.join()
        deadline = time.monotonic() + _BARRIER_PATIENCE
        while min(self.clock) < moment:
            if time.monotonic() > deadline or not self.thread.is_alive():
                return False
            time.sleep(0.002)
        return True

    def tick(self):
        """Switch every processor's thread out every _TICK_SECONDS: a thread that keeps its processor to itself
        counts only once it is switched out, and the runs it is in should see their counts grow meanwhile."""
        w.check(w.SetThreadPriority(w.GetCurrentThread(), w.THREAD_PRIORITY_HIGHEST), "SetThreadPriority")
        while not self.watching.wait(_TICK_SECONDS):
            _visit_processors()

    def watch_sessions(self):
        while not self.watching.wait(_WATCH_STEP):
            self.note_sessions()

    def note_sessions(self):
        """Count a change among the other kernel traces, and every look that finds one sampling the
        processors."""
        sessions = _foreign_sessions()
        with self.sessions_lock:
            if sessions != self.sessions:
                self.profiled += 1
                self.sessions = sessions
            if any(flags & _PROFILE for _, _, flags in sessions):
                self.profiled += 1

    def profiling(self):
        """Whether another kernel trace sampled the processors at the last look."""
        with self.sessions_lock:
            return any(flags & _PROFILE for _, _, flags in self.sessions)

    def close(self):
        """Stop the threads, once the trace is stopped."""
        self.watching.set()
        for thread in (self.thread, self.watcher, self.ticker):
            thread.join(_READY_PATIENCE)
            if thread.is_alive():
                raise RuntimeError(f"the helper's thread {thread.name} did not stop in {_READY_PATIENCE:g} s")


def _visit_processors():
    """Run this thread on each processor in turn, which switches out the thread running there."""
    for group, number in w.processors():
        affinity = w.GROUP_AFFINITY(1 << number, group)
        w.check(
            w.SetThreadGroupAffinity(w.GetCurrentThread(), ctypes.byref(affinity), None),
            "SetThreadGroupAffinity",
        )
        w.SwitchToThread()


def stop_trace():
    """Stop this helper's kernel trace, if it runs; a trace of another program that took its name is left alone,
    and raises."""
    properties = w.TRACE_PROPERTIES()
    failed = w.ControlTraceW(0, SESSION, ctypes.byref(properties), _CONTROL_QUERY)
    if failed == w.ERROR_WMI_INSTANCE_NOT_FOUND:
        return
    if failed:
        raise OSError(None, f"ControlTraceW(query): {ctypes.FormatError(failed).strip()}", None, failed)
    guid = uuid.UUID(bytes_le=bytes(properties.p.Wnode.Guid.bytes))
    if guid != SESSION_GUID:
        raise RuntimeError(
            f"the kernel trace {SESSION!r} is another program's, {guid}, not runbudget's helper's"
        )
    _control(_CONTROL_STOP)


def _control(code):
    """ControlTraceW on this helper's own session alone."""
    properties = w.TRACE_PROPERTIES()
    failed = w.ControlTraceW(0, SESSION, ctypes.byref(properties), code)
    if failed not in (0, w.ERROR_WMI_INSTANCE_NOT_FOUND):
        raise OSError(None, f"ControlTraceW({code}): {ctypes.FormatError(failed).strip()}", None, failed)


def _profile_sources():
    """The processor's counters the kernel trace can take, by name."""
    buffer = ctypes.create_string_buffer(64 * 1024)
    size = wt.ULONG()
    failed = w.TraceQueryInformation(0, _TRACE_PROFILE_SOURCES, buffer, len(buffer), ctypes.byref(size))
    if failed:
        raise OSError(
            None,
            f"TraceQueryInformation(profile sources): {ctypes.FormatError(failed).strip()}",
            None,
            failed,
        )
    sources, offset = {}, 0
    while True:
        following, source = _PAIR(buffer, offset)
        sources[ctypes.wstring_at(ctypes.addressof(buffer) + offset + 24)] = source
        if not following:
            return sources
        offset += following


def _foreign_sessions():
    """(name, mode, flags) of every kernel trace but this helper's own."""
    count = 64
    while True:
        buffers = [w.TRACE_PROPERTIES() for _ in range(count)]
        pointers = (ctypes.c_void_p * count)(*map(ctypes.addressof, buffers))
        found = wt.ULONG()
        failed = w.QueryAllTracesW(pointers, count, ctypes.byref(found))
        if failed != w.ERROR_MORE_DATA:
            break
        count *= 2
    if failed:
        raise OSError(None, f"QueryAllTracesW: {ctypes.FormatError(failed).strip()}", None, failed)
    return sorted(
        (properties.logger, properties.p.LogFileMode, properties.p.EnableFlags)
        for properties in buffers[: found.value]
        if properties.logger != SESSION
        and (properties.p.LogFileMode & _SYSTEM_LOGGER or properties.logger in _KERNEL_LOGGERS)
    )


if __name__ == "__main__":
    main()
