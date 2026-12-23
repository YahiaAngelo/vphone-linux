"""Client for vphoned, the control daemon inside the guest (port 1339 over vsock).

Shared by tools/vphone_dev.py (the `vphone` developer commands) and tools/vphone_mcp.py.
Standard library only.

    g = Guest(3)
    g.rpc("apps.launch", bundle_id="com.apple.Preferences")
    g.websocket("/v1/shell?program=sh")
"""
import base64
import json
import os
import re
import socket
import struct
import subprocess
import time
import urllib.parse

import vphone_vsock

PORT = 1339
VSOCK_BUFFER = 4 << 20


class GuestError(RuntimeError):
    """vphoned refused a request, or could not be reached."""


# ------------------------------------------------------------------ running VMs
def running_vms():
    """[{pid, vm, cid}] for every QEMU of ours, from its command line."""
    found = []
    try:
        pids = subprocess.run(["pgrep", "-x", "qemu-system-aar"], capture_output=True, text=True).stdout.split()
    except FileNotFoundError:
        return found
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = f.read().decode(errors="replace").split("\0")
        except OSError:
            continue
        vm = cid = None
        for a in args:
            m = re.match(r"file=(.*)/Disk\.(?:img|qcow2)(?:,|$)", a)
            if m:
                vm = m.group(1)
            m = re.search(r"guest-cid=(\d+)", a)
            if m:
                cid = int(m.group(1))
        if vm:
            found.append({"pid": int(pid), "vm": vm, "cid": cid})
    return found


