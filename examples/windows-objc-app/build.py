#!/usr/bin/env python3
"""Compile the UIKit sample with LLVM and a generated link-only iOS SDK."""

import argparse
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

SOURCE = Path(__file__).resolve().parent
WORKSPACE = SOURCE.parents[2]


def run(*args):
    command = [str(arg) for arg in args]
    print(subprocess.list2cmdline(command), flush=True)
    subprocess.run(command, check=True)


def add_file(archive, name, data, permissions):
    entry = ZipInfo(name)
    entry.create_system = 3
    entry.external_attr = (stat.S_IFREG | permissions) << 16
    archive.writestr(entry, data, compress_type=ZIP_DEFLATED)


def build(sdk, llvm, output):
    missing = [p for p in ("usr/lib/libSystem.tbd", "usr/lib/libobjc.tbd",
               "System/Library/Frameworks/Foundation.framework/Foundation.tbd",
               "System/Library/Frameworks/UIKit.framework/UIKit.tbd") if not (sdk / p).is_file()]
    if missing:
        raise ValueError(f"{sdk} is missing {', '.join(missing)}; run tools/ios-stubs/generate.py first")
    guest = json.loads((sdk.parent / "manifest.json").read_text(encoding="utf-8"))
    info = plistlib.loads((SOURCE / "Info.plist").read_bytes())
    executable, minimum = info["CFBundleExecutable"], info["MinimumOSVersion"]
    suffix = ".exe" if os.name == "nt" else ""
    output.mkdir(parents=True, exist_ok=True)
    ipa = output / f"{executable}.ipa"
    with TemporaryDirectory(dir=output) as scratch:
        obj = Path(scratch) / "main.o"
        binary = Path(scratch) / executable
        run(llvm / f"clang{suffix}", f"--target=arm64-apple-ios{minimum}", "-fobjc-arc",
            "-nostdinc", "-O2", "-Wall", "-Wextra", "-Werror", "-c", SOURCE / "main.m", "-o", obj)
        run(llvm / f"ld64.lld{suffix}", "-arch", "arm64", "-platform_version", "ios", minimum, guest["version"],
            "-syslibroot", sdk, "-F", sdk / "System/Library/Frameworks", "-L", sdk / "usr/lib",
            "-e", "_main", "-adhoc_codesign", "-no_fixup_chains", "-o", binary, obj,
            "-framework", "UIKit", "-framework", "Foundation", "-lobjc", "-lSystem")
        bundle = f"Payload/{executable}.app"
        with ZipFile(ipa, "w") as archive:
            add_file(archive, f"{bundle}/{executable}", binary.read_bytes(), 0o755)
            add_file(archive, f"{bundle}/Info.plist", plistlib.dumps(info), 0o644)
            add_file(archive, f"{bundle}/PkgInfo", b"APPL????", 0o644)
    return ipa


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk", type=Path, required=True, help="generated cache build's SDK directory")
    parser.add_argument("--llvm-bin", type=Path, default=WORKSPACE / "toolchain/msys64/clang64/bin")
    parser.add_argument("--output-dir", type=Path, default=WORKSPACE / "build/windows-objc-app")
    args = parser.parse_args()
    try:
        print(build(args.sdk.resolve(), args.llvm_bin.resolve(), args.output_dir.resolve()))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, plistlib.InvalidFileException) as exc:
        parser.exit(1, f"error: {exc}\n")


if __name__ == "__main__":
    main()
