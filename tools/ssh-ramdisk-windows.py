#!/usr/bin/env python3
"""Build the SSH ramdisk on a Windows host: stage, inject, repack and verify, without WSL or an
APFS driver (the Linux flow is ssh-ramdisk-stage.sh + ssh-ramdisk-rebuild-signed.sh).

    python tools/ssh-ramdisk-windows.py stage [OUT-DIR]
    python tools/ssh-ramdisk-windows.py build LIB VM
    python tools/ssh-ramdisk-windows.py repack [STOCK.dmg] [PAYLOAD.apfs] [OUT.dmg]
    python tools/ssh-ramdisk-windows.py verify --pyfsapfs DIR

stage   downloads sshtars' ssh.tar.gz at the commit and SHA-256 ssh-ramdisk-stage.sh pins, drops
        usr/share/misc/magic.mgc and usr/trollstore/, and writes OUT-DIR.tar (default
        runs/sshramdisk/ssh-root.tar): the staging tree as a pax archive with its modes, symlinks
        and root:wheel owners, which NTFS cannot hold. OUT-DIR gets the directories and regular
        files only, for tools/ssh-ramdisk-trustcache.py. Only the stock SSHRD bootstrap is
        supported (VPHONE_SSHRD_BOOTSTRAP and VPHONE_SSHRD_BOOTSTRAP_BUILD are refused).
build   takes the stock ramdisk and trust cache named in the restore tree's BuildManifest,
        extracts the payload into runs/sshramdisk/base/apfs.img, injects the staging archive into a fresh copy
        (runs/sshramdisk/base-signed/apfs.img) with apfs-inject.exe and repacks it into
        runs/sshramdisk/out/ under the stock ramdisk's name.
repack  replaces the rdsk IM4P payload with an APFS container of the same size.
verify  checks the built ramdisk: apfsck on the payload and inside the IM4P, the IM4P shape and
        payload bytes, and an independent libfsapfs (pyfsapfs) read of every staged entry
        (type, mode, owner 0:0, size, contents, symlink target), of every stock entry left in
        place, and of the dropped paths.

--runs DIR replaces runs/sshramdisk; --tools DIR replaces .build/windows-apfs
(tools/windows-apfs/build.sh builds apfs-inject.exe and apfsck.exe there).
"""
import argparse
import hashlib
import io
import os
from pathlib import Path
import plistlib
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URL = ("https://github.com/verygenericname/sshtars/raw/"
       "9f9551a14a268148d920370635e9c1bce33bf49c/ssh.tar.gz")
SHA256 = "ddfa230acd2789c7e61ddb0d2ec3df9a6c741f2ddcab58fc1a826d278be1d74d"
# Kept in sync with the DROP list of tools/ssh-ramdisk-inject.sh and windows-apfs/apfs-inject.c.
DROP = (
    "usr/bin/img4tool",
    "usr/bin/img4",
    "usr/sbin/dietappleh13camerad",
    "usr/sbin/dietappleh16camerad",
    "usr/local/bin/wget",
    "usr/local/bin/procexp",
    "usr/standalone/firmware/S6TUUP1",
)


def die(msg):
    raise SystemExit(f"ssh-ramdisk-windows: {msg}")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ IM4P

def der_tlv(data, off):
    """(tag, value_offset, value_length, next_offset) of the DER element at off."""
    if off + 2 > len(data):
        die("truncated DER")
    tag, first = data[off], data[off + 1]
    off += 2
    if first < 0x80:
        length = first
    else:
        n = first & 0x7F
        if n == 0 or n > 8 or off + n > len(data):
            die("unsupported DER length")
        length = int.from_bytes(data[off:off + n], "big")
        off += n
    if off + length > len(data):
        die("DER element runs past the end")
    return tag, off, length, off + length


def im4p_layout(data):
    """Parse an IM4P: returns (fourcc, description, payload_offset, payload_length)."""
    tag, body, length, end = der_tlv(data, 0)
    if tag != 0x30 or end != len(data):
        die("not a DER SEQUENCE spanning the file")
    items, off = [], body
    while off < body + length:
        t, voff, vlen, off = der_tlv(data, off)
        items.append((t, voff, vlen))
    if len(items) < 4 or [t for t, _, _ in items[:4]] != [0x16, 0x16, 0x16, 0x04]:
        die("not IM4P: expected IA5String x3 and an OCTET STRING")
    name = bytes(data[items[0][1]:items[0][1] + items[0][2]])
    if name != b"IM4P":
        die(f"not IM4P: {name!r}")
    fourcc = bytes(data[items[1][1]:items[1][1] + items[1][2]]).decode("ascii")
    desc = bytes(data[items[2][1]:items[2][1] + items[2][2]]).decode("ascii", "replace")
    return fourcc, desc, items[3][1], items[3][2]


