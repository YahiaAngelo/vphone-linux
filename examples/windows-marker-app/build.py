#!/usr/bin/env python3
"""Build the marker IPA with Python and LLVM, without an Apple SDK."""

import argparse
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

SOURCE = Path(__file__).resolve().parent
WORKSPACE = SOURCE.parents[2]


def run(*args):
    command = [str(arg) for arg in args]
    print(subprocess.list2cmdline(command), flush=True)
    subprocess.run(command, check=True)


def add_file(archive, name, data, permissions):
    entry = ZipInfo(name)
    entry.create_system = 3  # Store Unix permissions even on a Windows host.
    entry.external_attr = (stat.S_IFREG | permissions) << 16
    archive.writestr(entry, data, compress_type=ZIP_DEFLATED)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--llvm-bin", type=Path,
                        default=WORKSPACE / "toolchain/msys64/clang64/bin")
    parser.add_argument("--output-dir", type=Path, default=WORKSPACE / "build/test-ipa")
    args = parser.parse_args()

    suffix = ".exe" if os.name == "nt" else ""
    llvm = args.llvm_bin.resolve()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    plist_bytes = (SOURCE / "Info.plist").read_bytes()
    name = plistlib.loads(plist_bytes)["CFBundleExecutable"]
    binary = output / name
    with tempfile.TemporaryDirectory(dir=output) as work:
        obj = Path(work) / "main.o"
        run(llvm / f"clang{suffix}", "--target=arm64-apple-ios17.0", "-std=c17",
            "-ffreestanding", "-nostdinc", "-O2", "-Wall", "-Wextra", "-Werror",
            "-c", SOURCE / "main.c", "-o", obj)
        stubs = SOURCE / "stubs"
        run(llvm / f"ld64.lld{suffix}", "-arch", "arm64", "-platform_version", "ios", "17.0", "26.0",
            "-e", "_main", "-adhoc_codesign", "-no_fixup_chains", "-o", binary, obj,
            *(stubs / f"{lib}.tbd" for lib in ("libSystem", "libobjc", "Foundation", "UIKit")))

    ipa = output / f"{name}.ipa"
    bundle = f"Payload/{name}.app"
    with ZipFile(ipa, "w") as archive:
        add_file(archive, f"{bundle}/{name}", binary.read_bytes(), 0o755)
        add_file(archive, f"{bundle}/Info.plist", plist_bytes, 0o644)
        add_file(archive, f"{bundle}/PkgInfo", b"APPL????", 0o644)
    print(ipa)


if __name__ == "__main__":
    main()
