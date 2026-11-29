#!/usr/bin/env python3
"""Assemble the Warwin user folder.

    D:\\warwin\\Warwin\\
      Warwin.exe              the launcher (app/, built here with the workspace's Rust)
      README.txt              app/README.txt
      runtime\\qemu\\           qemu-system-aarch64.exe (llvm-strip'ed) and exactly the CLANG64 DLLs
                              it loads, found by walking the PE import tables
      runtime\\python\\         the embedded Python from toolchain\\python-3.14.10, minus unused parts
      runtime\\warwin\\         setup\\warwin.py, setup\\create-phone.py and the setup\\lib and tools\\
                              scripts they reach, plus the native Windows USB/IP exporter
      runtime\\create\\         what creating a phone runs (tools/warwin_paths.py names it):
        vphone-cli\\          vphone-cli.exe and its Swift and codec DLLs
        restore\\             idevicerestore.exe and its libimobiledevice and CLANG64 DLLs
        bin\\                 7z.exe, rcodesign.exe, apfs-inject.exe, apfs-sftp-server.exe (+ DLLs)
        roms\\                the pinned OpenAVB.bin and OpenSEP.bin builds
        inferno-muxd\\        the usbmuxd used for restores
        licenses\\            the licenses of everything above that is not Warwin's own
      runtime\\rio\\            Warwin's Rio settings (and rio.exe when Warwin.exe installed it)
      phones\\ screenshots\\ logs\\ downloads\\ cache\\   the user's data; never touched here

No Apple software is packaged: creating a phone downloads Apple's firmware from Apple.
Idempotent: unchanged files are not rewritten, and files this script no longer places are removed
from runtime\\qemu, runtime\\python, runtime\\warwin and runtime\\create (only there). QEMU must not
be running from the folder being replaced.
Use --trim-create to strip the Swift CLI's debug sections, and --compress-create to
apply transparent NTFS compression to the creation tools only.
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
MSYS2 = TOOLCHAIN / "msys64"
CLANG64 = MSYS2 / "clang64/bin"
PYTHON = TOOLCHAIN / "python-3.14.10"
QEMU = WORKSPACE / "build/qemu-pvg/qemu-system-aarch64.exe"
APP_BUILD = WORKSPACE / "build/app"
VUSB = WORKSPACE / "build/vusb-usbip/release/vusb-usbip.exe"
# Embedded-Python parts the scripts never load (debugger attach, sqlite, sounds, GUI interpreter).
PYTHON_SKIP = {"python.cat", "pythonw.exe", "_remote_debugging.pyd", "_sqlite3.pyd", "sqlite3.dll", "winsound.pyd"}
# What the runtime runs: the launcher's entry points and the scripts they start by name.
ENTRY = ["setup/warwin.py", "setup/create-phone.py", "setup/lib/make-bundle.py", "tools/warwin-sim.py",
         "tools/warwin-mcp.py", "tools/warwin-ipatool.py", "tools/windows_vm.py", "tools/warwin_paths.py", "tools/install-ipa.py"]
# runtime\create: (folder, executable, DLL search folders in the order the developer setup loads them).
CREATE_EXES = [
    ("vphone-cli", WORKSPACE / "build/swiftpm/out/Products/Debug-windows-x86_64/vphone-cli.exe",
     [TOOLCHAIN / "swift/runtime", WORKSPACE / "build/windows-swift-deps/bin"]),
    ("restore", WORKSPACE / "build/windows-restore/idevicerestore.exe",
     [WORKSPACE / "build/windows-recovery", TOOLCHAIN / "restore/bin", CLANG64]),
    ("bin", CLANG64 / "7z.exe", [CLANG64]),
    ("bin", CLANG64 / "7z.dll", [CLANG64]),    # its formats (APFS among them), loaded at run time
    ("bin", TOOLCHAIN / "rcodesign/bin/rcodesign.exe", [CLANG64]),
    ("bin", REPO / ".build/windows-apfs/apfs-inject.exe", [CLANG64]),
    ("bin", REPO / ".build/windows-apfs/apfs-sftp-server.exe", [CLANG64]),
]
CREATE_FILES = [
    ("roms", WORKSPACE / "roms/pinned/OpenAVB.bin"),
    ("roms", WORKSPACE / "roms/pinned/OpenSEP.bin"),
    ("inferno-muxd", WORKSPACE / "vendor/inferno-muxd/muxd.py"),
    ("inferno-muxd", WORKSPACE / "vendor/inferno-muxd/tcpusb.py"),
    ("licenses/inferno-muxd", WORKSPACE / "vendor/inferno-muxd/LICENSE"),
    ("licenses/OpenAVB", WORKSPACE / "vendor/OpenAVB/LICENSE"),
    ("licenses/OpenSEP", WORKSPACE / "vendor/OpenSEP/LICENSE"),
    ("licenses/libimobiledevice", WORKSPACE / "vendor/libimobiledevice-1.4.0/COPYING.LESSER"),
    ("licenses/libtatsu", WORKSPACE / "vendor/libtatsu-1.1.1/COPYING"),
]


def build_windows():
    spec = spec_from_file_location("build_windows", TOOLS / "build-windows.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_app(bw):
    """cargo build --release of app/ into build/app, with build-windows.py's clean environment."""
    cargo, env = bw.rust_env(APP_BUILD)
    bw.run([cargo, "build", "--release", "-j", "4"], env=env, cwd=REPO / "app", priority="idle")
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


