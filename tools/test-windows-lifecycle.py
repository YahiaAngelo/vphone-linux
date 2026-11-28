#!/usr/bin/env python3
"""Check boot/stop recovery without a VM: a dead vsock (vphoned never listening), a guest that is
already shutting down, a supervisor that died and left state.json and an orphaned "QEMU", and
the kill-on-close job that ties QEMU to its supervisor.

A fake supervisor speaks the run-directory protocol of tools/windows_vm.py (bundle lock, state.json,
stop -> stopped); its "QEMU" is a sleeping Python. The vsock is a loopback TCP listener that
answers CONNECT the way virtio-vsock-uds does when the guest refuses (it closes without "OK")."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS.parent / "setup" / "lib"))
import windows_vm  # noqa: E402
import windows_setup  # noqa: E402

SLEEPER = [sys.executable, "-c", "import time; time.sleep(600)"]
FAKE_SUPERVISOR = textwrap.dedent("""
    import json, msvcrt, subprocess, sys, time
    from pathlib import Path
    run = Path(sys.argv[1]); vm = run.parent.parent
    with (vm / ".windows-qemu.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        qemu = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        state = {"vm": str(vm), "run": str(run), "mode": "normal", "ports": {"qmp": 1}, "pids": {"qemu": qemu.pid}}
        (run / "state.tmp").write_text(json.dumps(state))
        (run / "state.tmp").replace(run / "state.json")
        while not (run / "stop").exists():
            time.sleep(0.05)
        qemu.kill()
        qemu.wait()
    (run / "state.json").unlink(missing_ok=True)
    (run / "stopped").touch()
""")


def wait_for(predicate, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class RefusingVsock:
    """virtio-vsock-uds's host side for a guest port nobody listens on: it reads the CONNECT line
    and closes the connection without "OK"."""

    def __init__(self, *, healthy=False):
        self.healthy = healthy
        self.server = socket.create_server(("127.0.0.1", 0))
        self.target = f"tcp:127.0.0.1:{self.server.getsockname()[1]}"
        self.connections = 0
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            with client:
                client.recv(64)
                self.connections += 1
                if self.healthy:
                    try:
                        client.sendall(b"OK 7\n")
                        client.recv(4096)
                        client.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n{"status":"ok"}')
                    except OSError:
                        pass

    def close(self):
        self.server.close()


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=TOOLS.parent)
        self.addCleanup(scratch.cleanup)
        self.vm = Path(scratch.name).resolve()
        self.run = self.vm / ".windows-runs" / "normal-1"
        self.run.mkdir(parents=True)
        (self.run / "launch.json").write_text(json.dumps({
            "vm": str(self.vm), "qemu": sys.executable, "name": "warwin-test", "mode": "normal",
            "vsock_uds": str(self.run / "v.sock"), "cid": 3}))
        self.vsock = RefusingVsock()
        self.addCleanup(self.vsock.close)
        self.output = StringIO()
        self.machine = windows_setup.VM(windows_setup.Commands(False), self.vm, 3)
        patcher = patch.object(windows_setup.VM, "socket_for", lambda _, run: self.vsock.target)
        patcher.start()
        self.addCleanup(patcher.stop)

    def supervise(self):
        self.supervisor = subprocess.Popen([sys.executable, "-c", FAKE_SUPERVISOR, str(self.run)])
        self.addCleanup(self.kill, self.supervisor)
        self.assertTrue(wait_for(lambda: (self.run / "state.json").is_file()), "fake supervisor did not start")
        self.qemu_pid = json.loads((self.run / "state.json").read_text())["pids"]["qemu"]
        self.addCleanup(self.kill_pid, self.qemu_pid)

    @staticmethod
    def kill(process):
        if process.poll() is None:
            process.kill()
            process.wait()

    @staticmethod
    def kill_pid(pid):
        if windows_vm.process_alive(pid):
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)

    def assert_stopped(self):
        self.assertTrue((self.run / "stopped").is_file())
        self.assertFalse((self.run / "state.json").exists())
        self.assertTrue(wait_for(lambda: not windows_vm.process_alive(self.qemu_pid), 10), "QEMU outlived the run")

    def test_stop_powers_off_at_once_when_vphoned_refuses(self):
        self.supervise()
        started = time.monotonic()
        with redirect_stdout(self.output):
            reason = self.machine.shutdown(self.run, 120, power_off=True)
        self.assertLess(time.monotonic() - started, 30)
        self.assertIn("vphoned is not running", reason)
        self.assertGreater(self.vsock.connections, 0)
        self.assert_stopped()

    def test_refused_shutdown_without_power_off_fails_fast_and_leaves_the_vm(self):
        self.supervise()
        started = time.monotonic()
        with self.assertRaisesRegex(TimeoutError, "vphoned is not running"):
            self.machine.shutdown(self.run, 120)
        self.assertLess(time.monotonic() - started, 10)
        self.assertTrue(windows_vm.process_alive(self.qemu_pid))
        self.assertFalse((self.run / "stopped").exists())

    def test_a_guest_already_shutting_down_gets_its_time(self):
        self.supervise()
        (self.run / "qemu.log").write_bytes(
            b"com.apple.xpc.launchd|2026-11-28 06:44:00.0 (system) <Notice>: System reboot initiated by: vphoned[93]\n")
        threading.Timer(2, lambda: (self.run / "stop").touch()).start()  # iOS powers off by itself
        with redirect_stdout(self.output):
            reason = self.machine.shutdown(self.run, 20, power_off=True)
        self.assertIsNone(reason)
        self.assert_stopped()

    def test_boot_without_vphoned_powers_off_and_explains(self):
        self.supervise()
        with redirect_stdout(self.output), self.assertRaises(RuntimeError) as failure:
            self.machine.boot_health(self.run, 2)
        self.assertIn("never accepted a connection on vphoned's vsock port 1339", str(failure.exception))
        self.assertIn("powered off", str(failure.exception))
        self.assert_stopped()

    def test_boot_restarts_an_owned_boot_after_sustained_refusals(self):
        self.supervise()
        first = self.run
        (first / "qemu.log").write_bytes(windows_setup.FIRST_DATA_UNLOCK + b"\n")
        self.machine.started = first
        healthy = RefusingVsock(healthy=True)
        self.addCleanup(healthy.close)

        def launch_again(graphics, *, after):
            self.assertEqual(graphics, "--gfx")
            self.assertEqual(after, first)
            self.assert_stopped()
            self.run = first.with_name("normal-2")
            self.run.mkdir()
            launch = json.loads((first / "launch.json").read_text())
            launch["vsock_uds"] = healthy.target
            (self.run / "launch.json").write_text(json.dumps(launch))
            self.supervise()
            return self.run

        with (patch.dict(os.environ, WARWIN_VPHONED_BOOT_RETRY="1"),
              patch.object(windows_setup, "VPHONED_RETRY_AFTER", 0.01),
              patch.object(windows_setup, "VPHONED_RETRY_REFUSED_FOR", 0.01),
              patch.object(self.machine, "normal", side_effect=launch_again) as launch,
              patch.object(self.machine, "socket_for", side_effect=lambda run: (
                  self.vsock.target if run == first else healthy.target)),
              redirect_stdout(self.output)):
            self.assertEqual(self.machine.boot_health(first, 3, graphics="--gfx"), self.run)
        launch.assert_called_once()
        self.assertGreaterEqual(self.vsock.connections, 2)
        self.assertGreaterEqual(healthy.connections, 1)
        self.assertIn("powering off and restarting once", self.output.getvalue())
        self.machine.stop(self.run)
        self.assert_stopped()

    def test_boot_retry_requires_a_launch_owned_by_this_command(self):
        self.supervise()
        (self.run / "qemu.log").write_bytes(windows_setup.FIRST_DATA_UNLOCK + b"\n")
        with (patch.dict(os.environ, WARWIN_VPHONED_BOOT_RETRY="1"),
              patch.object(windows_setup, "VPHONED_RETRY_AFTER", 0),
              patch.object(windows_setup, "VPHONED_RETRY_REFUSED_FOR", 0),
              patch.object(self.machine, "normal") as launch,
              redirect_stdout(self.output),
              self.assertRaisesRegex(RuntimeError, "powered off")):
            self.machine.boot_health(self.run, 0.5, graphics="--gfx")
        launch.assert_not_called()
        self.assert_stopped()

    def test_wait_notices_a_dead_qemu(self):
        self.supervise()
        self.kill_pid(self.qemu_pid)
        self.assertTrue(wait_for(lambda: not windows_vm.process_alive(self.qemu_pid)))
        with self.assertRaisesRegex(RuntimeError, "QEMU is gone"):
            self.machine.assert_running(self.run)

    def test_stale_state_is_recovered_and_its_orphan_powered_off(self):
        self.supervise()
        self.assertEqual(windows_vm.recover_stale(self.vm), [])  # a live supervisor owns it
        self.kill(self.supervisor)  # Task Manager, logoff or a crash: no finally runs
        self.assertTrue(windows_vm.process_alive(self.qemu_pid))
        self.assertTrue((self.run / "state.json").is_file())
        with redirect_stdout(self.output):
            self.assertIsNone(self.machine.running())
        self.assertIn("unclean stop", self.output.getvalue())
        self.assert_stopped()
        self.assertIn("recovered by PID", (self.run / "supervisor.log").read_text())

    def test_stop_finishes_a_run_without_supervisor(self):
        self.supervise()
        self.kill(self.supervisor)
        started = time.monotonic()
        windows_vm.stop(self.run, grace=0.5)
        self.assertLess(time.monotonic() - started, 15)
        self.assert_stopped()


class KillOnCloseJobTest(unittest.TestCase):
    def test_children_end_with_their_supervisor(self):
        holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""
            import subprocess, sys, time
            sys.path.insert(0, {str(TOOLS)!r})
            import windows_vm
            assign, close = windows_vm._kill_on_close_job()
            child = subprocess.Popen({SLEEPER!r})
            assign(child)
            print(child.pid, flush=True)
            time.sleep(600)
        """)], stdout=subprocess.PIPE, text=True)
        try:
            pid = int(holder.stdout.readline())
            self.assertTrue(windows_vm.process_alive(pid))
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()
        try:
            self.assertTrue(wait_for(lambda: not windows_vm.process_alive(pid)), "child outlived its supervisor")
        finally:
            LifecycleTest.kill_pid(pid)


if __name__ == "__main__":
    unittest.main()
