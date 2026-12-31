"""What the helper makes of the Windows kernel trace's events, what the supervisor makes of its answers, which
commands it refuses, and what uninstalling the helper removes."""

import contextlib
import ctypes
import io
import os
import struct
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import runbudget
from runbudget._common import Count

if os.name == "nt":
    from runbudget import _helper, _install, _pipe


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


# test-skip: the trace consumer and helper installer use Windows APIs
@unittest.skipUnless(os.name == "nt", "the trace consumer and helper installer use Windows APIs")
class WindowsTraceTest(unittest.TestCase):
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
                Count(
                    5,
                    "the trace did not deliver the events up to the run's end in time; the trace saw 3 of its "
                    "processes start, its job 4",
                    False,
                ),
            )

    def test_a_count_that_may_hold_work_not_the_runs_or_grows_no_more_can_prove_no_breach(self):
        tree = runbudget._platform.Tree()
        for bits, failures, floor in (
            (_pipe.LATE, "", True),
            (_pipe.UNREAD, "", False),
            (_pipe.LOST | _pipe.PROFILER, "", False),
            (_pipe.UNWATCHED, "", False),
            (_pipe.ERRORS, "2 x struct.error", False),
        ):
            with self.subTest(bits):
                tree._helper = mock.Mock(ask=mock.Mock(return_value=(5, 1, bits, failures)))
                count = tree.instructions()
                self.assertEqual(count.floor, floor)
        self.assertEqual(count.problem, "the helper failed to read events (2 x struct.error)")

    def test_the_end_of_a_run_waits_for_no_events_once_their_reader_has_ended(self):
        reader = mock.Mock(clock=[0], **{"thread.is_alive.return_value": False})
        with (
            mock.patch.object(_helper, "_visit_processors"),
            mock.patch.object(_helper.time, "sleep", side_effect=AssertionError("waited")),
        ):
            self.assertFalse(_helper._Reader.barrier(reader, 1))

    def test_an_intel_processor_with_two_kinds_of_core_is_refused_before_the_helper_is_asked(self):
        tree = runbudget._platform.Tree()
        with (
            mock.patch.object(runbudget._platform, "_core_kinds", return_value={0, 1}),
            mock.patch.object(runbudget._platform, "_vendor", return_value="GenuineIntel"),
            mock.patch.object(_pipe, "Connection") as connection,
            self.assertRaisesRegex(runbudget.Unchecked, "Intel processor has cores of 2 kinds"),
        ):
            tree.start(["true"], None, {}, lambda: None)
        connection.assert_not_called()

    def refusal(self, command, directory, **env):
        """Why run() cannot start `command`, with an argument that cmd would change and `directory` as its PATH."""
        with mock.patch.object(_pipe, "Connection"), self.assertRaises(OSError) as caught:
            runbudget.run(
                [command, "%PATH%"],
                {runbudget.platform_key(): 1},
                cwd=directory.parent,
                env={**os.environ, "PATH": str(directory), **env},
            )
        return str(caught.exception)

    def test_a_batch_file_is_refused_before_it_runs_however_the_command_names_it(self):
        with tempfile.TemporaryDirectory() as scratch:
            tools = Path(scratch, "some tools")
            tools.mkdir()
            (tools / "tool.cmd").write_text("@echo ran>ran\n")
            for command in (
                "tool",
                "tool.CMD",
                "some tools/tool",
                "some tools/tool.cmd",
                str(tools / "tool.cmd"),
                str(tools / "tool.cmd. "),
            ):
                with self.subTest(command):
                    reason = self.refusal(command, tools)
                    self.assertIn(f"is a batch file, {tools / 'tool.cmd'},".lower(), reason.lower())
                    self.assertIn("put `cmd /c` in front of", reason)
            self.assertEqual(os.listdir(scratch), ["some tools"])

    def test_a_name_without_its_extension_means_the_file_that_the_runs_own_pathext_puts_first(self):
        with tempfile.TemporaryDirectory() as scratch:
            tools = Path(scratch, "tools")
            tools.mkdir()
            for name in ("tool.bat", "tool.cmd", "tool.exe"):
                (tools / name).touch()
            for order, first in ((".CMD;.BAT;.EXE", "tool.CMD"), (".BAT;.CMD;.EXE", "tool.BAT")):
                with self.subTest(order):
                    self.assertIn(str(tools / first), self.refusal("tool", tools, PATHEXT=order))

    def test_a_name_given_with_its_extension_is_that_file_and_any_other_gets_one_of_pathext(self):
        for name, files, pathext, found in (
            ("show.cmd", ["show.cmd", "show.cmd.exe"], ".EXE", "show.cmd"),
            ("show.cmd", ["show.cmd"], ".EXE", "show.cmd"),
            ("npm", ["npm", "npm.cmd"], ".EXE;.CMD", "npm.cmd"),
            ("tool3.13", ["tool3.13.cmd"], ".EXE;.CMD", "tool3.13.cmd"),
        ):
            with tempfile.TemporaryDirectory() as scratch:
                tools = Path(scratch, "tools")
                tools.mkdir()
                for file in files:
                    (tools / file).touch()
                for command in (name, f"tools/{name}", str(tools / name)):
                    with self.subTest(command=command, files=files):
                        reason = self.refusal(command, tools, PATHEXT=pathext)
                        self.assertIn(f"is a batch file, {tools / found},".lower(), reason.lower())

    def test_uninstall_removes_the_helpers_files_and_nothing_else(self):
        for others in ([], ["app", "app.new", "notes.txt"]):
            with self.subTest(others), tempfile.TemporaryDirectory() as scratch:
                home = Path(scratch, "runbudget")
                home.mkdir()
                for name in ["helper.pyz", "helper.log", *others]:
                    (home / name).touch()
                with (
                    mock.patch.object(_install, "HOME", home),
                    mock.patch.object(_install, "_stop_helper"),
                    mock.patch.object(_install.w, "IsUserAnAdmin", return_value=True),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    _install.uninstall()
                left = sorted(path.name for path in home.iterdir()) if home.exists() else None
                self.assertEqual(left, others or None)


if __name__ == "__main__":
    unittest.main()
