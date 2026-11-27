#!/usr/bin/env python3
"""Stage the device iOS SDK and Swift/Clang resources from your own Xcode XIP."""

import argparse
from collections import defaultdict
import hashlib
import json
import lzma
import os
from pathlib import Path
import posixpath
import re
import stat
import struct
import sys
import xml.etree.ElementTree as ET
import zlib

MIB = 1 << 20
MANIFEST = "manifest.json"
MARKER = ".source.json"
REQUIRED = (
    "iPhoneOS.sdk/SDKSettings.json",
    "iPhoneOS.sdk/System/Library/Frameworks/SwiftUI.framework/SwiftUI.tbd",
    "swift/iphoneos/libswiftCompatibilityConcurrency.a",
    "clang/lib/darwin/libclang_rt.ios.a",
)


def read_exact(file, count):
    data = file.read(count)
    if len(data) != count:
        raise ValueError(f"truncated archive at offset {file.tell() - len(data):#x}")
    return data


def content_range(file, length):
    magic, header, version, packed, unpacked, _ = struct.unpack(">4sHHQQI", read_exact(file, 28))
    if (magic != b"xar!" or version != 1 or header < 28 or header + packed > length
            or not 0 < packed <= 16 * MIB or not 0 < unpacked <= 16 * MIB):
        raise ValueError("invalid XAR header")
    file.seek(header)
    decoder = zlib.decompressobj()
    xml = decoder.decompress(read_exact(file, packed), unpacked + 1)
    if len(xml) != unpacked or not decoder.eof or decoder.unused_data:
        raise ValueError("invalid XAR table of contents")
    contents = [e.find("data") for e in ET.fromstring(xml).findall("./toc/file")
                if e.findtext("name") == "Content"]
    if len(contents) != 1 or contents[0] is None:
        raise ValueError("XAR requires exactly one Content entry")
    offset, size = (int(contents[0].findtext(tag, "-1")) for tag in ("offset", "length"))
    start = header + packed + offset
    if offset < 0 or size < 12 or start + size > length:
        raise ValueError("invalid XAR Content range")
    return start, start + size


class Pbzx:
    """A bounded random-access view of CPIO; no decompressed archive on disk."""

    def __init__(self, file, length):
        start, end = content_range(file, length)
        file.seek(start)
        magic, self.block_size = struct.unpack(">4sQ", read_exact(file, 12))
        if magic != b"pbzx" or not 0 < self.block_size <= 64 * MIB:
            raise ValueError("invalid XAR Content PBZX header")
        self.file = file
        self.blocks = []
        self.length = 0
        self.position = 0
        self.cached = -1
        self.data = b""
        while file.tell() < end:
            if end - file.tell() < 16:
                raise ValueError("truncated PBZX block header")
            decoded, stored = struct.unpack(">QQ", read_exact(file, 16))
            offset = file.tell()
            if (decoded > self.block_size or stored > self.block_size or offset + stored > end
                    or (decoded < self.block_size and offset + stored != end)):
                raise ValueError("invalid PBZX block bounds")
            self.blocks.append((offset, decoded, stored))
            self.length += decoded
            file.seek(offset + stored)

    def tell(self):
        return self.position

    def seek(self, position):
        self.position = position

    def block(self, index):
        if index != self.cached:
            offset, decoded, stored = self.blocks[index]
            self.file.seek(offset)
            data = read_exact(self.file, stored)
            if stored != self.block_size and (stored != decoded or data.startswith(b"\xfd7zXZ\x00")):
                decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=128 * MIB)
                data = decoder.decompress(data, max_length=decoded + 1)
                if not decoder.eof or decoder.unused_data or len(data) != decoded:
                    raise ValueError(f"invalid PBZX block {index}")
            self.cached, self.data = index, data
        return self.data

    def read(self, count):
        remaining = min(count, self.length - self.position)
        pieces = []
        while remaining > 0:
            index, offset = divmod(self.position, self.block_size)
            take = min(remaining, self.block_size - offset)
            pieces.append(self.block(index)[offset:offset + take])
            self.position += take
            remaining -= take
        return b"".join(pieces)


