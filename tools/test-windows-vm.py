#!/usr/bin/env python3
"""Check pause ownership transitions without starting a VM or Windows window."""
from contextlib import contextmanager, redirect_stdout
import importlib
from io import StringIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import windows_vm
import vphoned_client
launcher = importlib.import_module("run-warwin")


class ImmediateThread:
    """Runs the clock offer at start(), so a test sees it."""

    def __init__(self, target, daemon, args=()):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)

    def is_alive(self):
        return False


class IdlePauseTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent.parent)
        self.addCleanup(scratch.cleanup)
        self.run = Path(scratch.name)
        self.armed = self.run / windows_vm.PAUSE_READY
        self.armed.touch()
        self.commands = []
        self.status = "running"
        self.lose_reply = False
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.object(windows_vm, "_qmp", self.qmp))
        self.window = self.enterContext(patch.object(windows_vm, "_PhoneWindow")).return_value
        self.offered = []
        self.enterContext(patch.object(windows_vm, "_offer_host_clock",
                                       lambda cid, vsock: self.offered.append((cid, vsock))))
        self.enterContext(patch.object(windows_vm.threading, "Thread", ImmediateThread))
        self.pause = windows_vm._IdlePause(123, self.run, {}, "phone", 3, "v.sock")

    @contextmanager
    def qmp(self, _ports, _name):
        def execute(command):
            self.commands.append(command)
            if command == "query-status":
                return {"status": self.status}
            if command == "stop":
                self.status = "paused"
                if self.lose_reply:
                    raise TimeoutError("lost stop reply")
            elif command == "cont":
                self.status = "running"
            else:
                self.fail(f"Unexpected command: {command}")
        yield execute

    def set_minimized(self, minimized):
        self.window.minimized.return_value = minimized
        self.pause.update()

    def test_pause_and_restore_only_on_transitions(self):
        self.set_minimized(True)
        self.set_minimized(True)
        self.set_minimized(False)
        self.set_minimized(False)
        self.assertEqual(self.commands, ["query-status", "stop", "query-status", "cont"])
        self.assertEqual(self.offered, [(3, "v.sock")])

    def test_do_not_resume_a_manual_pause(self):
        self.status = "paused"
        self.set_minimized(True)
        self.set_minimized(False)
        self.assertEqual(self.commands, ["query-status"])
        self.assertEqual(self.offered, [])
        self.assertEqual(self.status, "paused")

    def test_disarm_resumes_without_restoring_the_window(self):
        self.set_minimized(True)
        self.armed.unlink()
        self.set_minimized(True)
        self.set_minimized(True)
        self.assertEqual(self.commands, ["query-status", "stop", "query-status", "cont"])
        self.assertEqual(self.status, "running")

    def test_restore_after_lost_stop_reply(self):
        with patch.object(windows_vm.time, "monotonic", return_value=10) as monotonic:
            self.lose_reply = True
            self.set_minimized(True)
            monotonic.return_value = 13
            self.set_minimized(False)
        self.assertEqual(self.commands, ["query-status", "stop", "query-status", "cont"])
        self.assertEqual(self.status, "running")

class HostAudioTest(unittest.TestCase):
    def test_off_unless_asked_and_named_backends(self):
        for off in (None, "", "0"):
            self.assertIsNone(launcher.host_audio(off))
        self.assertEqual(launcher.host_audio("1"), "wasapi,id=warwin-audio")
        self.assertEqual(launcher.host_audio("wasapi"), "wasapi,id=warwin-audio")
        self.assertEqual(launcher.host_audio("dsound"), "dsound,id=warwin-audio")
        with self.assertRaises(ValueError):
            launcher.host_audio("on")


class HostClockTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        self.clock = windows_vm._HostClock(3, "v.sock")
        self.health = self.enterContext(patch.object(vphoned_client, "request"))
        self.health.return_value = {"status": "ok", "capabilities": ["clock", "timezone"]}
        self.rpc = self.enterContext(patch.object(vphoned_client, "rpc"))
        self.rpc.side_effect = lambda _, __, method, **params: (
            {"identifier": params["identifier"]} if method == "time.timezone" else {"changed": False})
        self.zone = self.enterContext(patch.object(windows_vm, "_windows_time_zone", return_value="America/New_York"))
        self.tick = self.enterContext(patch.object(windows_vm.time, "monotonic", return_value=100))
        self.enterContext(patch.object(windows_vm.threading, "Thread", ImmediateThread))

    def test_default_on_off_switch_and_restore_unchanged(self):
        self.assertIsNotNone(windows_vm._host_clock(3, "v.sock", "normal", {}))
        self.assertIsNone(windows_vm._host_clock(3, "v.sock", "normal", {"WARWIN_HOST_CLOCK": "0"}))
        self.assertIsNone(windows_vm._host_clock(3, "v.sock", "recovery", {}))

    def test_first_contact_and_resume_rechecks_clock_not_unchanged_zone(self):
        self.clock.update()
        self.clock.update()
        self.clock.resume()
        self.clock.update()
        self.assertEqual([call.args[2] for call in self.rpc.call_args_list],
                         ["time.clock", "time.timezone", "time.clock"])
        self.health.assert_called_once()

    def test_waits_for_guest_then_republishes_changed_zone(self):
        self.health.side_effect = [OSError(), {"status": "ok", "capabilities": ["timezone"]}]
        self.clock.update()
        self.tick.return_value = 104
        self.clock.update()
        self.rpc.assert_not_called()
        self.tick.return_value = 105
        self.clock.update()
        self.zone.return_value = "America/Chicago"
        self.tick.return_value = 165
        self.clock.update()
        self.assertEqual([call.kwargs["identifier"] for call in self.rpc.call_args_list],
                         ["America/New_York", "America/Chicago"])


if __name__ == "__main__":
    unittest.main()
