#!/usr/bin/env python3
"""Compare a read-only APFS SFTP server with pyfsapfs; optionally get every file with OpenSSH."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory


def pack32(*values):
    return struct.pack(f">{len(values)}I", *values)


def string(value):
    return pack32(len(value)) + value


def packet(kind, request_id, body=b""):
    return pack32(5 + len(body)) + bytes([kind]) + pack32(request_id) + body


class Decoder(io.BytesIO):
    def exact(self, n):
        data = self.read(n)
        assert len(data) == n, ("truncated response", n, len(data))
        return data

    def integer(self):
        return struct.unpack(">I", self.exact(4))[0]

    def string(self):
        return self.exact(self.integer())

    def attributes(self):
        assert self.integer() == 15
        return struct.unpack(">Q5I", self.exact(28))

    def names(self, *, listing=False):
        result = {}
        for _ in range(self.integer()):
            name, longname = self.string(), self.string()
            assert name not in result
            if listing:
                assert longname.endswith(b" " + name), (name, longname)
                result[name] = self.attributes()
            else:
                assert name == longname and self.integer() == 0
                result[name] = None
        assert not self.read(1)
        return result


class SFTP:
    def __init__(self, command):
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.request_id = 0

    def receive(self):
        value = self.process.stdout.read(4)
        assert len(value) == 4, ("missing response", self.process.poll())
        length, = struct.unpack(">I", value)
        data = self.process.stdout.read(length)
        assert len(data) == length and length >= 5, ("truncated packet", length, len(data))
        return data[0], struct.unpack_from(">I", data, 1)[0], Decoder(data[5:])

    def send(self, requests):
        first = self.request_id + 1
        self.request_id += len(requests)
        self.process.stdin.write(b"".join(packet(kind, i, body)
                                          for i, (kind, body) in enumerate(requests, first)))
        self.process.stdin.flush()
        for i in range(first, self.request_id + 1):
            kind, reply_id, body = self.receive()
            assert reply_id == i, ("request ID", reply_id, i)
            yield kind, body

    def request(self, kind, payload=b"", expect=None):
        reply, body = next(self.send([(kind, payload)]))
        assert expect is None or reply == expect, (kind, payload, reply, body.read())
        return body

    def __enter__(self):
        return self

    def __exit__(self, exc, *_):
        self.process.stdin.close()
        self.process.stdout.close()
        if exc:
            self.process.kill()
        code = self.process.wait(timeout=5)
        if not exc:
            assert code == 0, code

    def hello(self):
        self.process.stdin.write(packet(1, 3))
        self.process.stdin.flush()
        kind, version, body = self.receive()
        assert (kind, version) == (2, 3)
        extensions = {}
        while body.tell() < len(body.getbuffer()):
            key = body.string()
            extensions[key] = body.string()
        assert extensions == {b"statvfs@openssh.com": b"2", b"limits@openssh.com": b"1"}
        size, self.read_limit, write_limit, handles = struct.unpack(
            ">4Q", self.request(200, string(b"limits@openssh.com"), 201).read())
        assert size >= self.read_limit + 13 and self.read_limit > 32768 and write_limit == 0 and handles

    def fsid(self, path):
        stats = struct.unpack(">11Q", self.request(200, string(b"statvfs@openssh.com") + string(path), 201).read())
        assert stats[0] > 0 and stats[9] & 1 and stats[10] >= 255, stats
        return stats[8]

    def close(self, handle):
        assert self.request(4, handle, 101).integer() == 0


def sha256(entry, path, client, attrs):
    handle = string(client.request(3, string(path) + pack32(1, 0), 102).string())
    assert client.request(8, handle, 105).attributes() == attrs, path
    got, want = hashlib.sha256(), hashlib.sha256()
    limit = client.read_limit
    # Pipeline multiple READs with unaligned offsets, including one at EOF.
    for start in range(0, entry.size + 1, 16 * limit):
        offsets = range(start, min(start + 16 * limit, entry.size + 1), limit)
        for off, (kind, reply) in zip(
                offsets, client.send([(5, handle + struct.pack(">QI", off, limit)) for off in offsets]), strict=True):
            if off == entry.size:
                assert kind == 101 and reply.integer() == 1, path
            else:
                assert kind == 103, (path, off, kind, reply.read())
                data = reply.string()
                assert len(data) == min(limit, entry.size - off), (path, off, len(data))
                expected = entry.read_buffer_at_offset(len(data), off)
                assert len(expected) == len(data), (path, off, len(expected))
                want.update(expected)
                got.update(data)
    assert client.request(5, handle + struct.pack(">QI", entry.size, 1), 101).integer() == 1
    client.close(handle)
    assert got.digest() == want.digest(), (path, got.hexdigest(), want.hexdigest())
    return want.hexdigest()


def compare(client, volume):
    client.hello()
    fsid = client.fsid(b"/")
    assert client.fsid(b"/../.") == fsid
    assert list(client.request(16, string(b"/../../."), 104).names()) == [b"/"]
    assert client.request(3, string(b"/not-created") + pack32(10, 0), 101).integer() == 3
    assert client.request(13, string(b"/"), 101).integer() == 3
    assert client.request(200, string(b"unsupported@example.org"), 101).integer() == 8
    assert client.request(7, pack32(99), 101).integer() == 5
    remaining = [(b"/", volume.get_root_directory(), None)]
    hashes = {}
    directories = links = 0
    compressed = []
    while remaining:
        path, entry, listing = remaining.pop()
        attrs = client.request(7, string(path), 105).attributes()
        size, uid, gid, mode, atime, mtime = attrs
        assert (mode, uid, gid) == (entry.file_mode, entry.owner_identifier, entry.group_identifier), path
        assert (atime, mtime) == (entry.get_access_time_as_integer() // 10**9,
                                 entry.get_modification_time_as_integer() // 10**9), path
        assert listing is None or listing == attrs, path
        if stat.S_ISDIR(mode):
            directories += 1
            handle = string(client.request(11, string(path), 102).string())
            assert client.request(8, handle, 105).attributes() == attrs, path
            names = {}
            while True:
                kind, reply = next(client.send([(12, handle)]))
                if kind == 101:
                    assert reply.integer() == 1, path
                    break
                assert kind == 104, path
                batch = reply.names(listing=True)
                assert batch and not (names.keys() & batch.keys()), path
                names.update(batch)
            client.close(handle)
            children = {child.name.encode(): child for child in entry.sub_file_entries}
            assert names.keys() == children.keys(), (path, names.keys() ^ children.keys())
            remaining.extend((path.rstrip(b"/") + b"/" + name, child, names[name])
                             for name, child in children.items())
        elif stat.S_ISREG(mode):
            assert size == entry.size, (path, size, entry.size)
            assert client.request(17, string(path), 105).attributes() == attrs, path
            hashes[path] = sha256(entry, path, client, attrs)
            if entry.has_extended_attribute_by_name("com.apple.decmpfs"):
                compressed.append(path)
        elif stat.S_ISLNK(mode):
            links += 1
            assert list(client.request(19, string(path), 104).names()) == [entry.symbolic_link_target.encode()], path
            # A dangling target is valid. If it exists, STAT and REALPATH must agree on it.
            kind, reply = next(client.send([(17, string(path))]))
            if kind == 105:
                followed = reply.attributes()
                assert not stat.S_ISLNK(followed[3]), path
                target, = client.request(16, string(path), 104).names()
                assert target.startswith(b"/")
                assert client.request(7, string(target), 105).attributes() == followed, path
            else:
                assert kind == 101 and reply.integer() in (2, 4), path
    print(f"SFTP/pyfsapfs matched: {directories} directories, {len(hashes)} regular files, {links} symlinks, "
          f"{len(compressed)} compressed files; fsid={fsid:016x}")
    for path in sorted(compressed)[:3]:
        print(f"decmpfs {path.decode()}: {hashes[path]}")
    return fsid, hashes


def openssh_batch(sftp, server, files, scratch):
    command = [sftp, "-b", "batch", "-D", server]
    with TemporaryDirectory(prefix="apfs-sftp-", dir=scratch) as out:
        commands = [b"ls -la /"]
        for i, (path, _) in enumerate(files):
            # Inside sftp's double-quotes, escape the quote and glob metacharacters.
            escaped = b"".join((b"\\" if c in b'"\\*?[' else b"") + bytes([c]) for c in path)
            commands.append(b'get "' + escaped + b'" ' + str(i).encode())
        batch = Path(out) / "batch"
        batch.write_bytes(b"\n".join(commands) + b"\nquit\n")
        try:
            proc = subprocess.run(command, cwd=out, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=60)
        except subprocess.TimeoutExpired as exc:
            last = (exc.stdout or b"").decode(errors="replace").splitlines()[-5:]
            raise RuntimeError(f"MSYS2 sftp timed out, last output:\n" + "\n".join(last)) from exc
        if proc.returncode:
            last = proc.stdout.decode(errors="replace").splitlines()[-5:]
            raise RuntimeError("MSYS2 sftp failed:\n" + "\n".join(last))
        for i, (path, expected) in enumerate(files):
            with (Path(out) / str(i)).open("rb") as file:
                got = hashlib.file_digest(file, "sha256").hexdigest()
            assert got == expected, (path, got, expected)


def openssh(sftp, server, hashes, scratch):
    # -D splits a server command on spaces (no shell quoting). Partition the
    # files to avoid serializing all the local OpenSSH round trips.
    if any(" " in arg for arg in server):
        raise ValueError("MSYS2 sftp -D requires server and image paths without spaces")
    files = list(hashes.items())
    workers = min(8, max(1, len(files) // 32))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(openssh_batch, sftp, " ".join(server), files[i::workers], scratch)
                for i in range(workers)]
        for job in jobs:
            job.result()
    print(f"MSYS2 sftp -D ls/get: {len(hashes)} files matched pyfsapfs SHA-256")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("server", type=Path)
    parser.add_argument("image", type=Path)
    parser.add_argument("--pyfsapfs", required=True, type=Path)
    parser.add_argument("--sftp", type=Path, help="OpenSSH sftp.exe from MSYS2")
    parser.add_argument("--scratch", type=Path, default=Path(".build/windows-apfs"),
                        help="existing directory for temporary OpenSSH downloads")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--size", type=int, default=0)
    parser.add_argument("--volume", type=int, default=0)
    args = parser.parse_args()
    sys.path.insert(0, str(args.pyfsapfs.resolve()))
    if os.name == "nt":
        dlls = os.add_dll_directory(str(args.pyfsapfs.resolve()))
    import pyfsapfs
    # Reuse the SSHRD verifier's read-only file window (also handles image offsets).
    import runpy
    helper = runpy.run_path(str(Path(__file__).resolve().parents[1] / "ssh-ramdisk-windows.py"))
    window = helper["OffsetFile"]
    image = args.image.resolve()
    length = args.size or image.stat().st_size - args.offset
    volume_file = window(image, args.offset, length)
    container = pyfsapfs.container()
    container.open_file_object(volume_file)
    server = [args.server.resolve().as_posix(), "--offset", str(args.offset), "--size", str(args.size),
              "--volume", str(args.volume), image.as_posix()]
    with SFTP(server) as client:
        fsid, hashes = compare(client, container.get_volume(args.volume))
    with SFTP(server) as client:
        client.hello()
        assert client.fsid(b"/") == fsid, "fsid changed across sessions"
    if args.sftp:
        openssh(str(args.sftp.resolve()), server, hashes, args.scratch.resolve())
    container.close()
    volume_file.f.close()
    if os.name == "nt":
        dlls.close()


if __name__ == "__main__":
    main()
