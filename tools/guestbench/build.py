#!/usr/bin/env python3
"""build.py [--llvm-bin DIR] [--sdk DIR]: build guestbench for the iOS guest on Windows (or anywhere).

build-nosdk.sh's build without a POSIX shell: clang and ld64.lld (default: the workspace's MSYS2
CLANG64 LLVM, as examples/windows-objc-app/build.py uses) compile guestbench.c against nosdk/prelude.h
and link it against the nosdk/*.tbd stubs; ld64.lld signs it ad hoc (-adhoc_codesign), which is all
the guest asks of a binary run as root. With --sdk (an iPhoneOS.sdk directory, e.g. the staged
D:/vphone-windows/cache/apple27/iPhoneOS.sdk) it compiles against the SDK's headers and links against
its libSystem and CoreFoundation instead, like build.sh. Writes tools/guestbench/guestbench.
"""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parents[2]
NOSDK = HERE / "nosdk"


def run(*args):
    command = [str(arg) for arg in args]
    print(subprocess.list2cmdline(command), flush=True)
    subprocess.run(command, check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--llvm-bin", type=Path, default=WORKSPACE / "toolchain/msys64/clang64/bin",
                    help="directory with clang and ld64.lld")
    ap.add_argument("--sdk", type=Path, help="an iPhoneOS.sdk to build against instead of the nosdk stubs")
    ap.add_argument("-o", "--output", type=Path, default=HERE / "guestbench")
    a = ap.parse_args()
    exe = ".exe" if sys.platform == "win32" else ""
    clang, ld = a.llvm_bin / f"clang{exe}", a.llvm_bin / f"ld64.lld{exe}"
    # scratch beside the output (in the workspace), not in the user's %TEMP%
    with tempfile.TemporaryDirectory(dir=a.output.resolve().parent) as scratch:
        obj = Path(scratch) / "guestbench.o"
        cflags = ["--target=arm64-apple-ios16.0", "-O2"]
        if a.sdk:
            run(clang, *cflags, "-isysroot", a.sdk, "-c", "-o", obj, HERE / "guestbench.c")
            libs = ["-syslibroot", a.sdk, "-lSystem", "-framework", "CoreFoundation"]
        else:
            # build-nosdk.sh: the prelude stands in for the SDK headers the #includes name
            source = Path(scratch) / "guestbench.c"
            text = (HERE / "guestbench.c").read_text(encoding="utf-8")
            source.write_text("".join(l for l in text.splitlines(True) if not l.startswith("#include")),
                              encoding="utf-8")
            run(clang, *cflags, "-nostdinc", "-ffreestanding", "-fno-builtin-printf",
                "-include", NOSDK / "prelude.h", "-c", "-o", obj, source)
            libs = [NOSDK / "libSystem.tbd", NOSDK / "CoreFoundation.tbd"]
        run(ld, "-arch", "arm64", "-platform_version", "ios", "16.0", "26.0", "-adhoc_codesign",
            "-o", a.output, obj, *libs)
    print(f"built {a.output}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"error: {exc}")
