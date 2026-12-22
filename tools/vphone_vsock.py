"""One way to reach a guest's vsock port, for every tool here.

A VM has one of two datapaths (run-vphone.sh, VSOCK=): QEMU's own, whose host side is
the Unix socket $VSOCK_DIR/<cid>.sock ("CONNECT <port>", "OK <n>"), or the kernel's
vhost-vsock (AF_VSOCK). vhost-vsock drops any packet over 64 KiB that iOS sends and
never returns its buffer, so big replies lose bytes there and the channel can die.
"""
import os
import socket

VPHONED = 1339
# Linux caps the send credit at the socket's buffer and iOS returns credit only when its
# 512 KiB window is nearly full: with the default 256 KiB, a bigger body stalls.
BUFFER = 4 << 20


def unix_path(cid):
    """The Unix socket of a VSOCK=uds VM, or None."""
    path = os.path.join(os.environ.get("VSOCK_DIR") or "/tmp/vphone-vsock", f"{cid}.sock")
    return path if os.path.exists(path) else None


def connect(cid, timeout=None, port=VPHONED):
    """A connected stream socket to PORT in the guest; OSError when it does not answer."""
    path = unix_path(cid)
    s = socket.socket(socket.AF_UNIX if path else socket.AF_VSOCK, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        if not path:
            for opt in (socket.SO_VM_SOCKETS_BUFFER_MAX_SIZE, socket.SO_VM_SOCKETS_BUFFER_SIZE):
                s.setsockopt(socket.AF_VSOCK, opt, BUFFER)
            s.connect((cid, port))
            return s
        s.connect(path)
        s.sendall(b"CONNECT %d\n" % port)
        line = b""
        while not line.endswith(b"\n"):
            c = s.recv(1)
            if not c:
                raise ConnectionRefusedError(f"nothing listens on vsock port {port} of the guest")
            line += c
        if not line.startswith(b"OK"):
            raise ConnectionRefusedError(line.decode(errors="replace").strip())
        return s
    except BaseException:
        s.close()
        raise
