#!/usr/bin/env python3
"""Attach LLDB to a running iOS process through vphoned's loopback TCP tunnel."""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

# The embedded Windows Python ignores the script directory on sys.path.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from vphoned_client import connect, request, rpc

DEBUGSERVER = "/usr/libexec/debugserver"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FAILURES = (OSError, ValueError, KeyError, RuntimeError, http.client.HTTPException)


def app_pid(call, bundle_id):
    executable = call("apps.info", bundle_id=bundle_id).get("executable")
    if not executable:
        raise ValueError(f"no executable reported for {bundle_id}; use --pid")
    name = PurePosixPath(executable).name
    cursor = {}
    matches = []
    while True:
        page = call("processes.list", filter=name, **cursor)
        matches.extend(row["pid"] for row in page["processes"] if row.get("bundle_id") == bundle_id)
        if not page["truncated"]:
            break
        cursor = {"cursor": page["next_cursor"]}
    if not matches:
        raise ValueError(f"no running process for {bundle_id}; open the app first")
    if len(matches) != 1:
        raise ValueError(f"multiple running processes for {bundle_id}: {matches}; select one with --pid")
    return matches[0]


@contextmanager
def guest_debugserver(call, args, pid):
    ready = f"/var/tmp/com.vphone.windows.debugserver.{secrets.token_hex(8)}.port"
    argv = [f"--attach={pid}", "--named-pipe", ready, "127.0.0.1:0"]
    # The vphoned session owns the child and its process group. A launchd job
    # on the same guest is jetsammed at 6 MiB while listing dyld images.
    source = f"print(JSON.stringify(proc.run({json.dumps(DEBUGSERVER)}, {json.dumps(argv)})))\n"
    call("files.write", path=ready, content="pending")
    try:
        with connect(args.cid, args.vsock, args.timeout) as guest, guest.makefile("rb") as stream:
            upgrade(guest, stream, "/v1/shell")
            guest.settimeout(None)
            send = frame_writer(guest)
            ended = threading.Event()
            output = b""

            def drain():
                nonlocal output
                try:
                    while True:
                        opcode, data = receive_frame(stream)
                        if opcode == 8:
                            break
                        if opcode in (1, 2):
                            output = (output + data)[-4096:]
                        elif opcode == 9:
                            send(10, data)
                except (OSError, ValueError) as exc:
                    output += str(exc).encode("utf-8")
                finally:
                    ended.set()

            reader = threading.Thread(target=drain)
            reader.start()
            try:
                send(2, source.encode("utf-8"))
                deadline = time.monotonic() + args.timeout
                while True:
                    result = call("files.read", path=ready, binary=True, limit=6)
                    value, separator, _ = base64.b64decode(result["content"]).partition(b"\0")
                    # debugserver's port callback accepts a regular file.
                    # Reading it does not consume the sole TCP connection.
                    if separator and value.isdigit() and 1 <= int(value) <= 65535:
                        break
                    if ended.wait(0.25) or time.monotonic() >= deadline:
                        details = output.decode("utf-8", errors="replace").strip()
                        raise RuntimeError(f"guest debugserver did not listen for PID {pid}: {details}")
                yield int(value)
            finally:
                try:
                    send(8, b"\x03\xe8")
                except OSError:
                    pass  # The session is already gone.
                shutdown(guest)
                reader.join()
    finally:
        active_error = sys.exc_info()[0] is not None
        try:
            result = call("files.remove", path=ready)
            if not result["removed"]:
                raise RuntimeError(str(result))
        except FAILURES as exc:
            message = f"guest cleanup failed ({ready}): {exc}"
            if not active_error:
                raise RuntimeError(message) from exc
            print(message, file=sys.stderr)