def catalog(source, length):
    entries, hardlinks = {}, {}
    children = defaultdict(list)
    while source.tell() < length:
        header = read_exact(source, 76)
        if not header.startswith(b"070707"):
            raise ValueError(f"invalid old-ASCII CPIO header at {source.tell() - 76:#x}")
        dev, ino, mode, count, namesize, size = (
            int(header[a:b], 8) for a, b in ((6, 12), (12, 18), (18, 24), (36, 42), (59, 65), (65, 76))
        )
        raw = read_exact(source, namesize)
        if not raw.endswith(b"\0") or b"\0" in raw[:-1]:
            raise ValueError("invalid CPIO pathname")
        name = raw[:-1].decode().removeprefix("./")
        if name == "TRAILER!!!":
            return entries, children
        offset = source.tell()
        if offset + size > length:
            raise ValueError(f"truncated CPIO entry: {name}")
        kind = stat.S_IFMT(mode)
        payload = (offset, size)
        if kind == stat.S_IFREG and count > 1:
            # Apple's CPIO keeps the size in alias entries, with a NULLcanary in place of the payload.
            key = (dev, ino)
            if read_exact(source, min(size, 10)) == b"NULLcanary":
                if key not in hardlinks or hardlinks[key][1] != size:
                    raise ValueError(f"invalid CPIO hardlink payload: {name}")
                payload = hardlinks[key]
            else:
                hardlinks[key] = payload
        if name in entries:
            raise ValueError(f"duplicate CPIO pathname: {name}")
        entries[name] = (kind, *payload)
        children[posixpath.dirname(name)].append(name)
        source.seek(offset + size)
    raise ValueError("CPIO trailer missing")


def safe_leaf(name):
    return (name not in ("", ".", "..") and not re.search(r'[\x00-\x1f<>:"/\\|?*]', name)
            and not (hasattr(os.path, "isreserved") and os.path.isreserved(name)))


def plan(source, entries, children, clang_version):
    directories = set()
    files = defaultdict(list)

    def resolve(name, seen=frozenset()):
        parts = name.split("/")
        if parts[0] != "Xcode.app" or not all(map(safe_leaf, parts)):
            raise ValueError(f"unsafe SDK symlink: {name}")
        if name in seen:
            raise ValueError(f"cyclic SDK symlink: {name}")
        seen = seen | {name}
        if name not in entries:
            parent, leaf = posixpath.split(name)
            if not parent:
                raise ValueError(f"missing SDK entry: {name}")
            return resolve(f"{resolve(parent, seen)}/{leaf}", seen)
        kind, offset, size = entries[name]
        if kind != stat.S_IFLNK:
            return name
        if size > 65536:
            raise ValueError(f"excessive SDK symlink length: {name}")
        source.seek(offset)
        target = posixpath.normpath(posixpath.join(posixpath.dirname(name), read_exact(source, size).decode()))
        return resolve(target, seen)

    def visit(name, output, ancestors=frozenset()):
        exact = resolve(name)
        kind, offset, size = entries[exact]
        if kind == stat.S_IFDIR:
            if exact in ancestors:
                raise ValueError(f"cyclic SDK directory: {name}")
            directories.add(output)
            for child in children[exact]:
                leaf = posixpath.basename(child)
                if not safe_leaf(leaf):
                    raise ValueError(f"unsafe SDK filename: {child}")
                visit(child, f"{output}/{leaf}", ancestors | {exact})
        elif kind == stat.S_IFREG:
            files[(offset, size)].append(output)
        else:
            raise ValueError(f"unsupported SDK entry type: {name}")

    developer = "Xcode.app/Contents/Developer"
    lib = developer + "/Toolchains/XcodeDefault.xctoolchain/usr/lib"
    if clang_version is None:
        candidates = [posixpath.basename(name) for name in children[resolve(lib + "/clang")]
                      if re.fullmatch(r"\d+(?:\.\d+)*", posixpath.basename(name))]
        if not candidates:
            raise ValueError("no Clang version in the Xcode default toolchain")
        clang_version = max(candidates, key=lambda version: tuple(map(int, version.split("."))))
    directories.add("swift")
    visit(developer + "/Platforms/iPhoneOS.platform/Developer/SDKs/iPhoneOS.sdk", "iPhoneOS.sdk")
    visit(lib + "/swift/iphoneos", "swift/iphoneos")
    visit(lib + "/clang/" + clang_version, "clang")
    return directories, files


def is_regular(path):
    return plain_type(path, stat.S_ISREG)