def place_stripped(src, dst, placed, option):
    """Strip a local build into the package, keyed by source identity."""
    stamp = dst.parent / ".source"
    stat = src.stat()
    source = f"{src} {stat.st_size} {stat.st_mtime_ns}\n"
    placed.update((dst, stamp))
    if dst.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8") == source:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".new")
    subprocess.run([CLANG64 / "llvm-strip.exe", option, "-o", tmp, src], check=True)
    os.replace(tmp, dst)
    stamp.write_text(source, encoding="utf-8")
    print(f"  {dst} ({dst.stat().st_size / 2**20:.0f} MiB, stripped from {stat.st_size / 2**20:.0f} MiB)")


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


def dll_closure(exe, dirs=(CLANG64,)):
    """The DLLs exe loads from dirs (first match wins), directly or through each other. A DLL in
    none of them must be Windows' own (System32 or an api set); packaging stops otherwise."""
    available = {}
    for folder in reversed(dirs):
        available.update((p.name.lower(), p) for p in folder.glob("*.dll"))
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    found, queue = {}, [exe]
    while queue:
        user = queue.pop()
        for name in imports(user):
            key = name.lower()
            if key in found:
                continue
            if path := available.get(key):
                found[key] = path
                queue.append(path)
            elif not (key.startswith(("api-ms-", "ext-ms-")) or (system / name).is_file()):
                sys.exit(f"{user.name} loads {name}, which is in none of {[str(d) for d in dirs]}")
    return sorted(found.values())


def msys2_licenses(files):
    """{package: [license files]} of the MSYS2 packages that installed files (CLANG64 paths)."""
    owners, licenses = {}, {}
    for listing in (MSYS2 / "var/lib/pacman/local").glob("mingw-w64-clang-x86_64-*/files"):
        entries = listing.read_text(encoding="utf-8").splitlines()
        package = listing.parent.name
        for entry in entries:
            owners[entry.lower()] = package
        licenses[package] = [MSYS2 / e for e in entries if e.startswith("clang64/share/licenses/") and not e.endswith("/")]
    wanted = {}
    for file in files:
        rel = file.relative_to(MSYS2).as_posix().lower() if file.is_relative_to(MSYS2) else None
        if package := owners.get(rel):
            wanted[package] = licenses[package]
    return wanted


def package_create(dest, placed, *, trim):
    shipped = []
    for folder, exe, dirs in CREATE_EXES:
        target = dest / folder / exe.name
        if trim and folder == "vphone-cli":
            # The local Swift debug build carries DWARF; keep the runtime DLLs and metadata intact.
            place_stripped(exe, target, placed, "--strip-debug")
        else:
            place(exe, target, placed)
        shipped.append(exe)
        for dll in dll_closure(exe, dirs):
            place(dll, dest / folder / dll.name, placed)
            shipped.append(dll)
    for folder, src in CREATE_FILES:
        place(src, dest / folder / src.name, placed)
    for files in msys2_licenses(shipped).values():
        for src in files:
            place(src, dest / "licenses" / src.relative_to(MSYS2 / "clang64/share/licenses"), placed)
    # The Swift runtime and Foundation DLLs (Apache-2.0 with the Runtime Library Exception).
    for src in sorted((REPO / "app/licenses").glob("*.txt")):
        place(src, dest / "licenses/swift" / src.name, placed)