def upgrade(guest, stream, path):
    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    guest.sendall((f"GET {path} HTTP/1.1\r\nHost: localhost\r\n"
                   f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                   "Sec-WebSocket-Version: 13\r\n\r\n").encode("ascii"))
    status = stream.readline(4096).split(None, 2)
    if status[:2] != [b"HTTP/1.1", b"101"]:
        raise RuntimeError(f"vphoned WebSocket upgrade failed for {path}: {b' '.join(status)!r}")
    headers = http.client.parse_headers(stream)
    accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
    connection = headers.get("Connection", "").lower().split(",")
    if (headers.get("Upgrade", "").lower() != "websocket" or "upgrade" not in map(str.strip, connection)
            or headers.get("Sec-WebSocket-Accept") != accept or "Sec-WebSocket-Extensions" in headers):
        raise RuntimeError("invalid vphoned WebSocket upgrade response")


def receive_frame(stream):
    def read(size):
        data = stream.read(size)
        if len(data) != size:
            raise ConnectionError("vphoned WebSocket closed without a close frame")
        return data

    flags, length = read(2)
    opcode = flags & 15
    # vphoned sends final, unmasked text, binary and control frames.
    if flags >> 4 != 8 or length & 128 or opcode not in (1, 2, 8, 9, 10) or (opcode >= 8 and length > 125):
        raise ValueError("unexpected vphoned WebSocket frame")
    if length == 126:
        length = struct.unpack("!H", read(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", read(8))[0]
    if length > 1 << 20:
        raise ValueError("vphoned WebSocket frame exceeds 1 MiB")
    return opcode, read(length)


def frame_writer(guest):
    write_lock = threading.Lock()

    def send(opcode, data=b""):
        size = len(data)
        header = (bytes((128 | opcode, 128 | size)) if size < 126
                  else struct.pack("!BBH", 128 | opcode, 128 | 126, size))
        mask = secrets.token_bytes(4)
        payload = bytes(byte ^ mask[i & 3] for i, byte in enumerate(data))
        with write_lock:
            guest.sendall(header + mask + payload)

    return send


def relay(local, guest, stream):
    send = frame_writer(guest)
    stopped = threading.Event()
    local_closed = threading.Event()
    upload_errors = []

    def upload():
        try:
            while data := local.recv(16384):
                send(2, data)
            local_closed.set()
            send(8, b"\x03\xe8")
            if stopped.wait(2):
                return
        except OSError as exc:
            if not stopped.is_set():
                upload_errors.append(exc)
        # Don't leave the reader blocked after LLDB goes away or a write fails.
        shutdown(guest)

    worker = threading.Thread(target=upload)
    worker.start()
    try:
        while True:
            opcode, data = receive_frame(stream)
            if opcode == 2:
                local.sendall(data)
            elif opcode == 1:
                raise ValueError("unexpected text in the vphoned TCP tunnel")
            elif opcode == 9:
                send(10, data)
            elif opcode == 8:
                if not local_closed.is_set():
                    send(8, data)
                if data not in (b"", b"\x03\xe8"):
                    code = int.from_bytes(data[:2], "big")
                    raise RuntimeError(f"vphoned TCP tunnel closed with code {code}; check guest debugserver")
                break
    except OSError:
        if not local_closed.is_set() or upload_errors:
            raise
    finally:
        stopped.set()
        shutdown(local)
        shutdown(guest)
        worker.join()
    if upload_errors:
        raise upload_errors[0]


def shutdown(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # The other end can already be closed.


def forward(listener, child, args, port):
    end = time.monotonic() + args.timeout
    listener.settimeout(0.25)
    while True:
        try:
            local, _ = listener.accept()
            break
        except TimeoutError:
            if child is not None and child.poll() is not None:
                raise RuntimeError(f"LLDB exited before connecting (exit status {child.returncode})")
            if time.monotonic() >= end:
                raise TimeoutError("LLDB did not connect to the local debugger port") from None
    listener.close()  # One LLDB connection per debugserver session.
    with local, connect(args.cid, args.vsock, args.timeout) as guest, guest.makefile("rb") as stream:
        upgrade(guest, stream, f"/v1/ports/{port}")
        guest.settimeout(None)
        relay(local, guest, stream)


def command_line(command):
    if os.name == "nt":
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in command)
    return shlex.join(command)


def run(args, lldb):
    health = request(args.cid, args.vsock, "GET", "/v1/health", timeout=args.timeout)
    missing = {"port_forward", "script_js"} - set(health["capabilities"])
    if missing:
        raise RuntimeError(f"missing vphoned capabilities: {', '.join(sorted(missing))}")

    def call(method, **params):
        try:
            return rpc(args.cid, args.vsock, method, timeout=args.timeout, **params)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"{method}: {exc}") from exc

    pid = args.pid if args.pid is not None else app_pid(call, args.bundle_id)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        endpoint = f"127.0.0.1:{listener.getsockname()[1]}"
        with guest_debugserver(call, args, pid) as port:
            command = [lldb, "--no-lldbinit", "-O", "platform select remote-ios", "-O",
                       "settings set symbols.load-on-demand true", "-O",
                       "settings set target.memory-module-load-level minimal", "-O",
                       "settings set target.preload-symbols false", "-O",
                       f"settings set plugin.process.gdb-remote.packet-timeout {args.timeout}"]
            if args.executable:
                command += ["--file", str(args.executable.resolve())]
            if args.batch:
                command.append("--batch")
            command += ["-o", f"process connect -p gdb-remote connect://{endpoint}"]
            for item in args.command:
                command += ["-o", item]
            print(f"Guest PID {pid}; LLDB command:\n{command_line(command)}", flush=True)
            if args.print_only:
                forward(listener, None, args, port)
                return 0

            # On Windows the console sends Ctrl+C to both processes. Leave it to LLDB
            # to interrupt the inferior instead of closing the bridge from Python.
            previous = signal.signal(signal.SIGINT, lambda *_: None) if os.name == "nt" else None
            try:
                with subprocess.Popen(command) as child:
                    try:
                        forward(listener, child, args, port)
                    except BaseException:
                        if child.poll() is None:
                            child.terminate()
                        raise
                    return child.wait()
            finally:
                if previous is not None:
                    signal.signal(signal.SIGINT, previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--bundle-id", help="bundle ID of an already running app")
    target.add_argument("--pid", type=int, help="guest process ID")
    parser.add_argument("--cid", type=int, default=os.environ.get("CID", "3"))
    parser.add_argument("--vsock", default=os.environ.get("VSOCK_UDS"), metavar="TARGET",
                        help="userspace vsock socket or tcp:HOST:PORT (default: VSOCK_UDS)")
    parser.add_argument("--lldb", default=os.environ.get("VPHONE_LLDB", "lldb"),
                        help="Windows LLDB executable (default: VPHONE_LLDB or lldb in PATH)")
    parser.add_argument("--executable", type=Path, help="matching local Mach-O for symbols")
    parser.add_argument("--print-only", action="store_true", help="print the LLDB command and forward its connection")
    parser.add_argument("--batch", action="store_true", help="run LLDB without an interactive prompt")
    parser.add_argument("--command", "-o", action="append", default=[], help="LLDB command after attach (repeatable)")
    parser.add_argument("--timeout", type=int, default=30, help="seconds for each RPC, initial connection and LLDB packet")
    args = parser.parse_args()
    if args.pid is not None and not 1 < args.pid <= 0x7fffffff:
        parser.error("--pid must be a guest PID greater than 1")
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    if args.executable is not None and not args.executable.is_file():
        parser.error(f"--executable is not a file: {args.executable}")
    lldb = shutil.which(args.lldb)
    if not lldb:
        parser.error(f"LLDB not found: {args.lldb}; pass --lldb with the path to lldb.exe")
    try:
        return run(args, str(Path(lldb).resolve()))
    except FAILURES as exc:
        parser.exit(1, f"error: {exc}\n")
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
