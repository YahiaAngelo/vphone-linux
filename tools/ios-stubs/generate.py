#!/usr/bin/env python3
"""Generate a link-only iOS SDK from a running Warwin phone's arm64e dyld cache."""

import argparse
from base64 import b64decode
from bisect import bisect_right
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from importlib import import_module
from itertools import islice
import json
import os
from pathlib import Path, PurePosixPath
import re
from struct import error as StructError, iter_unpack, unpack_from
import sys
from tempfile import NamedTemporaryFile
from threading import Lock

TOOLS = Path(__file__).resolve().parents[1]
WORKSPACE = TOOLS.parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(TOOLS))
sim = import_module("warwin-sim")

CACHE = "/System/Cryptexes/OS/System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64e"
FRAMEWORKS = "/System/Library/Frameworks/"
LIBSYSTEM = "/usr/lib/libSystem.B.dylib"
LIBOBJC = "/usr/lib/libobjc.A.dylib"
LINK_ALIASES = {"/usr/lib/libSystem.dylib": LIBSYSTEM, "/usr/lib/libobjc.dylib": LIBOBJC}
TARGETS = "[ arm64-ios, arm64e-ios ]"
CHUNK = 1 << 20
SCHEMA = 1


def u32(data, offset):
    return unpack_from("<I", data, offset)[0]


def cstring(data, offset, end):
    if not 0 <= offset < end:
        raise ValueError("string offset outside its record")
    stop = data.index(0, offset, end)
    return data[offset:stop].decode("utf-8"), stop + 1


def uleb(data, offset, end):
    value = 0
    for shift in range(0, 64, 7):
        if offset >= end:
            break
        byte = data[offset]
        if shift == 63 and byte > 1:
            break
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("invalid export trie ULEB128")


def export_symbols(data):
    """Read only dynamic exports, not the cache's local/debug symbol table."""
    if not data:
        return
    # Keep the traversal iterative; only the active path is a cycle check (tries may share nodes).
    active = set()
    pending = [(0, b"")]
    while pending:
        start, prefix = pending.pop()
        if prefix is None:
            active.remove(start)
            continue
        if start in active or start >= len(data):
            raise ValueError("invalid export trie child offset")
        active.add(start)
        pending.append((start, None))
        length, pos = uleb(data, start, len(data))
        end = pos + length
        if end >= len(data):
            raise ValueError("export trie node extends beyond the trie")
        if length:
            flags, _ = uleb(data, pos, end)
            yield prefix.decode("utf-8"), flags
        count = data[end]
        pos = end + 1
        for _ in range(count):
            stop = data.index(0, pos)
            if stop == pos:
                raise ValueError("empty export trie edge")
            label = data[pos:stop]
            child, pos = uleb(data, stop + 1, len(data))
            pending.append((child, prefix + label))


@dataclass(frozen=True)
class Image:
    name: str
    current_version: int
    compatibility_version: int
    flags: int
    reexports: tuple[str, ...]
    clients: tuple[str, ...]
    linkedit: tuple[int, int, int] | None
    export_range: tuple[int, int]


def read_image(data, count, flags):
    """Parse 64-bit little-endian Mach-O dylib load commands."""
    offset = 0
    name = ""
    current = compatibility = 0
    linkedit = export = legacy_export = None
    reexports, clients = [], []
    for _ in range(count):
        command, size = unpack_from("<II", data, offset)
        end = offset + size
        if size < 8 or size % 8 or end > len(data):
            raise ValueError("invalid Mach-O load command bounds")
        if command in (0xD, 0x8000001F, 0x14):  # ID_DYLIB, REEXPORT_DYLIB, SUB_CLIENT
            minimum = 12 if command == 0x14 else 24
            relative = u32(data, offset + 8)
            if not minimum <= relative < size:
                raise ValueError("invalid Mach-O dylib/client name offset")
            path, _ = cstring(data, offset + relative, end)
            if command == 0xD:
                name = path
                current, compatibility = unpack_from("<II", data, offset + 16)
            elif command == 0x14:
                clients.append(path)
            else:
                reexports.append(path)
        elif command == 0x19 and size >= 72 and data[offset + 8:offset + 24].rstrip(b"\0") == b"__LINKEDIT":
            vmaddr, _, fileoff, filesize = unpack_from("<4Q", data, offset + 24)
            linkedit = vmaddr, fileoff, filesize
        elif command == 0x80000033 and size == 16:  # DYLD_EXPORTS_TRIE
            export = unpack_from("<II", data, offset + 8)
        elif command in (0x22, 0x80000022) and size == 48:  # DYLD_INFO[_ONLY]
            legacy_export = unpack_from("<II", data, offset + 40)
        offset = end
    if offset != len(data) or not name:
        raise ValueError("invalid Mach-O dylib load commands")
    return Image(name, current, compatibility, flags, tuple(reexports), tuple(clients),
                 linkedit, export or legacy_export or (0, 0))