def package_qemu(qemu, dest, placed):
    place_stripped(qemu, dest / "qemu-system-aarch64.exe", placed, "--strip-all")
    for dll in dll_closure(qemu):
        place(dll, dest / dll.name, placed)
    for name in ("COPYING", "COPYING.LIB"):
        if (REPO / "qemu" / name).is_file():
            place(REPO / "qemu" / name, dest / name, placed)
    place(REPO / "reims-vgpu/crates/reims-vgpu-window/src/native/sdl_thread/phone_icons/LICENSE",
          dest / "LICENSE.kubai-icons.txt", placed)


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
    matrix = Path("setup/data/compatibility.json")
    place(REPO / matrix, dest / matrix, placed)
    place(VUSB, dest / "tools/vusb-usbip.exe", placed)
    place(REPO / "LICENSE", dest / "LICENSE", placed)
    # run-warwin.py gives the phone window this icon (REIMS_VGPU_WINDOW_ICON).
    place(REPO / "app/assets/warwin.png", dest / "app/assets/warwin.png", placed)


def package_store_terms(app):
    build = WORKSPACE / "build/ipatool-terms"
    preview = build / "ipatool-terms.exe"
    if preview.is_file():
        place(preview, app / "tools/ipatool" / preview.name, set())
        place(build / "LICENSE.ipatool.txt", app / "licenses/LICENSE.ipatool.txt", set())


def qemu_running_from(folder):
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "(Get-Process qemu-system-aarch64 -ErrorAction SilentlyContinue).Path"],
                         capture_output=True, text=True).stdout
    return [p for p in out.split() if Path(p).resolve().is_relative_to(folder.resolve())]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--app", type=Path, default=WORKSPACE.parent / "Warwin", help="the user folder")
    parser.add_argument("--qemu", type=Path, default=Path(os.environ.get("WARWIN_QEMU") or QEMU))
    parser.add_argument("--no-build", action="store_true", help="use the existing launcher and USB/IP exporter builds")
    parser.add_argument("--trim-create", action="store_true",
                        help="strip debug sections from the packaged Swift CLI")
    parser.add_argument("--compress-create", action="store_true",
                        help="compress runtime/create in place on NTFS (requires a volume that supports it)")
    options = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Windows only")
    app = options.app.resolve()
    runtime = app / "runtime"
    if running := qemu_running_from(runtime):
        sys.exit(f"QEMU is running from {running[0]}; stop the phone first (Warwin [q], or setup/warwin.py --stop)")
    if options.no_build:
        launcher = APP_BUILD / "release/Warwin.exe"
    else:
        bw = build_windows()
        launcher = build_app(bw)
        bw.vusb(WORKSPACE / "build", 4, "idle")
    print(f"packaging into {app}")
    # Move the two formerly top-level files in existing installs. Windows rename never
    # overwrites a destination, so an independently installed ipatool stays intact.
    for name, folder in (("ipatool.exe", "tools/ipatool"), ("LICENSE.ascii-splash.txt", "licenses")):
        old = app / name
        if old.is_file():
            destination = app / folder / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            old.rename(destination)
            print(f"  moved {old} to {destination}")
    placed = set()
    place(launcher, app / "Warwin.exe", placed)
    place(REPO / "app/README.txt", app / "README.txt", placed)
    place(REPO / "app/res/LICENSE.ascii-splash.txt", app / "licenses/LICENSE.ascii-splash.txt", placed)
    package_store_terms(app)
    parts = {"qemu": lambda d, p: package_qemu(options.qemu.resolve(strict=True), d, p),
             "python": package_python, "warwin": package_scripts,
             "create": lambda d, p: package_create(d, p, trim=options.trim_create)}
    for name, package in parts.items():
        placed = set()
        package(runtime / name, placed)
        prune(runtime / name, placed)
    if options.compress_create:
        subprocess.run(["compact.exe", "/C", "/S", "/Q"], cwd=runtime / "create", check=True)
    for name in ("phones", "screenshots", "logs", "downloads"):
        (app / name).mkdir(exist_ok=True)
    for name in parts:
        part = sum(f.stat().st_size for f in (runtime / name).rglob("*") if f.is_file())
        print(f"  runtime\\{name}: {part / 2**20:.0f} MiB")
    size = sum(f.stat().st_size for f in runtime.rglob("*") if f.is_file()) + (app / "Warwin.exe").stat().st_size
    print(f"done: {app / 'Warwin.exe'} ({size / 2**20:.0f} MiB with runtime)")


if __name__ == "__main__":
    main()
