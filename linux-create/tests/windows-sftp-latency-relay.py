#!/usr/bin/env python3
"""Run an SFTP server behind a relay that delays every byte by a fixed latency.

Usage: windows-sftp-latency-relay.py [--delay-ms N] [--busy-ms N] [--rate-mib N] [--log FILE] -- SERVER [ARGS...]

The relay speaks on its own standard streams (what VPhoneSFTPSession starts)
and forwards to SERVER's, holding each chunk for --delay-ms in each direction
without limiting how many chunks are in flight: a pure latency, as on a slow
guest link. --busy-ms and --rate-mib model a server process that handles one
request at a time (the guest's single-threaded dropbear and sftp-server): each
request is passed on only once the ones before it have been "served", taking
--busy-ms plus its length at --rate-mib MiB/s. Several relays are several such
servers. With --log, every request that changes the server's file system
is written as one tab-separated line, with FSETSTAT handles resolved to the
path OPEN named:  <op> <path> [flags=..] [uid=..] [gid=..] [perm=0o..] [target=..] at=<ns>
where <ns> is time.perf_counter_ns() when the request reached the relay: the
same clock in every relay process, so the logs of several merge in order.
windows-sftp-probe bench (tests/windows-sftp-probe/Bench.swift) uses it.
"""
import argparse
import os
import queue
import struct
import subprocess
import sys
import threading
import time

OPEN, CLOSE, WRITE, SETSTAT, FSETSTAT, MKDIR, RMDIR, REMOVE, RENAME, SYMLINK, EXTENDED = 3, 4, 6, 9, 10, 14, 15, 13, 18, 20, 200
HANDLE = 102


class Reader:
    def __init__(self, data):
        self.data, self.at = data, 0

    def u32(self):
        value = struct.unpack_from(">I", self.data, self.at)[0]
        self.at += 4
        return value

    def u64(self):
        value = struct.unpack_from(">Q", self.data, self.at)[0]
        self.at += 8
        return value

    def bytes(self):
        n = self.u32()
        value = self.data[self.at:self.at + n]
        self.at += n
        return value

    def text(self):
        return self.bytes().decode("utf-8", "surrogateescape")

    def attributes(self):
        flags = self.u32()
        fields = []
        if flags & 1:
            fields.append(f"size={self.u64()}")
        if flags & 2:
            fields.append(f"uid={self.u32()}")
            fields.append(f"gid={self.u32()}")
        if flags & 4:
            fields.append(f"perm={oct(self.u32())}")
        if flags & 8:
            fields.append(f"atime={self.u32()}")
            fields.append(f"mtime={self.u32()}")
        return fields


class Log:
    def __init__(self, path):
        self.file = open(path, "w", buffering=1, encoding="utf-8", errors="surrogateescape", newline="\n") if path else None
        self.lock = threading.Lock()
        self.opens = {}    # request id -> path
        self.handles = {}  # handle bytes -> path

    def line(self, *fields):
        with self.lock:
            self.file.write("\t".join(fields) + f"\tat={time.perf_counter_ns()}\n")

    def request(self, payload):
        kind = payload[0]
        r = Reader(payload)
        r.at = 1
        request_id = r.u32()
        if kind == OPEN:
            path = r.text()
            flags = r.u32()
            self.opens[request_id] = path
            if flags & 0x08:
                self.line("create", path, f"flags={flags:#x}", *r.attributes())
        elif kind == FSETSTAT:
            handle = r.bytes()
            self.line("fsetstat", self.handles.get(handle, "?"), *r.attributes())
        elif kind == SETSTAT:
            self.line("setstat", r.text(), *r.attributes())
        elif kind == MKDIR:
            self.line("mkdir", r.text(), *r.attributes())
        elif kind in (REMOVE, RMDIR):
            self.line("remove" if kind == REMOVE else "rmdir", r.text())
        elif kind == RENAME:
            self.line("rename", r.text(), r.text())
        elif kind == SYMLINK:
            # OpenSSH's order: target, then the link's path.
            target, path = r.text(), r.text()
            self.line("symlink", path, f"target={target}")
        elif kind == EXTENDED:
            name = r.text()
            if name == "lsetstat@openssh.com":
                self.line("lsetstat", r.text(), *r.attributes())
            elif name == "posix-rename@openssh.com":
                self.line("rename", r.text(), r.text())

    def reply(self, payload):
        if payload[0] == HANDLE:
            r = Reader(payload)
            r.at = 1
            request_id = r.u32()
            path = self.opens.pop(request_id, None)
            if path is not None:
                self.handles[r.bytes()] = path


def pump(source, sink, delay, inspect, cost=None):
    """Forward source to sink, each chunk held `delay` seconds after it arrived.

    With `cost` (seconds to serve a packet of the given length), packets are
    also held until the ones before them have been served, one at a time."""
    pending = queue.Queue()

    def send():
        while True:
            due, chunk = pending.get()
            if chunk is None:
                break
            wait = due - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                sink.write(chunk)
                sink.flush()
            except OSError:
                break
        try:
            sink.close()
        except OSError:
            pass

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    buffer = bytearray()
    served = 0.0
    while True:
        try:
            chunk = source.read(1 << 20)
        except OSError:
            chunk = b""
        if not chunk:
            break
        if not inspect and not cost:
            pending.put((time.monotonic() + delay, chunk))
            continue
        buffer += chunk
        arrived = time.monotonic() + delay
        while len(buffer) >= 4:
            length = struct.unpack_from(">I", buffer)[0]
            if len(buffer) < 4 + length:
                break
            packet = bytes(buffer[:4 + length])
            del buffer[:4 + length]
            if inspect:
                inspect(packet[4:])
            due = arrived
            if cost:
                served = max(arrived, served) + cost(length)
                due = served
            pending.put((due, packet))
    pending.put((0, None))
    sender.join()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--delay-ms", type=float, default=25)
    parser.add_argument("--busy-ms", type=float, default=0)
    parser.add_argument("--rate-mib", type=float, default=0)
    parser.add_argument("--log")
    parser.add_argument("server", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    command = options.server[1:] if options.server[:1] == ["--"] else options.server
    if not command:
        parser.error("no server command")
    log = Log(options.log)
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
    delay = options.delay_ms / 1000
    stdin = os.fdopen(sys.stdin.fileno(), "rb", buffering=0)
    stdout = os.fdopen(sys.stdout.fileno(), "wb", buffering=0)
    replies = threading.Thread(
        target=pump, args=(child.stdout, stdout, delay, log.reply if log.file else None), daemon=True)
    replies.start()
    cost = None
    if options.busy_ms or options.rate_mib:
        busy = options.busy_ms / 1000
        rate = options.rate_mib * 1048576
        cost = lambda length: busy + (length / rate if rate else 0)
    pump(stdin, child.stdin, delay, log.request if log.file else None, cost)
    code = child.wait()
    replies.join()
    if log.file:
        log.file.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
