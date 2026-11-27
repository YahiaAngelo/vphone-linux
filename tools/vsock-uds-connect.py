#!/usr/bin/env python3
"""Connect to a guest vsock port through QEMU's virtio-vsock-uds-pci and relay stdin/stdout.

    tools/vsock-uds-connect.py TARGET [--port 1339]
    printf 'GET /v1/health HTTP/1.1\\r\\nHost: localhost\\r\\n\\r\\n' | tools/vsock-uds-connect.py D:/vm/3.sock

TARGET is the device's host side: its Unix socket (uds-path=) or tcp:HOST:PORT (tcp-port=,
loopback only). The script sends Firecracker's "CONNECT <port>\\n", waits for "OK <n>\\n" (not
echoed) and relays data. After stdin ends, it keeps the connection open until the guest closes
it, because vphoned drops a half-closed connection before it answers (--half-close changes
that). Exit status 2 means the guest refused the port, or the device has no guest driver yet.

Other tools import connect(target, port) through importlib; Python on Windows has no
socket.AF_UNIX, so Unix sockets there are opened through Winsock (Windows 10 1803+).
"""
import argparse
import os
import socket
import sys
import threading

AF_UNIX = getattr(socket, "AF_UNIX", 1)


class Refused(ConnectionRefusedError):
    pass


def _windows_unix_socket(path):
    import ctypes

    ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
    ws2.socket.restype = ctypes.c_size_t
    ws2.socket.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int)
    ws2.connect.argtypes = (ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int)
    ws2.closesocket.argtypes = (ctypes.c_size_t,)

    class SockaddrUn(ctypes.Structure):
        _fields_ = (("sun_family", ctypes.c_ushort), ("sun_path", ctypes.c_char * 108))

    raw = os.fsencode(path)
    if len(raw) >= 108:
        raise OSError(f"{path}: Unix socket paths are limited to 107 bytes")
    handle = ws2.socket(AF_UNIX, socket.SOCK_STREAM, 0)  # socket's import ran WSAStartup
    if handle == ctypes.c_size_t(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    addr = SockaddrUn(AF_UNIX, raw)
    if ws2.connect(handle, ctypes.byref(addr), ctypes.sizeof(addr)) != 0:
        error = ctypes.get_last_error()
        ws2.closesocket(handle)
        raise ConnectionRefusedError(error, f"{path}: {ctypes.FormatError(error)}")
    return socket.socket(AF_UNIX, socket.SOCK_STREAM, 0, fileno=handle)


def open_target(target, timeout=None):
    """The device's host side: a Unix socket path or tcp:HOST:PORT."""
    if target.startswith("tcp:"):
        host, _, port = target[4:].rpartition(":")
        s = socket.create_connection((host or "127.0.0.1", int(port)), timeout=timeout)
    elif hasattr(socket, "AF_UNIX"):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(target)
    else:
        s = _windows_unix_socket(target)
        s.settimeout(timeout)
    return s


def connect(target, port, timeout=None):
    """A stream socket connected to the guest's vsock port, after the CONNECT handshake."""
    s = open_target(target, timeout)
    try:
        s.sendall(f"CONNECT {port}\n".encode())
        line = b""
        while not line.endswith(b"\n"):
            try:
                byte = s.recv(1)
            except ConnectionResetError:
                byte = b""
            if not byte or len(line) > 64:
                raise Refused(f"guest vsock port {port} refused the connection")
            line += byte
        if not line.startswith(b"OK "):
            raise Refused(f"unexpected reply {line!r}")
    except BaseException:
        s.close()
        raise
    return s


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", help="the device's uds-path, or tcp:HOST:PORT")
    ap.add_argument("--port", type=int, default=1339, help="guest vsock port (default 1339, vphoned)")
    ap.add_argument("--timeout", type=float, help="seconds to wait for each socket operation")
    ap.add_argument("--half-close", action="store_true", help="shut down the write side when stdin ends")
    args = ap.parse_args()
    try:
        s = connect(args.target, args.port, args.timeout)
    except Refused as error:
        print(f"vsock-uds-connect: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"vsock-uds-connect: {args.target}: {error}", file=sys.stderr)
        return 1

    def pump_stdin():
        try:
            while True:
                data = sys.stdin.buffer.read1(65536)
                if not data:
                    break
                s.sendall(data)
            if args.half_close:
                s.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    threading.Thread(target=pump_stdin, daemon=True).start()
    out = sys.stdout.buffer
    try:
        while True:
            data = s.recv(65536)
            if not data:
                break
            out.write(data)
            out.flush()
    except ConnectionResetError:
        pass
    except OSError as error:
        print(f"vsock-uds-connect: {error}", file=sys.stderr)
        return 1
    finally:
        s.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