class GuestCache:
    def __init__(self, target, path, pool):
        self.target = target
        self.path = path
        self.lock = Lock()
        self.bytes_read = self.requests = 0
        header, self.main_size, mappings = self.header("")
        self.uuid = header[88:104].hex()
        # dyld_cache_header: modern images fields were moved to 0x1c0; old fields are zeroed.
        header_size = u32(header, 16)
        if header_size < 0x1cc or u32(header, 0xd8) != 2:
            raise ValueError("expected a modern iOS device dyld cache")
        suboffset, subcount = unpack_from("<II", header, 0x188)
        if subcount > 1024:
            raise ValueError("invalid subcache count")
        subs = []
        if subcount:
            raw = self.read("", suboffset, 56 * subcount)
            for uuid, _, suffix in iter_unpack("<16sQ32s", raw):
                name, _ = cstring(suffix, 0, len(suffix))
                if not re.fullmatch(r"\.[A-Za-z0-9][A-Za-z0-9._-]*", name):
                    raise ValueError(f"invalid subcache suffix: {name!r}")
                subs.append((name, uuid))

        def subcache(item):
            suffix, uuid = item
            subhdr, _, spans = self.header(suffix)
            if subhdr[88:104] != uuid:
                raise ValueError(f"{suffix}: subcache UUID does not match the main cache")
            return spans

        for spans in pool.map(subcache, subs):
            mappings.extend(spans)
        self.mappings = sorted(mappings)
        self.starts = [start for start, *_ in self.mappings]
        if any(left[1] > right[0] for left, right in zip(self.mappings, self.mappings[1:])):
            raise ValueError("overlapping dyld cache mappings")

        image_offset, image_count = unpack_from("<II", header, 0x1c0)
        if not image_offset or not 0 < image_count <= 100_000:
            raise ValueError("invalid dyld image table")
        entries = [(addr, path_offset) for addr, _, _, path_offset, _ in
                   iter_unpack("<QQQII", self.read("", image_offset, 32 * image_count))]
        first = min(offset for _, offset in entries)
        last = min(self.main_size, max(offset for _, offset in entries) + 4096)
        paths = self.read("", first, last - first)
        self.images = {cstring(paths, offset - first, len(paths))[0]: addr for addr, offset in entries}

    def page(self, suffix, offset, size):
        reply = self.target.rpc("files.read", timeout=20, path=self.path + suffix,
                                offset=offset, limit=size, binary=True)
        data = b64decode(reply["content"], validate=True)
        total = reply["size"]
        if len(data) != max(0, min(size, total - offset)):
            raise ValueError(f"short cache read: {suffix or '(main)'} at {offset:#x}")
        with self.lock:
            self.bytes_read += len(data)
            self.requests += 1
        return data, total

    def read(self, suffix, offset, size):
        data = b"".join(self.page(suffix, offset + step, min(CHUNK, size - step))[0]
                        for step in range(0, size, CHUNK))
        if len(data) != size:
            raise ValueError(f"cache range ends outside the file: {suffix or '(main)'} at {offset:#x}")
        return data

    def header(self, suffix):
        data, total = self.page(suffix, 0, 4096)
        if data[:16].rstrip(b"\0 ").split() != [b"dyld_v1", b"arm64e"]:
            raise ValueError(f"{suffix or self.path}: expected an arm64e dyld cache file")
        offset, count = unpack_from("<II", data, 16)
        end = offset + 32 * count
        if offset < 104 or not 0 < count <= 64 or end > total:
            raise ValueError(f"{suffix}: invalid dyld cache mapping table")
        table = data[offset:end] if end <= len(data) else self.read(suffix, offset, end - offset)
        mappings = []
        for start, size, raw_offset, _, _ in iter_unpack("<QQQII", table):
            if not size or raw_offset + size > total:
                raise ValueError(f"{suffix}: invalid dyld cache mapping range")
            mappings.append((start, start + size, suffix, raw_offset))
        return data, total, mappings

    def locate(self, address, size):
        i = bisect_right(self.starts, address) - 1
        if i < 0 or address + size > self.mappings[i][1]:
            raise ValueError(f"dyld cache address range {address:#x}+{size:#x} has no mapping")
        start, end, suffix, offset = self.mappings[i]
        return suffix, offset + address - start, end - address

    def image(self, name):
        address = self.images[name]
        suffix, offset, mapped = self.locate(address, 32)
        header = self.read(suffix, offset, min(8192, mapped))
        magic, cpu, _, kind, count, length, flags, _ = unpack_from("<8I", header)
        if (magic, cpu, kind) != (0xFEEDFACF, 0x0100000C, 6):
            raise ValueError(f"{name}: not an arm64 Mach-O dylib")
        if not 0 < count <= length // 8 or length > min(mapped - 32, CHUNK):
            raise ValueError(f"{name}: invalid Mach-O load commands size")
        end = 32 + length
        commands = header[32:end]
        if end > len(header):
            commands += self.read(suffix, offset + len(header), end - len(header))
        image = read_image(commands, count, flags)
        export_offset, export_size = image.export_range
        if not export_size:
            return image, b""
        if image.linkedit is None:
            raise ValueError(f"{name}: export trie has no __LINKEDIT segment")
        vmaddr, fileoff, filesize = image.linkedit
        delta = export_offset - fileoff
        if delta < 0 or delta + export_size > filesize:
            raise ValueError(f"{name}: export trie is outside __LINKEDIT")
        suffix, offset, _ = self.locate(vmaddr + delta, export_size)
        return image, self.read(suffix, offset, export_size)


