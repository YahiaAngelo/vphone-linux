#!/usr/bin/env python3
"""package-app.py [--app DIR] [--qemu EXE] [--no-build]: assemble the Warwin user folder.

    D:\\warwin\\Warwin\\
      Warwin.exe              the launcher (app/, built here with the workspace's Rust)
      runtime\\qemu\\           qemu-system-aarch64.exe (llvm-strip'ed) and exactly the CLANG64 DLLs
                              it loads, found by walking the PE import tables
      runtime\\python\\         the embedded Python from toolchain\\python-3.14.10, minus unused parts
      runtime\\warwin\\         setup\\warwin.py and the setup\\lib and tools\\ scripts it reaches
      phones\\ screenshots\\ logs\\   the user's data; never touched here

Idempotent: unchanged files are not rewritten, and files this script no longer places are removed
from runtime\\qemu, runtime\\python and runtime\\warwin (only there). QEMU must not be running from
the folder being replaced.
"""
import argparse
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
WORKSPACE = REPO.parent
TOOLCHAIN = WORKSPACE / "toolchain"
CLANG64 = TOOLCHAIN / "msys64/clang64/bin"
PYTHON = TOOLCHAIN / "python-3.14.10"
QEMU = WORKSPACE / "build/qemu-pvg/qemu-system-aarch64.exe"
APP_BUILD = WORKSPACE / "build/app"
# Embedded-Python parts the scripts never load (debugger attach, sqlite, sounds, GUI interpreter).
PYTHON_SKIP = {"python.cat", "pythonw.exe", "_remote_debugging.pyd", "_sqlite3.pyd", "sqlite3.dll", "winsound.pyd"}
# What the runtime runs: the launcher's entry points and the scripts they start by name.
ENTRY = ["setup/warwin.py", "tools/warwin-sim.py", "tools/windows_vm.py", "tools/warwin_paths.py"]


def build_windows():
    spec = spec_from_file_location("build_windows", TOOLS / "build-windows.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_app():
    """cargo build --release of app/ into build/app, with build-windows.py's clean environment."""
    bw = build_windows()
    rust = TOOLCHAIN / "rustup/toolchains" / bw.RUST_TOOLCHAIN / "bin"
    env = bw.base_env()
    env.update(RUSTUP_HOME=str(TOOLCHAIN / "rustup"), RUSTUP_TOOLCHAIN=bw.RUST_TOOLCHAIN,
               CARGO_HOME=str(TOOLCHAIN / "cargo-home"), CARGO_TARGET_DIR=str(APP_BUILD))
    env["PATH"] = os.pathsep.join((str(rust), str(CLANG64), env.get("PATH", "")))
    bw.run([rust / "cargo.exe", "build", "--release", "-j", "4"], env=env, cwd=REPO / "app", priority="idle")
    return APP_BUILD / "release/Warwin.exe"


def same(src, dst):
    try:
        a, b = src.stat(), dst.stat()
    except FileNotFoundError:
        return False
    return a.st_size == b.st_size and a.st_mtime_ns == b.st_mtime_ns


def place(src, dst, placed):
    """Copies src to dst unless an identical copy (size and time) is there."""
    placed.add(dst)
    if not same(src, dst):
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".new")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
        print(f"  {dst}")


def prune(root, placed):
    """Removes what is under root but not in placed, then empty folders."""
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_file() and path not in placed:
            path.unlink()
            print(f"  removed {path}")
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()


def imports(exe):
    out = subprocess.run([CLANG64 / "llvm-objdump.exe", "-p", exe], capture_output=True, text=True, check=True).stdout
    return re.findall(r"DLL Name: (\S+)", out)


def dll_closure(exe):
    """The CLANG64 DLLs exe loads, directly or through each other (system DLLs are not there)."""
    available = {p.name.lower(): p for p in CLANG64.glob("*.dll")}
    found, queue = {}, [exe]
    while queue:
        for name in imports(queue.pop()):
            path = available.get(name.lower())
            if path and name.lower() not in found:
                found[name.lower()] = path
                queue.append(path)
    return sorted(found.values())


