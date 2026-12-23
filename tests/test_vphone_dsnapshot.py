"""vphone save, resume and saves, without a VM."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import vphone_dev as dev  # noqa: E402
import vphone_snapshot as snap  # noqa: E402
from vphone_guest import GuestError  # noqa: E402


class FakeMonitor:
    """A QEMU that writes the state file, or fails."""

    def __init__(self, vm, fail=False):
        self.vm, self.fail, self.calls, self.running = vm, fail, [], True

    def call(self, command, **a):
        self.calls.append(command)
        if command == "query-status":
            return {"running": self.running}
        if command == "migrate":
            assert "stop" in self.calls
            subprocess.run(["sh", "-c", a["uri"].removeprefix("exec:")], input=b"state", check=True)
        if command == "query-migrate":
            return {"status": "failed", "error-desc": "no"} if self.fail else {"status": "completed"}


class Snapshot(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.vm = os.path.realpath(d.name)
        for name in ("Disk.img", "nvram.bin"):
            with open(os.path.join(self.vm, name), "w") as f:
                f.write("old " + name)

    def save(self, monitor, **more):
        args = argparse.Namespace(**{"vm": None, "name": "a", "replace": False, "stop": False, "full": True,
                                     "timeout": 5, "json": False} | more)
        procs = {"cmdline": ["/q", "-accel", "tcg,tb-size=1", "-m", "1M"], "environ": ["SMP=6", "HOME=/x", "GFX=1", "SECRET=1"]}
        with mock.patch.object(snap, "pick", lambda _: {"pid": 1, "vm": self.vm}), \
                mock.patch.object(snap, "Monitor", lambda _: monitor), \
                mock.patch.object(snap, "read_proc", lambda _, what: procs[what]), \
                mock.patch.object(dev, "emit"):
            snap.cmd_save(args)

    def test_save(self):
        m = FakeMonitor(self.vm)
        self.save(m)
        self.assertEqual(m.calls[-1], "cont")
        d = os.path.join(self.vm, "saves", "a")
        self.assertEqual(sorted(os.listdir(d)), ["Disk.img", "how.json", "nvram.bin", "state.zst"])
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        with open(os.path.join(d, "how.json")) as f:
            self.assertEqual(json.load(f)["env"], {"SMP": "6", "GFX": "1"})     # nothing of the session's
        self.assertEqual([s["name"] for s in snap.saves(self.vm)], ["a"])
        with self.assertRaises(GuestError):
            self.save(FakeMonitor(self.vm))
        self.save(FakeMonitor(self.vm), replace=True)

    def test_failure_leaves_the_phone_running_and_the_earlier_state(self):
        self.save(FakeMonitor(self.vm))
        m = FakeMonitor(self.vm, fail=True)
        with self.assertRaises(GuestError):
            self.save(m, replace=True)
        self.assertEqual(m.calls[-2:], ["migrate_cancel", "cont"])
        self.assertEqual(os.listdir(os.path.join(self.vm, "saves")), ["a"])

    def test_a_paused_phone_stays_paused(self):
        m = FakeMonitor(self.vm)
        m.running = False
        self.save(m)
        self.assertNotIn("cont", m.calls)

    def test_same_machine(self):
        a = ["/q", "-smp", "8", "-qmp", "unix:/run/1.qmp", "-display", "none"]
        b = ["/q", "-smp", "8", "-incoming", "defer", "-qmp", "unix:/run/2.qmp", "-display", "none"]
        self.assertEqual(snap.comparable(a), snap.comparable(b))
        self.assertNotEqual(snap.comparable(a), snap.comparable(["/q", "-smp", "6", "-display", "none"]))

    def test_names_stay_inside(self):
        for bad in ("../x", "", ".", "a/b"):
            if bad:
                with self.assertRaises(GuestError):
                    snap.saves_dir(self.vm, bad)


if __name__ == "__main__":
    unittest.main()