def plain_type(path, predicate):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not predicate(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
        raise ValueError(f"unexpected file type in SDK output: {path}")
    return True


def file_digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def verify(root, manifest):
    files = manifest["files"]
    if not all(name in files for name in REQUIRED):
        raise ValueError("staged output is missing required iOS SDK or toolchain files")
    checked = set()
    for current, dirs, names in os.walk(root):
        directory = Path(current)
        for name in dirs:
            plain_type(directory / name, stat.S_ISDIR)
        for name in names:
            path = directory / name
            relative = path.relative_to(root).as_posix()
            if relative in (MANIFEST, MARKER):
                continue
            if not is_regular(path) or relative not in files or file_digest(path) != files[relative]:
                raise ValueError(f"SDK output verification failed: {path}")
            checked.add(relative)
    if missing := files.keys() - checked:
        raise ValueError(f"SDK output verification failed: missing {min(missing)}")


def copy_payload(source, offset, size, destination):
    source.seek(offset)
    checksum = hashlib.sha256()
    while size:
        data = read_exact(source, min(size, MIB))
        checksum.update(data)
        if destination is not None:
            destination.write(data)
        size -= len(data)
    return checksum.hexdigest()


def extract(source, length, partial, clang_version):
    directories, files = plan(source, *catalog(source, length), clang_version)
    for directory in sorted(directories):
        path = partial / directory
        if not plain_type(path, stat.S_ISDIR):
            path.mkdir()
    temporary = partial / ".payload.part"
    temporary.unlink(missing_ok=True)
    hashes = {}
    # Keep reads in archive order, even when a resolved symlink points back in the CPIO.
    for (offset, size), names in sorted(files.items()):
        first, *aliases = names
        path = partial / first
        exists = is_regular(path)
        if exists:
            digest = copy_payload(source, offset, size, None)
            exists = path.stat().st_size == size and file_digest(path) == digest
        if not exists:
            with temporary.open("xb") as destination:
                digest = copy_payload(source, offset, size, destination)
            temporary.replace(path)
        hashes[first] = digest
        for name in aliases:
            alias = partial / name
            if not is_regular(alias) or not alias.samefile(path):
                os.link(path, temporary)
                temporary.replace(alias)
            hashes[name] = digest
    return hashes


def save_json(path, value):
    temporary = path.with_suffix(".part")
    temporary.unlink(missing_ok=True)
    with temporary.open("x", encoding="utf-8") as file:
        json.dump(value, file, sort_keys=True)
        file.write("\n")
    temporary.replace(path)


def windows_long_path(path):
    path = path.resolve()
    if sys.platform != "win32":
        return path
    name = str(path)
    return Path("\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name)


def stage(input_path, output, cpio, clang_version):
    source_stat = input_path.stat()
    identity = {"input": str(input_path), "size": source_stat.st_size, "mtime_ns": source_stat.st_mtime_ns,
                "cpio": cpio, "clang_version": clang_version}
    partial = output.with_name(output.name + ".partial")
    root = output if plain_type(output, stat.S_ISDIR) else partial
    finished = root / MANIFEST
    if plain_type(root, stat.S_ISDIR) and is_regular(finished):
        manifest = json.loads(finished.read_text(encoding="utf-8"))
        if manifest["schema"] != 1 or manifest["source"] != identity:
            raise ValueError(f"staged SDK uses a different input; use a new output directory: {root}")
        verify(root, manifest)
    else:
        if root == output:
            raise ValueError(f"output is not a staged SDK; choose a new directory: {output}")
        partial.mkdir(parents=True, exist_ok=True)
        plain_type(partial, stat.S_ISDIR)
        marker = partial / MARKER
        if is_regular(marker):
            if json.loads(marker.read_text(encoding="utf-8")) != identity:
                raise ValueError(f"partial SDK uses a different input; use a new output directory: {partial}")
            print(f"Resuming {partial}", flush=True)
        else:
            if any(path.name != ".source.part" for path in partial.iterdir()):
                raise ValueError(f"partial SDK has no source record: {partial}")
            save_json(marker, identity)
        print("Cataloging the CPIO and staging SDK files ...", flush=True)
        with input_path.open("rb") as file:
            source = file if cpio else Pbzx(file, source_stat.st_size)
            length = source_stat.st_size if cpio else source.length
            manifest = {"schema": 1, "source": identity, "files": extract(source, length, partial, clang_version)}
        if (after := input_path.stat()).st_size != source_stat.st_size or after.st_mtime_ns != source_stat.st_mtime_ns:
            raise ValueError(f"archive changed during extraction: {input_path}")
        (partial / "manifest.part").unlink(missing_ok=True)
        verify(partial, manifest)
        save_json(finished, manifest)
    if root == partial:
        (partial / MARKER).unlink(missing_ok=True)
        partial.rename(output)
    return len(manifest["files"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("xip", type=Path, help="your Xcode .xip, or already-unpacked Content.cpio with --cpio")
    parser.add_argument("output", type=Path, help="staged SDK root on an NTFS volume (or another hardlink-capable filesystem)")
    parser.add_argument("--cpio", action="store_true", help="read an already-extracted XIP Content.cpio directly")
    parser.add_argument("--clang-version", help="directory under Xcode's usr/lib/clang (default: highest version)")
    args = parser.parse_args()
    if args.clang_version and not re.fullmatch(r"\d+(?:\.\d+)*", args.clang_version):
        parser.error("--clang-version must be a numeric version")
    output = args.output.resolve()
    try:
        count = stage(windows_long_path(args.xip), windows_long_path(output), args.cpio, args.clang_version)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError, lzma.LZMAError, zlib.error, ET.ParseError) as exc:
        parser.exit(1, f"error: {exc}\n")
    print(f"Verified {count} staged files under {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
