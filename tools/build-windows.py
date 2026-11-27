#!/usr/bin/env python3
"""build-windows.py [rvg|qemu|all] [-j N] [--tree DIR] [--out DIR]: build Warwin's native parts.

rvg   reims-vgpu-c (with metal2vulkan) in release, into OUT/reims-vgpu, and the pkg-config file
      QEMU's configure reads (OUT/pkgconfig).
qemu  QEMU (vresearch101, apple-gfx on reims-vgpu) in OUT/qemu-pvg, configured on first use. A
      reims_vgpu.h change reconfigures it, as build.sh does on Linux.
all   both, in that order (the default).

--tree is the folder holding the qemu, reims-vgpu and metal2vulkan sources side by side (default:
this checkout; a work tree with the same three folders builds an experiment without touching the
main build). --out defaults to WORKSPACE/build. WORKSPACE is the folder that holds this checkout
(`dev/`); its `toolchain/` provides MSYS2 CLANG64 and the pinned Rust nightly. Builds run at idle
priority with 4 jobs by default, so a running VM and the desktop stay responsive.
"""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]
WORKSPACE = REPO.parent
TOOLCHAIN = WORKSPACE / "toolchain"
CLANG64 = TOOLCHAIN / "msys64/clang64/bin"
BASH = TOOLCHAIN / "msys64/usr/bin/bash.exe"
RUST_TOOLCHAIN = "nightly-2026-11-03-x86_64-pc-windows-gnullvm"
PRIORITY = {"idle": subprocess.IDLE_PRIORITY_CLASS, "below": subprocess.BELOW_NORMAL_PRIORITY_CLASS,
            "normal": subprocess.NORMAL_PRIORITY_CLASS}
CONFIGURE = ["--cc=clang", "--cxx=clang++", "--target-list=aarch64-softmmu", "--enable-pvg",
             "--disable-guest-agent", "--disable-werror", "--disable-qom-cast-debug", "--enable-nettle",
             "--enable-slirp", "--enable-zstd", "--enable-lzfse", "--enable-png"]
# A shell left over from another checkout may still export these for its own paths.
STALE = ("RUSTC", "CARGO", "RUSTDOC", "RUSTC_WRAPPER", "CARGO_HOME", "CARGO_TARGET_DIR")


def msys(path):
    """D:/a/b -> /d/a/b for MSYS2 bash."""
    p = Path(path).resolve().as_posix()
    return f"/{p[0].lower()}{p[2:]}" if p[1] == ":" else p


def base_env():
    """os.environ without stale tool overrides, temp dirs in WORKSPACE/tmp, and only existing PATH
    entries (a moved workspace leaves dead ones that tools such as make still trip over)."""
    env = {k: v for k, v in os.environ.items() if k not in STALE}
    tmp = WORKSPACE / "tmp"
    tmp.mkdir(exist_ok=True)
    env.update(TMP=str(tmp), TEMP=str(tmp), TMPDIR=str(tmp))
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p and Path(p).is_dir())
    return env


def run(argv, *, env, cwd, priority):
    print("+", " ".join(str(a) for a in argv), flush=True)
    subprocess.run(argv, env=env, cwd=cwd, check=True, creationflags=PRIORITY[priority])


def header(tree):
    return tree / "reims-vgpu/crates/reims-vgpu-c/include/reims_vgpu.h"


def rvg(tree, out, jobs, priority):
    rust = TOOLCHAIN / "rustup/toolchains" / RUST_TOOLCHAIN / "bin"
    env = base_env()
    env.update(RUSTUP_HOME=str(TOOLCHAIN / "rustup"), RUSTUP_TOOLCHAIN=RUST_TOOLCHAIN,
               CARGO_HOME=str(TOOLCHAIN / "cargo-home"), CARGO_TARGET_DIR=str(out / "reims-vgpu"))
    env["PATH"] = os.pathsep.join((str(rust), str(CLANG64), env.get("PATH", "")))
    run([rust / "cargo.exe", "build", "--profile", "release", "-p", "reims-vgpu-c", "--lib", "-j", str(jobs)],
        env=env, cwd=tree / "reims-vgpu", priority=priority)
    (out / "pkgconfig").mkdir(parents=True, exist_ok=True)
    (out / "pkgconfig/reims-vgpu.pc").write_text(
        f"libdir={(out / 'reims-vgpu/release').as_posix()}\n"
        f"includedir={header(tree).parent.as_posix()}\n\n"
        "Name: reims-vgpu\nDescription: Native Windows Vulkan renderer for QEMU apple-gfx\n"
        "Version: 0.1.0\nLibs: -L${libdir} -lreims_vgpu_c\n"
        "Libs.private: -lm -lkernel32 -luser32 -lgdi32 -lwinmm -limm32 -lole32 -loleaut32 -lversion "
        "-luuid -ladvapi32 -lsetupapi -lshell32 -lntdll -luserenv -lws2_32 -ldbghelp -lsynchronization\n"
        "Cflags: -I${includedir}\n", encoding="ascii")


def qemu(tree, out, jobs, priority):
    build = out / "qemu-pvg"
    env = dict(base_env(), MSYSTEM="CLANG64", CHERE_INVOKING="1", PKG_CONFIG_PATH=msys(out / "pkgconfig"))
    stamp = build / ".reims-header-sum"
    digest = hashlib.sha256(header(tree).read_bytes()).hexdigest()
    if (build / "build.ninja").is_file() and stamp.is_file() and stamp.read_text().strip() != digest:
        print("reims_vgpu.h changed: configuring QEMU afresh", flush=True)
        shutil.rmtree(build)
    if not (build / "build.ninja").is_file():
        build.mkdir(parents=True, exist_ok=True)
        run([BASH, "-lc", " ".join([msys(tree / "qemu/configure"), *CONFIGURE])], env=env, cwd=build,
            priority=priority)
        stamp.write_text(digest + "\n")
    # QEMU links reims-vgpu statically and ninja may miss a new archive: always relink.
    (build / "qemu-system-aarch64.exe").unlink(missing_ok=True)
    run([BASH, "-lc", f"ninja -j {jobs} -C {msys(build)} qemu-system-aarch64.exe"], env=env, cwd=build,
        priority=priority)
    return build / "qemu-system-aarch64.exe"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("what", nargs="?", default="all", choices=("rvg", "qemu", "all"))
    parser.add_argument("-j", "--jobs", type=int, default=4)
    parser.add_argument("--priority", choices=PRIORITY, default="idle")
    parser.add_argument("--tree", type=Path, default=REPO, help="folder with qemu/, reims-vgpu/, metal2vulkan/")
    parser.add_argument("--out", type=Path, default=WORKSPACE / "build", help="build output root")
    options = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Windows only; on Linux use build.sh")
    tree, out = options.tree.resolve(), options.out.resolve()
    try:
        if options.what in ("rvg", "all"):
            rvg(tree, out, options.jobs, options.priority)
        if options.what in ("qemu", "all"):
            print(f"done: {qemu(tree, out, options.jobs, options.priority)}")
    except subprocess.CalledProcessError as error:
        sys.exit(f"build failed: {error}")


if __name__ == "__main__":
    main()
