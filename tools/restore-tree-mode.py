#!/usr/bin/env python3
"""Switch a VM's restore tree between full restore and the SSH ramdisk."""

import argparse
import filecmp
import hashlib
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys

# The embedded Windows Python ignores the script directory on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from windows_vm import python_tool, restore_tree
from warwin_paths import SCRIPTS as REPO, WORKSPACE

RAMDISK = REPO / "runs/sshramdisk"
DEFAULT_VC = [sys.executable, "-B", WORKSPACE / "toolchain/run-swift.py",
              WORKSPACE / "build/swiftpm/out/Products/Debug-windows-x86_64/vphone-cli.exe"]
TAGS = {
    "RestoreKernelCache": b"rkrn",
    "RestoreRamDisk": b"rdsk",
    "RestoreTrustCache": b"rtsc",
    "Ap,RestoreTrustedExecutionMonitor": b"rtrx",
}


def command_prefix(value):
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        split = ctypes.windll.shell32.CommandLineToArgvW
        split.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
        split.restype = ctypes.POINTER(wintypes.LPWSTR)
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = (ctypes.c_void_p,)
        free.restype = ctypes.c_void_p
        count = ctypes.c_int()
        argv = split("vc " + value, ctypes.byref(count))
        if not argv:
            raise ctypes.WinError()
        try:
            result = argv[1:count.value]
        finally:
            free(argv)
    else:
        result = shlex.split(value)
    if not result or not result[0]:
        raise ValueError("--vc requires a non-empty command prefix")
    return result


def component_path(manifest, key):
    for identity in manifest["BuildIdentities"]:
        component = identity["Manifest"].get(key)
        if component and (path := component.get("Info", {}).get("Path")):
            return path
    raise ValueError(f"BuildManifest.plist has no path for {key}")


def tree_file(tree, relative):
    path = Path(relative)
    if path.anchor or not (tree / path).resolve().is_relative_to(tree):
        raise ValueError(f"component path is not inside the restore tree: {relative}")
    return tree / path


def retyped_digest(path, tag):
    # idevicerestore changes the type field of these IM4Ps on the wire.
    with path.open("rb") as source:
        header = source.read(44)
        index = header.find(b"\x16\x04IM4P", 0, 32)
        start = index + 8
        if index < 0 or header[index + 6:start] != b"\x16\x04" or len(header) < start + 4:
            raise ValueError(f"{path}: not an IM4P")
        digest = hashlib.sha384(header[:start] + tag + header[start + 4:])
        while data := source.read(1024 * 1024):
            digest.update(data)
    return digest.digest()


def refresh_manifest(manifest_file, tree):
    with manifest_file.open("rb") as source:
        manifest = plistlib.load(source)
    kernel = component_path(manifest, "KernelCache")
    print(f"=== restore kernel -> {kernel} (research)", flush=True)
    digests = {}
    for identity in manifest["BuildIdentities"]:
        components = identity["Manifest"]
        if "RestoreKernelCache" in components:
            components["RestoreKernelCache"]["Info"]["Path"] = kernel
        for key, tag in TAGS.items():
            component = components.get(key)
            if component and "Digest" in component and (path := component.get("Info", {}).get("Path")):
                lookup = key, path
                if lookup not in digests:
                    digests[lookup] = retyped_digest(tree_file(tree, path), tag)
                    print(f"  {key}: {path}")
                component["Digest"] = digests[lookup]
    temporary = manifest_file.with_suffix(".ssh-mode.tmp")
    with temporary.open("wb") as output:
        plistlib.dump(manifest, output, fmt=plistlib.FMT_XML)
    temporary.replace(manifest_file)


def switch_mode(args):
    library = args.library.resolve(strict=True)
    tree = restore_tree(library / args.vm).resolve()
    manifest_file = tree / "BuildManifest.plist"
    with manifest_file.open("rb") as source:
        manifest = plistlib.load(source)
    components = [tree_file(tree, component_path(manifest, key)) for key in TAGS if key != "RestoreKernelCache"]
    ramdisk, trustcache, txm = components
    files = [manifest_file, *components]
    backups = [path.with_name(path.name + ".full-restore") for path in files]
    if args.mode == "full":
        for backup in backups:
            if not backup.is_file():
                raise ValueError(f"no {backup}: tree is already in full mode?")
        for backup, path in zip(backups, files):
            backup.replace(path)
    else:
        image = args.sshrd.resolve(strict=True)
        stock_rtsc = args.stock_rtsc.resolve(strict=True)
        ssh_root = args.sshroot.resolve(strict=True)
        if not (ssh_root / "usr/local/bin/dropbear").is_file():
            raise ValueError(f"missing Dropbear in {ssh_root}; stage/build ssh-ramdisk-windows.py first")
        vc = DEFAULT_VC if args.vc is None else command_prefix(args.vc)
        for path, backup in zip(files, backups):
            if not backup.exists():
                shutil.copy2(path, backup)
        print(f"=== SSH ramdisk -> {ramdisk.relative_to(tree)}", flush=True)
        shutil.copyfile(image, ramdisk)
        print(f"=== trust cache -> {trustcache.relative_to(tree)}", flush=True)
        subprocess.run(python_tool("ssh-ramdisk-trustcache.py", stock_rtsc, ssh_root, trustcache), check=True)
        print("=== TXM selector-24 pre-check -> PASS", flush=True)
        shutil.copyfile(backups[-1], txm)
        patch = subprocess.run([*vc, "fw", "patch", "-l", library, args.vm, "--restore-txm-precheck"], cwd=REPO)
        if patch.returncode:
            if filecmp.cmp(txm, backups[-1], shallow=False):
                raise RuntimeError(f"fw patch exited {patch.returncode}; TXM was not patched")
            print("(fw patch failed after changing TXM; refreshing manifest digests)", flush=True)
        refresh_manifest(manifest_file, tree)
    print(f"=== {tree} is in {args.mode} mode")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    parser.add_argument("vm")
    parser.add_argument("mode", choices=("ssh", "full"))
    parser.add_argument("--vc", default=os.environ.get("VC"), help="quoted vphone-cli command prefix")
    parser.add_argument("--sshrd", type=Path, default=os.environ.get("SSHRD") or RAMDISK / "out/094-39914-031.dmg")
    parser.add_argument("--sshroot", type=Path, default=os.environ.get("SSHROOT") or RAMDISK / "ssh-root")
    parser.add_argument("--stock-rtsc", type=Path,
                        default=os.environ.get("STOCK_RTSC") or RAMDISK / "stock-094-39914-031.dmg.trustcache")
    try:
        switch_mode(parser.parse_args())
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"error: {exc}\n")


if __name__ == "__main__":
    main()