def ramdisk_payload(path):
    """(data, payload_offset, payload_length) of an uncompressed rdsk IM4P holding APFS."""
    data = open(path, "rb").read()
    fourcc, _, poff, plen = im4p_layout(data)
    if fourcc != "rdsk":
        die(f"{path}: IM4P type {fourcc!r}, expected 'rdsk'")
    if data[poff + 32:poff + 36] != b"NXSB":
        die(f"{path}: payload is not an APFS container (no NXSB at +32)")
    return data, poff, plen


def repack(stock, payload_path, out):
    data, poff, plen = ramdisk_payload(stock)
    payload = open(payload_path, "rb").read()
    if len(payload) != plen:
        die(f"payload size changed: {len(payload)} != {plen}")
    if payload[32:36] != b"NXSB":
        die(f"{payload_path} does not look like an APFS container")
    data = bytearray(data)
    data[poff:poff + plen] = payload
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out + ".part", "wb") as f:
        f.write(data)
    os.replace(out + ".part", out)
    for label, path in (("stock", stock), ("output", out)):
        digest = hashlib.sha1(open(path, "rb").read()).hexdigest()
        print(f"{label}: {path} ({os.path.getsize(path)} bytes) sha1={digest}")
    print(f"payload: {payload_path} ({plen} bytes, IM4P offset {poff}, APFS NXSB at +32)")


# ------------------------------------------------------------------ stage

def check_bootstrap_mode():
    build = os.environ.get("VPHONE_SSHRD_BOOTSTRAP_BUILD", "0")
    if build not in ("", "0") or os.environ.get("VPHONE_SSHRD_BOOTSTRAP"):
        die("only the stock SSHRD bootstrap is supported on Windows: unset VPHONE_SSHRD_BOOTSTRAP "
            "and VPHONE_SSHRD_BOOTSTRAP_BUILD")


def stage(runs, out_dir):
    check_bootstrap_mode()
    out_tar = out_dir + ".tar"
    for p in (out_dir, out_tar):
        if os.path.lexists(p):
            die(f"{p} exists; remove it to stage again")
    cache = os.path.join(runs, "ssh.tar.gz")
    os.makedirs(runs, exist_ok=True)
    if not os.path.isfile(cache):
        print("=== downloading ssh.tar.gz (SSHRD_Script's sshtars)")
        urllib.request.urlretrieve(URL, cache + ".part")
        os.replace(cache + ".part", cache)
    if sha256_file(cache) != SHA256:
        die(f"{cache}: unexpected SHA-256")

    print(f"=== unpacking into {out_tar} and {out_dir}")
    members, seen_dirs, seen_folded = [], {""}, set()
    with tarfile.open(cache, "r:gz") as src:
        for m in src:
            name = m.name
            while name.startswith("./"):
                name = name[2:]
            name = name.rstrip("/")
            if not name or name == ".":
                continue
            if name.startswith("/") or ".." in name.split("/"):
                die(f"unsafe member {m.name!r}")
            if not all(0x20 <= ord(c) <= 0x7E for c in name + m.linkname):
                die(f"member {m.name!r} is not printable ASCII")
            if name == "usr/share/misc/magic.mgc" or name == "usr/trollstore" \
                    or name.startswith("usr/trollstore/"):
                continue
            if not (m.isdir() or m.isreg() or m.issym()):
                die(f"unsupported member type {m.type!r}: {m.name}")
            # ssh-ramdisk-stage.sh extracts as a user; a umask or a dropped set[ug]id bit would
            # change modes there, but the pinned archive has none of those bits to lose.
            if not m.issym() and m.mode & 0o7022:
                die(f"{name}: mode {m.mode:o} would differ from a Linux user extraction")
            parent = name.rpartition("/")[0]
            if parent not in seen_dirs:
                die(f"{name} precedes its directory in the archive")
            # ssh-root/ lives on a case-insensitive NTFS directory; the archive keeps exact names.
            if name.lower() in seen_folded:
                die(f"{name}: differs from another member only in case")
            seen_folded.add(name.lower())
            if m.isdir():
                seen_dirs.add(name)
            data = src.extractfile(m).read() if m.isreg() else None
            members.append((m, name, data))

    tree_tmp, tar_tmp = out_dir + ".part", out_tar + ".part"
    shutil.rmtree(tree_tmp, ignore_errors=True)
    os.makedirs(tree_tmp)
    files = 0
    with tarfile.open(tar_tmp, "w", format=tarfile.PAX_FORMAT) as dst:
        for m, name, data in members:
            ti = tarfile.TarInfo(name)
            ti.type, ti.mode, ti.mtime = m.type, m.mode & 0o7777, int(m.mtime)
            ti.uid, ti.gid, ti.uname, ti.gname = 0, 0, "root", "wheel"
            ti.linkname = m.linkname if m.issym() else ""
            local = os.path.join(tree_tmp, *name.split("/"))
            if m.isdir():
                os.makedirs(local, exist_ok=True)
                dst.addfile(ti)
            elif m.isreg():
                ti.size = len(data)
                dst.addfile(ti, io.BytesIO(data))
                with open(local, "wb") as f:
                    f.write(data)
                files += 1
            else:
                dst.addfile(ti)
    os.replace(tar_tmp, out_tar)
    os.replace(tree_tmp, out_dir)
    print(f"=== {out_tar}: {len(members)} members, {files} files")


