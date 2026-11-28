#!/usr/bin/env python3
"""Host-side HTTP over the guest's vphoned vsock port (1339)."""
import importlib
import json
import os
from pathlib import Path
import socket
import sys

# The sibling vsock-uds-connect.py is imported by module name; an embedded Python run with a
# ._pth file does not put the script's directory on sys.path, so add it.
sys.path.insert(0, str(Path(__file__).resolve().parent))


class VphonedError(ValueError):
    """An explicit error reply from vphoned, not a transport or decode failure."""

    def __init__(self, path, status, error):
        self.status = status
        self.error = error
        super().__init__(f"{path}: {error} (HTTP {status})")


def connect(cid, target=None, timeout=120):
    if not target:
        uds = Path(os.environ.get("VSOCK_DIR", "/tmp/vphone-vsock")) / f"{cid}.sock"
        if uds.exists():
            target = str(uds)
    if target:
        return importlib.import_module("vsock-uds-connect").connect(target, 1339, timeout=timeout)
    if not hasattr(socket, "AF_VSOCK"):
        raise OSError("no native AF_VSOCK; pass --vsock or set VSOCK_UDS")
    s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        # Let Linux advertise enough credit for the guest's 512 KiB receive window.
        for opt in (socket.SO_VM_SOCKETS_BUFFER_MAX_SIZE, socket.SO_VM_SOCKETS_BUFFER_SIZE):
            s.setsockopt(socket.AF_VSOCK, opt, 4 << 20)
        s.connect((cid, 1339))
    except BaseException:
        s.close()
        raise
    return s


def request(cid, target, method, path, body=None, *, timeout=120, content_type="application/json"):
    headers = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
    if body is not None:
        headers += f"Content-Type: {content_type}\r\nContent-Length: {len(body)}\r\n"
    with connect(cid, target, timeout) as s:
        s.sendall((headers + "\r\n").encode("ascii"))
        if body is not None:
            s.sendall(body)
        # vphoned can leave the connection open after its reply. Don't wait for EOF.
        with s.makefile("rb") as response:
            status = response.readline(4096).split()
            if len(status) < 2 or status[0] != b"HTTP/1.1" or not status[1].isdigit():
                raise ValueError("missing or invalid vphoned HTTP status")
            code = int(status[1])
            length = None
            while (line := response.readline(65536)) != b"\r\n":
                if not line.endswith(b"\r\n"):
                    raise ValueError("incomplete vphoned HTTP headers")
                key, _, value = line.partition(b":")
                if key.lower() == b"content-length":
                    length = int(value)
            if length is None or length < 0:
                raise ValueError("missing or invalid vphoned Content-Length")
            reply = response.read(length)
            if len(reply) != length:
                raise ValueError("incomplete vphoned HTTP body")
    result = json.loads(reply)
    if not isinstance(result, dict):
        raise ValueError(f"{path}: expected a vphoned JSON object")
    if code != 200 or "error" in result:
        raise VphonedError(path, code, result.get("error", result))
    return result


def rpc(cid, target, method, *, timeout=120, **params):
    body = json.dumps({"method": method, "params": params, "id": 1}).encode()
    return request(cid, target, "POST", "/v1/rpc", body, timeout=timeout)["result"]


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cid", type=int, default=os.environ.get("CID", "3"))
    parser.add_argument("--vsock", default=os.environ.get("VSOCK_UDS"), metavar="TARGET")
    parser.add_argument("method", help="'health' or the name of an RPC method")
    parser.add_argument("params", nargs="?", default="{}", help="RPC parameters as a JSON object")
    args = parser.parse_args()
    try:
        if args.method == "health":
            result = request(args.cid, args.vsock, "GET", "/v1/health")
        else:
            result = rpc(args.cid, args.vsock, args.method, **json.loads(args.params))
        print(json.dumps(result))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.exit(1, f"error: {exc}\n")


if __name__ == "__main__":
    main()