def version(value):
    return f"{value >> 16}.{(value >> 8) & 255}.{value & 255}"


def yaml_scalar(value):
    # JSON's ASCII strings use escapes supported by LLVM's YAML reader. Leave ordinary
    # mangled names unquoted to keep the link-only SDK compact.
    if re.fullmatch(r"[_$/][A-Za-z0-9_.$/+@-]*", value):
        return value
    return json.dumps(value, ensure_ascii=False)


def emit_list(key, values):
    chunks = iter(sorted(values))
    if first := list(islice(chunks, 6)):
        yield f"    {key}: [ " + ", ".join(map(yaml_scalar, first))
        while batch := list(islice(chunks, 6)):
            yield "      , " + ", ".join(map(yaml_scalar, batch))
        yield "    ]"


def stub_text(image, trie):
    lines = ["--- !tapi-tbd", "tbd-version: 4", f"targets: {TARGETS}",
             f"install-name: {yaml_scalar(image.name)}", f"current-version: {version(image.current_version)}",
             f"compatibility-version: {version(image.compatibility_version)}"]
    flags = []
    if not image.flags & 0x80:  # MH_TWOLEVEL
        flags.append("flat_namespace")
    if not image.flags & 0x02000000:  # MH_APP_EXTENSION_SAFE
        flags.append("not_app_extension_safe")
    if flags:
        lines.append(f"flags: [ {', '.join(flags)} ]")
    for key, field, names in (("reexported-libraries", "libraries", image.reexports),
                              ("allowable-clients", "clients", image.clients)):
        if names:
            lines.extend((f"{key}:", f"  - targets: {TARGETS}", *emit_list(field, names)))

    tables = defaultdict(lambda: defaultdict(set))
    for name, flags in export_symbols(trie):
        sections = tables["reexports" if flags & 8 else "exports"]
        kind = "thread-local-symbols" if flags & 3 == 1 else "weak-symbols" if flags & 4 else "symbols"
        sections[kind].add(name)
    for key in ("exports", "reexports"):
        if key not in tables:
            continue
        sections = tables[key]
        symbols = sections["symbols"]
        # One TAPI class entry synthesizes BOTH symbols. Keep a lone CLASS/METACLASS verbatim.
        for symbol in tuple(symbols):
            if symbol.startswith("_OBJC_CLASS_$_"):
                name = symbol.removeprefix("_OBJC_CLASS_$_")
                meta = "_OBJC_METACLASS_$_" + name
                if meta in symbols:
                    sections["objc-classes"].add(name)
                    symbols.difference_update((symbol, meta))
        lines.extend((f"{key}:", f"  - targets: {TARGETS}"))
        for kind, symbols in sorted(sections.items()):
            lines.extend(emit_list(kind, symbols))
    return "\n".join((*lines, "...", ""))