# ------------------------------------------------------------------ build

def tool(tools, name):
    path = os.path.join(tools, name)
    if not os.path.isfile(path):
        die(f"missing {path}: build it with tools/windows-apfs/build.sh in an MSYS2 CLANG64 shell")
    return path


def staged_ramdisk(runs):
    stocks = sorted(Path(runs).glob("stock-*.dmg"))
    if len(stocks) != 1:
        die(f"expected one stock ramdisk in {runs}; use a separate --runs directory per firmware")
    stock = stocks[0]
    return stock, stock.name.removeprefix("stock-")


def build(runs, tools, lib, vm):
    check_bootstrap_mode()
    # The packaged Python does not add the script directory to its import path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from windows_vm import restore_tree

    restore_mode = __import__("restore-tree-mode")
    tree = restore_tree(Path(lib) / vm).resolve()
    with (tree / "BuildManifest.plist").open("rb") as f:
        manifest = plistlib.load(f)
    ramdisk = restore_mode.tree_file(tree, restore_mode.component_path(manifest, "RestoreRamDisk"))
    trustcache = restore_mode.tree_file(tree, restore_mode.component_path(manifest, "RestoreTrustCache"))
    stock = Path(runs) / ("stock-" + ramdisk.name)
    if any(path != stock for path in Path(runs).glob("stock-*.dmg")):
        die(f"{runs} contains another stock ramdisk; use a separate --runs directory for {ramdisk.name}")
    base = os.path.join(runs, "base", "apfs.img")
    stage_tar = os.path.join(runs, "ssh-root.tar")
    work = os.path.join(runs, "base-signed")
    payload = os.path.join(work, "apfs.img")
    out = os.path.join(runs, "out", ramdisk.name)
    inject = tool(tools, "apfs-inject.exe")

    if not os.path.isfile(stock):
        if ramdisk.with_name(ramdisk.name + ".full-restore").exists():
            die("tree is in ssh mode; switch it back to full first")
        os.makedirs(runs, exist_ok=True)
        shutil.copyfile(trustcache, stock.with_name(stock.name + ".trustcache"))
        shutil.copyfile(ramdisk, stock)
    if not os.path.isfile(base):
        data, poff, plen = ramdisk_payload(stock)
        os.makedirs(os.path.dirname(base), exist_ok=True)
        with open(base + ".part", "wb") as f:
            f.write(data[poff:poff + plen])
        os.replace(base + ".part", base)
        print(f"=== {base}: APFS container at IM4P offset {poff}, {plen} bytes")
    if not os.path.isfile(stage_tar):
        die(f"missing {stage_tar} (python tools/ssh-ramdisk-windows.py stage)")

    print("=== fresh APFS copy (stock base is left untouched)")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    shutil.copyfile(base, payload)

    print("=== inject the staging archive")
    subprocess.run([inject, payload, stage_tar], check=True)

    print("=== repack into the stock rdsk IM4P wrapper")
    repack(stock, payload, out)
    print(f"=== built {out}; switch the restore tree to it with tools/restore-tree-mode.py LIB VM ssh")


# ------------------------------------------------------------------ verify

