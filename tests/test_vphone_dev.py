"""The `vphone` developer commands, without a phone: a fake vphoned on a Unix socket."""
import base64
import contextlib
import hashlib
import io
import json
import os
import plistlib
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import vphone_dev as dev  # noqa: E402
import vphone_guest  # noqa: E402

CRASH = json.dumps({"app_name": "Hello"}) + "\n" + json.dumps({
    "procName": "Hello", "pid": 42, "exception": {"type": "EXC_BREAKPOINT", "signal": "SIGTRAP"},
    "asi": {"libswiftCore.dylib": ["Fatal error: boom"]}, "faultingThread": 0,
    "usedImages": [{"name": "Hello"}],
    "threads": [{"frames": [{"imageIndex": 0, "symbol": "main", "symbolLocation": 8, "imageOffset": 1},
                            {"imageIndex": 0, "imageOffset": 4096}]}]})


class FakePhone:
    """Answers QEMU's CONNECT line, then vphoned's HTTP: RPCs, uploads and an echoing WebSocket."""

    def __init__(self, directory):
        self.calls, self.uploads = [], {}
        self.answers = {"apps.launch": {"pid": 42}, "apps.install": {}, "logs.syslog": {"entries": [
            {"date": "2026-12-22T10:11:12Z", "level": "notice", "subsystem": "a.b", "category": "c", "message": "hi"}]},
            "processes.list": {"processes": []}, "time.clock": {"time": 1000},
            "logs.crashes": {"crashes": [{"path": "/c.ips", "name": "Hello-2026.ips", "process": "Hello", "mtime": 1001}]},
            "files.read": {"content": base64.b64encode(CRASH.encode()).decode()}}
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(os.path.join(directory, "9.sock"))
        self.server.listen()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        f = c.makefile("rwb")
        f.readline()
        f.write(b"OK 1\n")
        f.flush()
        method, path, _ = f.readline().decode().split()
        h = {}
        for line in iter(f.readline, b"\r\n"):
            k, _, v = line.decode().partition(":")
            h[k.lower()] = v.strip()
        if h.get("upgrade") == "websocket":
            accept = base64.b64encode(hashlib.sha1((h["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
            f.write(b"HTTP/1.1 101 S\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n\x89\x01p")   # and a ping
            f.flush()
            while True:
                head = f.read(2)
                if len(head) < 2:
                    return
                n = head[1] & 127
                n = struct.unpack(">H", f.read(2))[0] if n == 126 else struct.unpack(">Q", f.read(8))[0] if n == 127 else n
                mask, data = f.read(4), f.read(n)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
                if head[0] & 15 == 8:
                    return
                if head[0] & 15 == 2:
                    size = bytes([n]) if n < 126 else b"\x7e" + struct.pack(">H", n) if n < 65536 else b"\x7f" + struct.pack(">Q", n)
                    f.write(b"\x82" + size + data)
                    f.flush()
        body = f.read(int(h.get("content-length", 0)))
        if method == "PUT":
            self.uploads[path] = body
            reply = {}
        else:
            r = json.loads(body)
            self.calls.append((r["method"], r["params"]))
            reply = {"result": self.answers[r["method"]]} if r["method"] in self.answers else {"error": {"message": "nope"}}
        out = json.dumps(reply).encode()
        f.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(out) + out)
        f.flush()
        c.close()


class Phone(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        env = mock.patch.dict(os.environ, {"VSOCK_DIR": self.dir.name})
        env.start()
        self.addCleanup(env.stop)
        self.phone = FakePhone(self.dir.name)
        self.addCleanup(self.phone.server.close)
        self.ipa = os.path.join(self.dir.name, "My App.ipa")
        with zipfile.ZipFile(self.ipa, "w") as z:
            z.writestr("Payload/Hello.app/Info.plist", plistlib.dumps(
                {"CFBundleIdentifier": "com.example.hello", "CFBundleExecutable": "Hello"}))

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = dev.main([*argv, "--cid", "9"])
        return status, out.getvalue(), err.getvalue()

    def test_run_shows_log_and_crash(self):
        with mock.patch("time.sleep"):
            status, out, err = self.run_cli("run", self.ipa)
        self.assertEqual(status, 1)
        self.assertIn("10:11:12 notice a.b/c: hi", out)
        self.assertIn("Fatal error: boom", out)
        self.assertIn("main + 8", out)
        self.assertIn("+0x1000", out)
        self.assertIn("it crashed", err)
        self.assertEqual(self.phone.calls[0], ("apps.install", {"path": "/var/root/Library/Caches/My_App.ipa"}))
        self.assertIn("/v1/files/content?path=/var/root/Library/Caches/My_App.ipa", self.phone.uploads)

    def test_errors_are_reported(self):
        status, out, err = self.run_cli("rpc", "no.such", "--json")
        self.assertEqual(status, 1)
        self.assertIn("nope", json.loads(out)["error"])
        self.assertIn("nope", err)

    def test_an_old_vphoned_is_named(self):
        real = json.dumps
        with mock.patch.object(json, "dumps", lambda x, **k: real(x, **k).replace("nope", "Unknown method: x")):
            for argv in (("js", "1"), ("shell",)):
                status, _, err = self.run_cli(*argv)
                self.assertEqual(status, 1)
                self.assertIn("vphoned-update.sh", err)

    def test_only_reading_is_tried_again_when_the_front_app_is_unknown(self):
        real, left = json.dumps, []

        def reply(x, **k):
            if "error" in x and left:
                left.pop()
                return real({"error": {"message": "frontmost application could not be verified"}}, **k)
            return real(x, **k)
        with mock.patch.object(json, "dumps", reply), mock.patch("time.sleep"):
            for method, tries in (("ui.wait", 3), ("ui.tap_element", 1)):
                left[:], self.phone.calls[:] = [1, 1], []
                with self.assertRaises(vphone_guest.GuestError):
                    vphone_guest.Guest(9).rpc(method)
                self.assertEqual(len(self.phone.calls), tries)

    def test_port_forward_carries_bytes(self):
        port = dev.forward(vphone_guest.Guest(9), 0, 22)
        for size in (5, 300, 200000):
            data = os.urandom(size)
            with socket.create_connection(("127.0.0.1", port), 10) as s:
                threading.Thread(target=s.sendall, args=(data,), daemon=True).start()
                got = b""
                while len(got) < size:
                    got += s.recv(65536)
            self.assertEqual(got, data)

    def test_mcp(self):
        asks = [{"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"method": "notifications/initialized"}, {"id": 2, "method": "tools/list"},
                {"id": 3, "method": "tools/call", "params": {"name": "crashes", "arguments": {"process": "Hello"}}},
                {"id": 4, "method": "tools/call", "params": {"name": "tap", "arguments": {}}},
                {"id": 5, "method": "nothing"}]
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools/vphone_mcp.py"), "--cid", "9"],
                           input="".join(json.dumps({"jsonrpc": "2.0", **a}) + "\n" for a in asks) + "junk\n",
                           capture_output=True, text=True, timeout=30)
        got = [json.loads(line) for line in r.stdout.splitlines()]
        self.assertEqual([m["id"] for m in got], [1, 2, 3, 4, 5, None], r.stderr)
        self.assertEqual(got[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertGreater(len(got[1]["result"]["tools"]), 10)
        self.assertIn("boom", got[2]["result"]["content"][0]["text"])
        self.assertTrue(got[3]["result"]["isError"])
        self.assertIn("error", got[4])


class Button(unittest.TestCase):
    def test_lock_is_vphoneds_power(self):
        g = mock.Mock()
        for name in ("lock", "home", "volume-up"):
            dev.button(g, name)
        self.assertEqual([c.kwargs["name"] for c in g.rpc.call_args_list], ["power", "home", "volume-up"])


class Copies(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for p in (mock.patch.object(dev, "DEVICES", self.dir.name), mock.patch.object(dev, "running_vms", lambda: self.running)):
            p.start()
            self.addCleanup(p.stop)
        self.running = []
        self.src = os.path.join(self.dir.name, "base")
        os.makedirs(os.path.join(self.src, "x_Restore"))
        for name, text in (("Disk.img", "disk"), ("nvram.bin", "nv"), ("ecid", "1"), ("serial.log", "l"), (".create-state", "booted\n")):
            with open(os.path.join(self.src, name), "w") as f:
                f.write(text)

    def cli(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return dev.main(list(argv))

    def read(self, *parts):
        with open(os.path.join(self.dir.name, *parts)) as f:
            return f.read()

    def test_clone_reset_delete(self):
        self.assertEqual(self.cli("clone", "base", "t1", "--full"), 0)
        self.assertEqual(self.read("t1", "cid").strip(), "4")     # base has no cid file: it uses 3
        self.assertFalse(os.path.exists(os.path.join(self.dir.name, "t1", "x_Restore")))
        self.assertFalse(os.path.exists(os.path.join(self.dir.name, "t1", "serial.log")))
        with open(os.path.join(self.dir.name, "t1", "Disk.img"), "w") as f:
            f.write("changed")
        self.assertEqual(self.read("base", "Disk.img"), "disk")
        self.assertEqual(self.cli("reset", "t1", "--full"), 0)
        self.assertEqual(self.read("t1", "Disk.img"), "disk")
        self.assertEqual(self.read("t1", "cid").strip(), "4")
        self.assertEqual(self.cli("delete", "t1", "--yes"), 0)
        self.assertFalse(os.path.exists(os.path.join(self.dir.name, "t1")))

    def test_a_linked_disk_is_not_shared(self):
        real = os.path.join(self.dir.name, "elsewhere.img")
        os.rename(os.path.join(self.src, "Disk.img"), real)
        os.symlink("../elsewhere.img", os.path.join(self.src, "Disk.img"))
        self.assertEqual(self.cli("clone", "base", "t1", "--full"), 0)
        self.assertEqual(self.cli("reset", "t1", "--full"), 0)
        copy = os.path.join(self.dir.name, "t1", "Disk.img")
        self.assertFalse(os.path.islink(copy))
        with open(copy, "w") as f:
            f.write("changed")
        self.assertEqual(self.read("elsewhere.img"), "disk")

    def test_a_linked_folder_stays_a_link(self):
        os.makedirs(os.path.join(self.dir.name, "drive", "fw"))
        os.symlink("../drive/fw", os.path.join(self.src, "FirmwareOriginals"))
        self.assertEqual(self.cli("clone", "base", "t1", "--full"), 0)
        self.assertEqual(os.readlink(os.path.join(self.dir.name, "t1", "FirmwareOriginals")),
                         os.path.realpath(os.path.join(self.dir.name, "drive", "fw")))

    def test_the_base_of_an_overlay_stays_a_link(self):
        real = os.path.join(self.dir.name, "elsewhere.img")
        os.rename(os.path.join(self.src, "Disk.img"), real)
        os.symlink("../elsewhere.img", os.path.join(self.src, "Disk.img"))
        with open(os.path.join(self.src, "Disk.qcow2"), "w") as f:
            f.write("overlay")
        for command in ("clone base t1 --full", "reset t1 --full"):
            self.assertEqual(self.cli(*command.split()), 0)
            self.assertEqual(os.readlink(os.path.join(self.dir.name, "t1", "Disk.img")), os.path.realpath(real))
            self.assertEqual(self.read("t1", "Disk.qcow2"), "overlay")

    def test_refusals(self):
        self.assertEqual(self.cli("delete", "base", "--yes"), 1)  # not a copy
        self.assertEqual(self.cli("reset", "base"), 1)
        self.assertEqual(self.cli("clone", "base", "../out", "--full"), 1)
        self.running = [{"pid": 1, "vm": self.src, "cid": 3}]
        self.assertEqual(self.cli("clone", "base", "t2", "--full"), 1)
        self.assertEqual(self.read("base", "Disk.img"), "disk")
        self.assertFalse(os.path.exists(os.path.join(self.dir.name, "t2")))


if __name__ == "__main__":
    unittest.main()