def package_qemu(qemu, dest, placed):
    exe = dest / "qemu-system-aarch64.exe"
    stamp = dest / ".source"
    source = f"{qemu} {qemu.stat().st_size} {qemu.stat().st_mtime_ns}\n"
    placed.update((exe, stamp))
    if not (exe.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8") == source):
        dest.mkdir(parents=True, exist_ok=True)
        tmp = exe.with_name(exe.name + ".new")
        subprocess.run([CLANG64 / "llvm-strip.exe", "--strip-all", "-o", tmp, qemu], check=True)
        os.replace(tmp, exe)
        stamp.write_text(source, encoding="utf-8")
        print(f"  {exe} ({exe.stat().st_size / 2**20:.0f} MiB, stripped from {qemu.stat().st_size / 2**20:.0f} MiB)")
    for dll in dll_closure(qemu):
        place(dll, dest / dll.name, placed)
    for name in ("COPYING", "COPYING.LIB"):
        if (REPO / "qemu" / name).is_file():
            place(REPO / "qemu" / name, dest / name, placed)


def package_python(dest, placed):
    for src in PYTHON.rglob("*"):
        rel = src.relative_to(PYTHON)
        if src.is_file() and src.name not in PYTHON_SKIP and "__pycache__" not in rel.parts:
            place(src, dest / rel, placed)


def script_closure():
    """ENTRY plus every tools/ or setup/lib/ script they import or name ("x.py", "x.ps1"),
    transitively."""
    modules = {p.stem: p for d in (REPO / "tools", REPO / "setup/lib") for p in d.glob("*.py")}
    named = {p.name: p for d in (REPO / "tools", REPO / "setup/lib") for p in d.glob("*.p[sy]*")}
    found = {REPO / e for e in ENTRY}
    queue = list(found)
    while queue:
        path = queue.pop()
        if path.suffix != ".py":
            continue
        text = path.read_text(encoding="utf-8")
        refs = {modules.get(m) for m in re.findall(r"^\s*(?:from|import)\s+([\w]+)", text, re.M)}
        refs |= {modules.get(m) for m in re.findall(r"import_module\(\s*[\"']([\w-]+)[\"']", text)}
        refs |= {named.get(n) for n in re.findall(r"[\"']([\w-]+\.(?:py|ps1))[\"']", text)}
        for ref in refs - found - {None}:
            found.add(ref)
            queue.append(ref)
    return sorted(found)


def package_scripts(dest, placed):
    for src in script_closure():
        place(src, dest / src.relative_to(REPO), placed)
    place(REPO / "LICENSE", dest / "LICENSE", placed)


def qemu_running_from(folder):
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "(Get-Process qemu-system-aarch64 -ErrorAction SilentlyContinue).Path"],
                         capture_output=True, text=True).stdout
    return [p for p in out.split() if Path(p).resolve().is_relative_to(folder.resolve())]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--app", type=Path, default=WORKSPACE.parent / "Warwin", help="the user folder")
    parser.add_argument("--qemu", type=Path, default=Path(os.environ.get("WARWIN_QEMU") or QEMU))
    parser.add_argument("--no-build", action="store_true", help="use build/app's Warwin.exe as it is")
    options = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Windows only")
    app = options.app.resolve()
    runtime = app / "runtime"
    if running := qemu_running_from(runtime):
        sys.exit(f"QEMU is running from {running[0]}; stop the phone first (Warwin [q], or setup/warwin.py --stop)")
    launcher = APP_BUILD / "release/Warwin.exe" if options.no_build else build_app()
    print(f"packaging into {app}")
    placed = set()
    place(launcher, app / "Warwin.exe", placed)
    parts = {"qemu": lambda d, p: package_qemu(options.qemu.resolve(strict=True), d, p),
             "python": package_python, "warwin": package_scripts}
    for name, package in parts.items():
        placed = set()
        package(runtime / name, placed)
        prune(runtime / name, placed)
    for name in ("phones", "screenshots", "logs"):
        (app / name).mkdir(exist_ok=True)
    size = sum(f.stat().st_size for f in runtime.rglob("*") if f.is_file()) + (app / "Warwin.exe").stat().st_size
    print(f"done: {app / 'Warwin.exe'} ({size / 2**20:.0f} MiB with runtime)")


if __name__ == "__main__":
    main()