class OffsetFile(io.RawIOBase):
    """Read-only window [offset, offset+size) of a file, for pyfsapfs."""

    def __init__(self, path, offset, size):
        self.f, self.off, self.size, self.pos = open(path, "rb"), offset, size, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def seek(self, pos, whence=0):
        self.pos = pos if whence == 0 else self.pos + pos if whence == 1 else self.size + pos
        return self.pos

    def tell(self):
        return self.pos

    def get_size(self):
        return self.size

    def read(self, n=-1):
        n = self.size - self.pos if n is None or n < 0 else min(n, self.size - self.pos)
        if n <= 0:
            return b""
        self.f.seek(self.off + self.pos)
        b = self.f.read(n)
        self.pos += len(b)
        return b


def open_volume(pyfsapfs, path, offset, size):
    c = pyfsapfs.container()
    c.open_file_object(OffsetFile(path, offset, size))
    if c.number_of_volumes < 1:
        die(f"{path}: no APFS volume")
    return c, c.get_volume(0)


def read_entry(e):
    out, left = [], e.size
    e.seek_offset(0)
    while left > 0:
        b = e.read_buffer(min(left, 1 << 20))
        if not b:
            break
        out.append(b)
        left -= len(b)
    return b"".join(out)


def walk(vol):
    """{path: entry} of every entry below the root, by an independent reader."""
    out = {}

    def rec(entry, prefix):
        for i in range(entry.number_of_sub_file_entries):
            sub = entry.get_sub_file_entry(i)
            p = prefix + sub.name
            out[p] = sub
            if stat.S_ISDIR(sub.file_mode):
                rec(sub, p + "/")
    root = vol.get_root_directory()
    out[""] = root
    rec(root, "")
    return out


def describe(e, content):
    m = e.file_mode
    d = {"type": stat.S_IFMT(m), "mode": m & 0o7777}
    if stat.S_ISLNK(m):
        d["target"] = e.symbolic_link_target
    elif stat.S_ISREG(m) and content:
        d["size"] = e.size
        d["sha256"] = hashlib.sha256(read_entry(e)).hexdigest()
    return d