def stub_path(sdk, name):
    path = PurePosixPath(name)
    if (not name.startswith("/") or name.startswith("//") or ".." in path.parts or
            any(c in name for c in "\\:*?<>|\"\0")):
        raise ValueError(f"unsupported dylib install name: {name!r}")
    path = sdk.joinpath(*path.parts[1:])
    return path.with_name((path.name.removesuffix(".dylib")) + ".tbd")


def atomic_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent,
                            prefix=".stubs-", delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(text)
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def generate(args):
    target = sim.resolve(args)
    guest = target.version()
    if not re.fullmatch(r"[A-Za-z0-9]+", guest["build"]):
        raise ValueError(f"invalid guest build: {guest['build']!r}")
    root = args.cache_dir.resolve() / guest["build"]
    sdk = root / "SDK"
    manifest = root / "manifest.json"
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        cache = GuestCache(target, args.dyld_cache, pool)
        identity = {**guest, "cache_uuid": cache.uuid, "schema": SCHEMA, "targets": ["arm64-ios", "arm64e-ios"]}
        if manifest.is_file():
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            if saved["cache_uuid"] != cache.uuid:
                raise ValueError(f"{root}: cache UUID changed for the same build; choose a different --cache-dir")
            known = saved["stubs"] if saved["schema"] == SCHEMA else {}
        else:
            known = {}
        frameworks = {name for name in cache.images if name.startswith(FRAMEWORKS) and
                      PurePosixPath(name).name + ".framework" in PurePosixPath(name).parts}
        if args.framework:
            roots = {f"{FRAMEWORKS}{name}.framework/{name}" for name in args.framework}
            if missing := roots - frameworks:
                raise ValueError(f"frameworks absent from this cache: {', '.join(sorted(missing))}")
        else:
            roots = frameworks
        roots |= {LIBSYSTEM, LIBOBJC}
        images = {**cache.images, **{alias: cache.images[real] for alias, real in LINK_ALIASES.items()}}
        print(f"iOS {guest['version']} ({guest['build']}), cache {cache.uuid}; {len(roots)} root libraries", flush=True)

        def get(name):
            try:
                if name not in images:
                    raise ValueError("reexport does not exist in the guest cache")
                if name in known and stub_path(sdk, name).is_file():
                    return name, known[name], None, None
                image, data = cache.image(name if name in cache.images else LINK_ALIASES[name])
                return name, list(image.reexports), image.name, stub_text(image, data)
            except (ValueError, OSError, KeyError, StructError) as exc:
                raise ValueError(f"{name}: {exc}") from exc

        pending = roots | LINK_ALIASES.keys()
        done = set()
        written = 0
        while pending:
            for name, reexports, canonical, text in pool.map(get, sorted(pending)):
                if text is not None:
                    atomic_text(stub_path(sdk, name), text)
                    if canonical != name:
                        atomic_text(stub_path(sdk, canonical), text)
                        known[canonical] = reexports
                    written += 1
                known[name] = reexports
                done.add(name)
            pending = {dep for name in pending for dep in known[name]} - done
        atomic_text(manifest, json.dumps({**identity, "stubs": known}, indent=2, sort_keys=True) + "\n")
        print(f"{len(done)} link paths ({written} generated), {cache.bytes_read:,} raw bytes in "
              f"{cache.requests:,} range requests\n{sdk}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vm", help="running VM name, bundle path, or run directory")
    parser.add_argument("--vsock", help="vphoned socket or tcp:HOST:PORT")
    parser.add_argument("--cid", type=int)
    parser.add_argument("--cache-dir", type=Path, default=WORKSPACE / "cache/ios-stubs")
    parser.add_argument("--dyld-cache", default=CACHE, help="absolute guest path to the main cache")
    parser.add_argument("--framework", action="append", metavar="NAME",
                        help="limit root frameworks to this name (repeatable; default: all public framework paths)")
    parser.add_argument("--jobs", type=int, default=4, help="parallel guest readers (default: 4)")
    args = parser.parse_args()
    if not 1 <= args.jobs <= 16:
        parser.error("--jobs must be between 1 and 16")
    try:
        generate(args)
    except (*sim.FAILURES, StructError) as exc:
        parser.exit(1, f"error: {exc}\n")
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