# ------------------------------------------------------------------ WebSocket (client side)
class WebSocket:
    """Just enough of RFC 6455 for vphoned's /v1/shell and /v1/ports."""

    TEXT, BINARY, CLOSE, PING, PONG = 1, 2, 8, 9, 10

    def __init__(self, sock, leftover=b""):
        self.sock, self.buf = sock, bytearray(leftover)
        self.parts, self.part_op = [], None

    def fileno(self):
        return self.sock.fileno()

    def send(self, data, op=BINARY):
        head = bytearray([0x80 | op])
        n = len(data)
        if n < 126:
            head.append(0x80 | n)
        elif n < 1 << 16:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        if n:
            key = (mask * (n // 4 + 1))[:n]
            data = (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")
        self.sock.sendall(bytes(head) + mask + data)

    def feed(self):
        """Read what the socket has; False once the peer has closed it."""
        try:
            chunk = self.sock.recv(1 << 16)
        except (ConnectionResetError, BrokenPipeError):
            return False
        self.buf += chunk
        return bool(chunk)

    def messages(self):
        """Complete (op, payload) messages received so far; answers pings itself."""
        while len(self.buf) >= 2:
            fin, op = self.buf[0] & 0x80, self.buf[0] & 15
            n, at = self.buf[1] & 127, 2
            if n == 126:
                if len(self.buf) < 4:
                    return
                n, at = struct.unpack(">H", self.buf[2:4])[0], 4
            elif n == 127:
                if len(self.buf) < 10:
                    return
                n, at = struct.unpack(">Q", self.buf[2:10])[0], 10
            if len(self.buf) < at + n:
                return
            payload = bytes(self.buf[at:at + n])
            del self.buf[:at + n]
            if op == self.PING:
                self.send(payload, self.PONG)
            elif op >= 8:
                yield op, payload
            else:
                if op:
                    self.part_op = op
                self.parts.append(payload)
                if fin:
                    whole, self.parts = b"".join(self.parts), []
                    yield self.part_op, whole

    def close(self):
        try:
            self.send(struct.pack(">H", 1000), self.CLOSE)
        except OSError:
            pass
        self.sock.close()


# ------------------------------------------------------------------ vphoned
class OldDaemon(GuestError):
    """The phone's vphoned does not know the method."""


class Guest:
    def __init__(self, cid=3):
        self.cid = int(cid)

    def connect(self, timeout):
        try:
            return vphone_vsock.connect(self.cid, timeout)
        except OSError as e:
            raise GuestError(f"no answer from the phone on vsock CID {self.cid} ({e}); is it running and booted?") from e

    @staticmethod
    def _head(s):
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = s.recv(1 << 16)
            if not chunk:
                raise GuestError("vphoned closed the connection")
            raw += chunk
        head, _, rest = raw.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:])}
        return int(lines[0].split()[1]), headers, rest

    def request(self, method, path, body=b"", content_type="application/json", timeout=60):
        """(status, body). Raises GuestError when the phone does not answer."""
        s = self.connect(timeout)
        try:
            s.sendall(f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Type: {content_type}\r\n"
                      f"Connection: close\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
            status, headers, data = self._head(s)
            length = int(headers["content-length"]) if "content-length" in headers else None
            chunks, have = [data], len(data)
            while length is None or have < length:
                chunk = s.recv(1 << 20)
                if not chunk:
                    break
                chunks.append(chunk)
                have += len(chunk)
            return status, b"".join(chunks)
        except socket.timeout as e:
            raise GuestError(f"the phone did not answer {path} within {timeout:g} s") from e
        except OSError as e:
            raise GuestError(f"connection to the phone failed: {e}") from e
        finally:
            s.close()

    def health(self, timeout=5):
        return json.loads(self.request("GET", "/v1/health", timeout=timeout)[1])

    def rpc(self, method, timeout=60, /, **params):
        # While an app opens, iOS cannot list the screen or say which app is in front for a moment.
        # Only what changes nothing is tried again after the second: a tap may have been made.
        end = time.monotonic() + (10 if method.startswith("ui.") else 0)
        while True:
            try:
                return self._rpc(method, timeout, params)
            except GuestError as e:
                again = "AX element query failed" in str(e) or (
                    method in ("ui.tree", "ui.describe", "ui.wait", "ui.wait_gone") and "frontmost application could not be verified" in str(e))
                if not again or time.monotonic() > end:
                    raise
            time.sleep(0.5)

    def _rpc(self, method, timeout, params):
        body = json.dumps({"method": method, "params": params, "id": 1}).encode()
        _, data = self.request("POST", "/v1/rpc", body, timeout=timeout)
        try:
            reply = json.loads(data)
        except ValueError as e:
            raise GuestError(f"{method}: unreadable answer {data[:120]!r}") from e
        if "error" in reply:
            err = reply["error"]
            text = str(err.get("message", err) if isinstance(err, dict) else err)
            if text.startswith("Unknown method"):
                raise OldDaemon(f"this phone's vphoned does not know {method}. If it is an older one, update it "
                                "with tools/vphoned-update.sh (docs/RESEARCH.md)")
            raise GuestError(f"{method}: {text}")
        return reply.get("result", reply)

    def upload(self, data, guest_path, timeout=600):
        status, body = self.request("PUT", "/v1/files/content?path=" + urllib.parse.quote(guest_path, safe="/"),
                                    data, "application/octet-stream", timeout)
        if status != 200:
            raise GuestError(f"upload of {guest_path} failed ({status}): {body[:200].decode(errors='replace')}")

    def download(self, guest_path, limit=64 << 20, timeout=600):
        # files.read rather than GET /v1/files/content, which stalls after 64 KiB on vhost-vsock.
        r = self.rpc("files.read", timeout, path=guest_path, binary=True, limit=limit)
        data = base64.b64decode(r["content"])
        if r.get("truncated"):
            raise GuestError(f"{guest_path} is larger than {limit} bytes")
        return data

    def websocket(self, path, timeout=15):
        s = self.connect(timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            s.sendall(f"GET {path} HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
            status, _, rest = self._head(s)
        except OSError as e:
            s.close()
            raise GuestError(f"{path}: {e}") from e
        if status != 101:
            s.close()
            raise GuestError(f"{path}: this phone's vphoned does not offer it (HTTP {status})")
        s.settimeout(None)
        return WebSocket(s, rest)

    def eval(self, source, timeout=30):
        """The value of a script in vphoned's JavaScript session, as text."""
        r = self.rpc("script.eval", timeout + 10, source=source, timeout=timeout)
        if not r.get("ok"):
            raise GuestError(f"script: {r.get('error')}")
        return str(r.get("result"))

    def exists(self, path):
        try:
            return self.eval(f"fs.stat({json.dumps(path)}) ? 1 : 0") == "1"
        except OldDaemon:
            raise
        except GuestError:
            return False

    def mkdir(self, path):
        """The directory and its missing parents."""
        parts = path.strip("/").split("/")
        for n in range(1, len(parts) + 1):
            here = "/" + "/".join(parts[:n])
            if not self.exists(here):
                self.rpc("files.mkdir", path=here)

    def run(self, argv, stdin="", timeout=60):
        """Run one program in the guest: {status, signal, stdout, stderr}."""
        source = (f"JSON.stringify(proc.run({json.dumps(argv[0])}, {json.dumps(argv[1:])}, "
                  f"{json.dumps(stdin)}))")
        r = self.rpc("script.eval", timeout + 10, source=source, timeout=timeout)
        if not r.get("ok"):
            raise GuestError(f"could not run {argv[0]}: {r.get('error')}")
        return json.loads(r["result"])

    def wait_ready(self, seconds):
        end = time.monotonic() + seconds
        while True:
            try:
                if self.health().get("status") == "ok":
                    return
            except (GuestError, ValueError):
                pass
            if time.monotonic() > end:
                raise GuestError(f"iOS did not answer within {seconds:g} s")
            time.sleep(2)