def verify(runs, tools, pyfsapfs_dir):
    stock, name = staged_ramdisk(runs)
    payload = os.path.join(runs, "base-signed", "apfs.img")
    out = os.path.join(runs, "out", name)
    stage_tar = os.path.join(runs, "ssh-root.tar")
    stage_dir = os.path.join(runs, "ssh-root")
    apfsck = tool(tools, "apfsck.exe")
    errors = []

    def check(ok, msg):
        if not ok:
            errors.append(msg)
            print("FAIL", msg)

    print("=== IM4P")
    data, poff, plen = ramdisk_payload(out)
    sdata, spoff, splen = ramdisk_payload(stock)
    fourcc, desc, _, _ = im4p_layout(data)
    pbytes = open(payload, "rb").read()
    print(f"{out}: IM4P {fourcc!r} desc {desc!r}, payload at {poff}, {plen} bytes")
    check(fourcc == "rdsk", "IM4P type is not rdsk")
    check((poff, plen) == (spoff, splen) and data[:poff] == sdata[:spoff]
          and data[poff + plen:] == sdata[spoff + splen:], "IM4P wrapper differs from the stock one")
    check(data[poff:poff + plen] == pbytes, "IM4P payload differs from the modified container")
    check(data[poff:poff + plen] != sdata[spoff:spoff + splen], "IM4P payload is still the stock one")
    print(f"payload sha256 {hashlib.sha256(pbytes).hexdigest()}")
    del data, sdata, pbytes

    print("=== apfsck -c -w")
    for args in ([payload], ["--offset", str(poff), out]):
        r = subprocess.run([apfsck, "-c", "-w", *args], capture_output=True, text=True)
        print(f"apfsck -c -w {' '.join(args)}: exit {r.returncode}{(': ' + (r.stdout + r.stderr).strip()) if r.returncode else ''}")
        check(r.returncode == 0, f"apfsck reported problems in {args[-1]}")
    for path, off in ((stock, spoff), (out, poff)):
        r = subprocess.run([apfsck, "-u", "--offset", str(off), path], capture_output=True, text=True)
        print(f"apfsck -u {os.path.basename(path)} (informational): exit {r.returncode} "
              f"{(r.stdout + r.stderr).strip()}")

    print("=== independent read (libfsapfs)")
    sys.path.insert(0, pyfsapfs_dir)
    import pyfsapfs  # noqa: E402
    print(f"pyfsapfs {pyfsapfs.get_version()}")
    _, new_vol = open_volume(pyfsapfs, out, poff, plen)
    _, old_vol = open_volume(pyfsapfs, stock, spoff, splen)
    new, old = walk(new_vol), walk(old_vol)
    print(f"volume {new_vol.name!r}: {len(old)} entries before, {len(new)} after")

    def dropped(p):
        return any(p == d or p.startswith(d + "/") for d in DROP)

    staged = {}
    with tarfile.open(stage_tar) as t:
        for m in t:
            staged[m.name] = (m, t.extractfile(m).read() if m.isreg() else None)
    for path in DROP:
        check(path not in new, f"/{path} was not dropped")
    print(f"dropped paths absent: {len(DROP)}; staged entries re-dropped: "
          f"{sum(1 for p in staged if dropped(p))}")
    for path, e in new.items():
        check((e.owner_identifier, e.group_identifier) == (0, 0),
              f"/{path}: owner {e.owner_identifier}:{e.group_identifier}")
    n_files = n_links = n_dirs = 0
    for name, (m, content) in staged.items():
        if dropped(name):
            continue
        e = new.get(name)
        if e is None:
            check(False, f"/{name}: missing")
            continue
        mode = e.file_mode
        if m.isdir():
            check(stat.S_ISDIR(mode), f"/{name}: not a directory")
            old_e = old.get(name)
            want = (old_e.file_mode & 0o7777) if old_e is not None and stat.S_ISDIR(old_e.file_mode) else m.mode
            check(mode & 0o7777 == want, f"/{name}: directory mode {mode & 0o7777:o} != {want:o}")
            n_dirs += 1
        elif m.issym():
            check(stat.S_ISLNK(mode) and e.symbolic_link_target == m.linkname,
                  f"/{name}: symlink {e.symbolic_link_target!r} != {m.linkname!r}")
            n_links += 1
        else:
            got = read_entry(e) if stat.S_ISREG(mode) else None
            check(stat.S_ISREG(mode) and mode & 0o7777 == m.mode, f"/{name}: mode {mode:o} != {m.mode:o}")
            check(e.size == len(content) and got == content, f"/{name}: contents differ from the archive")
            local = os.path.join(stage_dir, *name.split("/"))
            if os.path.isfile(local):
                check(open(local, "rb").read() == content, f"{local}: differs from the archive")
            n_files += 1
    print(f"staged entries checked: {n_files} files, {n_links} symlinks, {n_dirs} directories")

    kept = 0
    for path, e in old.items():
        if path in staged or not path or dropped(path):
            continue
        n = new.get(path)
        if n is None:
            check(False, f"/{path}: stock entry lost")
            continue
        check(describe(n, True) == describe(e, True), f"/{path}: stock entry changed")
        kept += 1
    extra = sorted(set(new) - set(old) - set(staged))
    check(not extra, f"unexpected new entries: {extra[:10]}")
    print(f"stock entries kept unchanged: {kept}; replaced by staged entries: "
          f"{sum(1 for p in staged if p in old)}; dropped: {sum(1 for p in old if dropped(p))}")
    if errors:
        die(f"verification failed: {len(errors)} problems")
    print("=== verified")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", default=os.path.join(ROOT, "runs", "sshramdisk"))
    ap.add_argument("--tools", default=os.environ.get("VPHONE_WINAPFS_BUILD",
                                                      os.path.join(ROOT, ".build", "windows-apfs")))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("stage")
    s.add_argument("out_dir", nargs="?")
    b = sub.add_parser("build")
    b.add_argument("lib")
    b.add_argument("vm")
    r = sub.add_parser("repack")
    r.add_argument("stock", nargs="?")
    r.add_argument("payload", nargs="?")
    r.add_argument("out", nargs="?")
    v = sub.add_parser("verify")
    v.add_argument("--pyfsapfs", required=True, help="directory holding the pyfsapfs extension module")
    a = ap.parse_args()
    runs = os.path.abspath(a.runs)
    if a.cmd == "stage":
        stage(runs, os.path.abspath(a.out_dir or os.path.join(runs, "ssh-root")))
    elif a.cmd == "build":
        build(runs, a.tools, a.lib, a.vm)
    elif a.cmd == "repack":
        stock = Path(a.stock) if a.stock else staged_ramdisk(runs)[0]
        repack(stock, a.payload or os.path.join(runs, "base", "apfs.img"),
               a.out or os.path.join(runs, "out", stock.name.removeprefix("stock-")))
    else:
        verify(runs, a.tools, a.pyfsapfs)


if __name__ == "__main__":
    main()
