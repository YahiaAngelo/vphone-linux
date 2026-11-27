#!/usr/bin/env python3
"""Create and first-boot a Warwin phone bundle with the staged native Windows tools."""
import argparse
from contextlib import contextmanager
import ctypes
import hashlib
from importlib.util import find_spec
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import urllib.request
import zipfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from windows_setup import (Commands, DEVICES, PYTHON, REPO, SETUP, TOOLS, VM, command_text, read_steps)
from windows_vm import CLANG64, INFERNO_MUX, QEMU, restore_tree
from warwin_paths import WORKSPACE

if WORKSPACE is None:
    sys.exit("creating a phone needs the developer workspace (D:\\warwin\\dev): run dev\\warwin\\setup\\create-phone.py")

DEVICE = "iPhone17,3"
IOS = "26.6.2"
FIRMWARE = {
    "iphone": ("iPhone17,3_26.6.2_23G90_Restore.ipsw", 11254382122,
               "https://updates.cdn-apple.com/2026SummerFCS/29d685ce-f70d-45a0-9823-b1cd115f3927/"
               "iPhone17,3_26.6.2_23G90_Restore.ipsw"),
    "cloudos": ("cloudOS-26.4-23E5207q.ipsw", 1199454323,
                "https://updates.cdn-apple.com/private-cloud-compute/"
                "c0ecdb4b310cf5239ab2b248dd3098eec297dc5aa3bbe6ada27273262b0b8b64"),
}
RELEASE = "2.17.1"
RELEASE_ZIP = f"VPhone-{RELEASE}.zip"
RELEASE_SIZE = 43422675
RELEASE_SHA256 = "3aa6b4e97278b2fa4d0cede80569f135316310d69daf75ecd5a4ccfdd0b317e9"
RELEASE_URL = f"https://github.com/Lakr233/vphone-cli/releases/download/{RELEASE}/{RELEASE_ZIP}"
RESOURCE_DIR = Path("VPhone.bundle/Contents/Resources")
RESOURCES = ("guest-resources/vphoned", "guest-resources/vphoned.plist",
             "guest-resources/libAppleParavirtCompilerPluginIOGPUFamily.dylib")
ROMS = {
    "OpenAVB.bin": "bbcabe73fd39fb92b96fbb4c661c1a15b0f9e5d9411468f7954c4f433911cb9c",
    "OpenSEP.bin": "92690b9c7e900ec0054271dbbc0444ee2d8567c8d41d3a2e491ba011e2b08b12",
}
STEPS = ("sanity", "bundle", "firmware", "gpu-driver", "prepare", "patch", "restore", "cfw", "booted")
BUNDLE = "AppleParavirtGPUMetalIOGPUFamily.bundle"
MODULE = "AppleParavirtGPUMetalIOGPUFamily"
GPU_PATH = Path("Volume1/System/Library/Extensions") / BUNDLE
RAMDISK = "094-39914-031.dmg"
GIGALOCKER_SH = '''x=; for n in 1 2 3 4 5 6 7; do t=$(/System/Library/Filesystems/apfs.fs/apfs.util -p /dev/disk1s$n 2>/dev/null); [ "$t" = xART ] && x=/dev/disk1s$n; done
[ -n "$x" ] || x=/dev/disk1s3
/sbin/mount_apfs "$x" /mnt7 2>/dev/null
if [ -f /mnt7/AA.gl ]; then
  out=$(/usr/libexec/seputil --gigalocker-init /mnt7 2>&1)
  case $out in *"doesn't exist"*) want=${out#*Gigalocker file (}; want=${want%%)*}; mv /mnt7/AA.gl "$want" && echo "gigalocker: AA.gl -> $want";; esac
fi
true'''


def digest(path, algorithm):
    with path.open("rb") as f:
        return hashlib.file_digest(f, algorithm).hexdigest()


def existing(path):
    return path.is_file() and path.stat().st_size > 0


def preserve(path):
    backup = path.with_name(f"{path.name}.incomplete-{time.time_ns()}")
    path.rename(backup)
    return backup


def ancestor(path):
    return next(p for p in (path, *path.parents) if p.exists())


def min_space(path, minimum=25):
    free = shutil.disk_usage(ancestor(path)).free / (1 << 30)
    if free < minimum:
        raise RuntimeError(f"only {free:.1f} GiB free under {path}; need at least {minimum} GiB")
    if free < 60:
        print(f"warning: {free:.1f} GiB free under {path}; a full creation may need about 60 GiB")


@contextmanager
def offline(vm):
    """Hold the same per-bundle lock as the QEMU supervisor during offline edits."""
    import msvcrt

    with (vm / ".windows-qemu.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError(f"{vm} is locked by a running VM; stop its owning run first") from exc
        yield


def reset_storage(vm):
    # FSCTL_SET_ZERO_DATA deallocates a sparse file's data without writing 64 GiB of zeros.
    import msvcrt
    from ctypes import wintypes

    control = ctypes.WinDLL("kernel32", use_last_error=True).DeviceIoControl
    control.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID)
    control.restype = wintypes.BOOL
    for name in ("Disk.img", "nvram.bin", "SEPStorage"):
        with (vm / name).open("r+b") as f:
            extent = (ctypes.c_longlong * 2)(0, os.fstat(f.fileno()).st_size)
            count = wintypes.DWORD()
            if not control(msvcrt.get_osfhandle(f.fileno()), 0x980C8, extent, ctypes.sizeof(extent),
                           None, 0, ctypes.byref(count), None):
                raise ctypes.WinError(ctypes.get_last_error())


class Creator:
    def __init__(self, options):
        self.options = options
        self.cmd = Commands(options.dry_run)
        self.dry = options.dry_run
        self.vm = VM(self.cmd, options.vm, options.cid)
        self.path = self.vm.path
        self.cache = options.cache
        self.state = self.path / ".create-state"
        self.steps = read_steps(self.path)
        self.roms = options.rom_dir
        self.cli = SELF_CLI
        self.release = self.cache / "vphone-release" / RELEASE
        self.resources = self.release / RESOURCE_DIR
        self.gpu_cache = self.cache / BUNDLE
        self.env = dict(os.environ, PATH=os.pathsep.join((str(CLANG64), os.environ.get("PATH", ""))))
        self.env["VPHONE_PYTHON"] = sys.executable
        self.env["VPHONE_LINUX_ROOT"] = str(REPO)
        self.env["VPHONE_ROOT"] = str(self.cache)
        self.env.setdefault("VPHONE_RCODESIGN", str(WORKSPACE / "toolchain/rcodesign/bin/rcodesign.exe"))
        self.work = self.path / ".cfw-work"
        self.inputs = {key: self.resolve_ipsw(key, getattr(options, key)) for key in FIRMWARE}

    def loop(self):
        config = self.path / "config.plist"
        if not self.dry and config.is_file():
            with config.open("rb") as handle:
                scales = {value["scale"] for value in plistlib.load(handle).values()
                          if isinstance(value, dict) and isinstance(value.get("scale"), (int, float))}
            if scales != {self.options.scale}:
                raise ValueError(f"existing bundle display scale {sorted(scales)} does not match --scale "
                                 f"{self.options.scale}; pass the bundle's scale")
        if self.options.through == "booted" and "booted" not in self.steps and self.options.scale == 1:
            if not self.dry and find_spec("PIL") is None:
                raise ValueError("the 1x boot-logo helper needs Pillow; use Python with Pillow or choose --scale 2 or 3")
        marker = self.path / ".patch-started"
        if "patch" not in self.steps and marker.is_file() and STEPS.index(self.options.through) >= STEPS.index("prepare"):
            self.cmd.note("earlier patch did not complete; rebuild its input first")
            if not self.dry:
                # If re-prepare is itself interrupted, don't let the next invocation skip it.
                new_state = self.state.with_suffix(".new")
                new_state.write_text("".join(f"{s}\n" for s in STEPS if s in self.steps and s != "prepare"),
                                     encoding="ascii", newline="\n")
                new_state.replace(self.state)
                marker.unlink()
            self.steps.discard("prepare")
        for step in STEPS[:STEPS.index(self.options.through) + 1]:
            if step in self.steps:
                self.cmd.note(f"{step} (already done)")
                continue
            print(f"==> {step}", flush=True)
            try:
                getattr(self, step.replace("-", "_"))()
                self.mark(step)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
                raise RuntimeError(f"{step} failed: {exc}\nRe-run the same command to resume: {self.state}") from exc

    def mark(self, step):
        self.steps.add(step)
        if not self.dry:
            self.path.mkdir(parents=True, exist_ok=True)
            with self.state.open("a", encoding="ascii", newline="\n") as f:
                f.write(step + "\n")

    def verify_roms(self):
        for name, want in ROMS.items():
            path = self.roms / name
            self.cmd.note(f"verify SHA-256 {want}  {path}")
            if not self.dry and digest(path, "sha256") != want:
                raise ValueError(f"{path}: ROM does not match pinned Windows build")

    def sanity(self):
        for path in (*self.cli[3:], QEMU, self.options.restore_exe, INFERNO_MUX / "muxd.py"):
            self.cmd.note(f"check staged tool {path}")
            if not self.dry and not path.is_file():
                raise ValueError(f"staged Windows tool not found: {path}")
        if self.options.through in ("cfw", "booted"):
            self.check_cfw_tools()
        self.verify_roms()
        for path in (self.path, self.cache):
            self.cmd.note(f"check free space under {path} (at least 25 GiB)")
            if not self.dry:
                min_space(path)

    def check_cfw_tools(self):
        if (os.environ.get("VPHONE_SSHRD_BOOTSTRAP") or os.environ.get("VPHONE_SSHRD_BOOTSTRAP_BUILD", "0")
                not in ("", "0")) and not self.dry:
            raise ValueError("only the stock SSH ramdisk bootstrap is supported on Windows")
        ssh = Path(self.env.get("VPHONE_SSH") or
                   Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/OpenSSH/ssh.exe")
        apfs = REPO / ".build/windows-apfs"
        for path in (ssh, apfs / "apfs-inject.exe",
                     Path(self.env.get("VPHONE_APFS_SFTP_SERVER") or apfs / "apfs-sftp-server.exe"),
                     Path(self.env["VPHONE_RCODESIGN"])):
            self.cmd.note(f"check staged CFW tool {path}")
            if not self.dry and not path.is_file():
                raise ValueError(f"staged CFW tool not found: {path}")

    def make_bundle(self, path, scale, device):
        self.cmd.run(*PYTHON, SETUP / "lib/make-bundle.py", path, device, str(scale), "--rom-dir", self.roms,
                     env={**self.env, "ZERO_DISK": "1"})

    def bundle(self):
        if not self.dry and (self.path / "Disk.img").exists():
            for name in ("Disk.img", "config.plist", "ecid", "nvram.bin", "SEPStorage", "gfx-res", "gfx-res.3x", *ROMS):
                if not existing(self.path / name):
                    raise ValueError(f"existing bundle is incomplete: {self.path / name}")
            self.cmd.note(f"keeping existing bundle: {self.path}")
        else:
            self.make_bundle(self.path, self.options.scale, self.options.device)
        self.cmd.note(f"record vsock CID {self.vm.cid} in {self.path / 'cid'}")
        if not self.dry:
            (self.path / "cid").write_text(f"{self.vm.cid}\n", encoding="ascii", newline="\n")

    def resolve_ipsw(self, key, value):
        name, size, pinned_url = FIRMWARE[key]
        if value and urlsplit(value).scheme not in ("https", "http"):
            path = Path(value).resolve()
            return path, None, size if path.name == name else None
        if value and value != pinned_url:
            remote_name = urlsplit(value).path.rsplit("/", 1)[-1]
            if not remote_name.lower().endswith(".ipsw"):
                remote_name = f"{key}-{hashlib.sha256(value.encode()).hexdigest()[:12]}.ipsw"
            return self.cache / "ipsws" / remote_name, value, size if remote_name == name else None
        local = WORKSPACE / "firmware" / name
        path = local if local.is_file() else self.cache / "ipsws" / name
        return path, pinned_url, size

    def download(self, url, part):
        self.cmd.run("curl.exe", "--location", "--fail", "--retry", "5", "--retry-all-errors",
                     "--continue-at", "-", "--output", part, url)

    def fetch_ipsw(self, path, url, wanted):
        part = path.with_suffix(".ipsw.part")
        if url and (self.dry or not existing(path) or (wanted is not None and path.stat().st_size != wanted)):
            if not self.dry:
                path.parent.mkdir(parents=True, exist_ok=True)
                if wanted is None:
                    try:
                        with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=15) as reply:
                            if reply.headers.get("Content-Length", "").isdigit():
                                wanted = int(reply.headers["Content-Length"])
                    except OSError:
                        pass  # ZIP and BuildManifest validation still detect a truncated download.
                if path.is_file():
                    if not part.exists() and wanted and path.stat().st_size < wanted:
                        path.rename(part)
                    else:
                        self.cmd.note(f"preserved incomplete firmware: {preserve(path)}")
                if wanted and part.is_file() and part.stat().st_size > wanted:
                    self.cmd.note(f"preserved oversized download: {preserve(part)}")
            if self.dry or not (wanted and existing(part) and part.stat().st_size == wanted):
                self.download(url, part)
        candidate = path if existing(path) else part if url else path
        self.cmd.note(f"verify IPSW {path} ({wanted or 'server'} bytes and readable ZIP BuildManifest)")
        if not self.dry:
            if not existing(candidate) or (wanted is not None and candidate.stat().st_size != wanted):
                raise ValueError(f"{candidate}: missing IPSW or wrong size (expected {wanted} bytes)")
            with zipfile.ZipFile(candidate) as z:
                plistlib.loads(z.read("BuildManifest.plist"))
            if candidate != path:
                candidate.replace(path)

    def firmware(self):
        for source in self.inputs.values():
            self.fetch_ipsw(*source)

    def find_gpu(self):
        override = self.options.gpu_driver_bundle
        if override:
            candidates = [override]
        else:
            candidates = [self.gpu_cache, self.cache / "vphone-release" / BUNDLE]
            # Reuse the output of an existing native stock restore, not its restored disk.
            candidates.extend(p / "drivers" / GPU_PATH for p in
                              (WORKSPACE / "build").glob("windows-stock-cloudos-restore-*") if p.is_dir())
        for path in candidates:
            if existing(path / MODULE) and digest(path / MODULE, "sha1").startswith("b5d95b38"):
                return path
        if override and not self.dry:
            raise ValueError(f"{override}: missing GPU module or SHA-1 does not start with b5d95b38")
        return None

    def promote_gpu(self, path):
        if path == self.gpu_cache:
            return
        self.cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="gpu-driver-", dir=self.cache) as tmp:
            copy = Path(tmp) / BUNDLE
            shutil.copytree(path, copy)
            if self.gpu_cache.exists():
                self.cmd.note(f"preserved invalid GPU cache: {preserve(self.gpu_cache)}")
            copy.rename(self.gpu_cache)

    def stock_restore(self, run, work):
        # The stock install must select the default Production identity from the original IPSW.
        # The managed restore's usual input is a merged *_Restore directory, not a stock IPSW.
        restore = __import__("restore-windows")
        state = None if self.dry else restore.read_state(run)
        ecid = "<stock VM ECID>" if self.dry else state["ecid"]
        log = work / "restore.log"
        command = (self.options.restore_exe, "--ecid", ecid, "--erase", "--no-input", "--cache-path", work,
                   f"--logfile={log}", self.inputs["cloudos"][0])
        self.cmd.note(command_text(command))
        if self.dry:
            self.cmd.note(f"wait for Restore Finished in {log}")
        else:
            dlls = self.env.get("VPHONE_IDEVICERESTORE_PATH") or os.pathsep.join(map(str, restore.RESTORE_DLLS))
            env = dict(self.env, PATH=dlls + os.pathsep + self.env["PATH"],
                       VPHONE_USBIP_PORT=str(state["ports"]["usbip"]),
                       USBMUXD_SOCKET_ADDRESS=f"127.0.0.1:{state['ports']['mux']}",
                       VPHONE_RESTORE_TIMEOUT_SCALE=self.env.get("VPHONE_RESTORE_TIMEOUT_SCALE", "10"),
                       VPHONE_RESTORE_BOOT_ARGS_EXTRA="serial=3", TMP=str(work), TEMP=str(work), TMPDIR=str(work))
            with (work / "console.log").open("wb") as console:
                client = subprocess.Popen(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                          stdout=console, stderr=subprocess.STDOUT)
                try:
                    restore._monitor(client, state, log, False, self.options.restore_timeout)
                finally:
                    restore.terminate(client)

    def extract_gpu(self, work):
        stock = VM(self.cmd, work / "vm", 3)
        run = work / "dfu"
        self.make_bundle(stock.path, 3, DEVICE)
        stock.start(run, "dfu", "--no-gfx")
        try:
            self.cmd.tool("windows_vm.py", "wait", run, "dfu")
            self.stock_restore(run, work)
        finally:
            stock.stop(run)
        dest = work / "drivers"
        seven_zip = CLANG64 / "7z.exe"
        self.cmd.run(seven_zip, "x", stock.path / "Disk.img", f"-o{dest}", GPU_PATH.as_posix(), "-r", "-y")
        bundle = dest / GPU_PATH
        self.cmd.note(f"verify GPU SHA-1 starts with b5d95b38: {bundle / MODULE}")
        if not self.dry:
            if not digest(bundle / MODULE, "sha1").startswith("b5d95b38"):
                raise ValueError(f"stock driver from {work} does not match expected build")
            self.promote_gpu(bundle)
            shutil.rmtree(work)

    def gpu_driver(self):
        if gpu := self.find_gpu():
            self.cmd.note(f"using verified cached GPU bundle: {gpu}")
            if not self.dry and not self.options.gpu_driver_bundle:
                self.promote_gpu(gpu)
            return
        self.cmd.note("no verified cached GPU driver; extracting from a stock cloudOS restore")
        if self.dry:
            self.extract_gpu(self.cache / "stock-cloudos-example")
        else:
            min_space(self.cache)
            if not (CLANG64 / "7z.exe").is_file():
                raise ValueError(f"7-Zip APFS reader missing: {CLANG64 / '7z.exe'}")
            self.cache.mkdir(parents=True, exist_ok=True)
            self.extract_gpu(Path(tempfile.mkdtemp(prefix="stock-cloudos-", dir=self.cache)))

    def ensure_resources(self):
        if all(existing(self.resources / name) for name in RESOURCES):
            self.cmd.note(f"using cached release resources: {self.resources}")
            return
        archive = self.release.parent / RELEASE_ZIP
        part = archive.with_suffix(".zip.part")
        if not existing(archive) and not (existing(part) and part.stat().st_size == RELEASE_SIZE):
            if not self.dry:
                archive.parent.mkdir(parents=True, exist_ok=True)
                if part.exists() and part.stat().st_size > RELEASE_SIZE:
                    self.cmd.note(f"preserved oversized download: {preserve(part)}")
            self.download(RELEASE_URL, part)
        self.cmd.note(f"verify SHA-256 {RELEASE_SHA256}  {archive}")
        self.cmd.note(f"extract {RESOURCE_DIR} from {archive} into {self.release}")
        if self.dry:
            return
        candidate = archive if existing(archive) else part
        if digest(candidate, "sha256") != RELEASE_SHA256:
            raise ValueError(f"{candidate}: SHA-256 differs from the official {RELEASE} asset")
        if candidate != archive:
            candidate.replace(archive)
        with tempfile.TemporaryDirectory(prefix="release-", dir=archive.parent) as tmp:
            stage = Path(tmp) / RELEASE
            with zipfile.ZipFile(archive) as z:
                # Unused Mac UI assets and licenses can exceed Windows MAX_PATH.
                prefixes = tuple(f"{RESOURCE_DIR.as_posix()}/{folder}/" for folder in
                                 ("guest-resources", "patches_presets", "kernelcache_recipes"))
                for item in z.infolist():
                    if item.filename.startswith(prefixes):
                        z.extract(item, stage)
            resources = stage / RESOURCE_DIR
            if not all(existing(resources / name) for name in RESOURCES):
                raise ValueError(f"verified release archive does not include the expected resources: {archive}")
            if self.release.exists():
                self.cmd.note(f"preserved incomplete release cache: {preserve(self.release)}")
            stage.rename(self.release)

    def prepare(self):
        self.ensure_resources()
        gpu = self.find_gpu()
        if not self.dry:
            if not gpu:
                raise ValueError("missing verified GPU driver; set GPU_DRIVER_BUNDLE or redo gpu-driver")
            for tree in (*self.path.glob("*_Restore"), self.path / "FirmwareOriginals"):
                if tree.exists():
                    self.cmd.note(f"preserved unfinished firmware: {preserve(tree)}")
        self.cmd.run(*self.cli, "fw", "prepare", "-l", self.path.parent, self.path.name,
                     "-i", self.inputs["iphone"][0], "-c", self.inputs["cloudos"][0], "-p", self.resources,
                     "--device", self.options.device, "--gpu-driver-bundle", gpu or self.gpu_cache,
                     "--ipsw-cache", self.cache / "ipsws", env=self.env)

    def patch(self):
        if not self.dry:
            (self.path / ".patch-started").touch()
        self.cmd.run(*self.cli, "fw", "patch", "-l", self.path.parent, self.path.name, env=self.env)

    def stop_setup_run(self, mode):
        if not self.dry and (active := self.vm.running()):
            run, state = active
            if state["mode"] != mode:
                raise RuntimeError(f"VM is still running in {state['mode']} mode: {run}")
            self.vm.stop(run)

    def restore(self):
        marker = self.path / ".restore-started"
        finished = self.path / ".restore-finished"
        self.stop_setup_run("dfu")
        if not self.dry and finished.is_file():
            return
        if self.dry or marker.is_file():
            self.cmd.note(f"reset sparse Disk.img, nvram.bin and SEPStorage only when retrying {self.path}")
        if not self.dry:
            min_space(self.path)
            with offline(self.path):
                if marker.is_file():
                    reset_storage(self.path)
                marker.touch()
        run = self.vm.next_run("dfu")
        self.vm.start(run, "dfu", "--no-gfx")
        try:
            self.cmd.tool("windows_vm.py", "wait", run, "dfu")
            self.cmd.tool("restore-windows.py", run, "--debug", "--timeout", str(self.options.restore_timeout),
                          "--idevicerestore", self.options.restore_exe)
            if not self.dry:
                finished.touch()
        finally:
            self.vm.stop(run)

    def tree_mode(self, mode, staging):
        self.cmd.tool("restore-tree-mode.py", self.path.parent, self.path.name, mode,
                      "--sshrd", staging / "out" / RAMDISK, "--sshroot", staging / "ssh-root",
                      "--stock-rtsc", staging / f"stock-{RAMDISK}.trustcache",
                      "--vc", command_text(self.cli), env=self.env)

    def boot_ssh(self, run):
        argv = (*PYTHON, TOOLS / "restore-windows.py", run, "--boot-ramdisk", "--debug", "--timeout", "1800",
                "--idevicerestore", self.options.restore_exe)
        self.cmd.note(f"{command_text(argv)} (background; wait for mux port 22)")
        if not self.dry:
            with (run / "boot-ramdisk.log").open("wb") as log:
                client = subprocess.Popen(argv, cwd=REPO, stdout=log, stderr=subprocess.STDOUT)
                if client.wait():
                    raise RuntimeError(f"SSH ramdisk did not boot; see {run / 'boot-ramdisk.log'}")
        self.ssh(run, "id", timeout=60)

    def ssh(self, run, command, *, timeout):
        ssh_args = ("--ssh", self.env["VPHONE_SSH"]) if self.env.get("VPHONE_SSH") else ()
        self.cmd.tool("ssh-ramdisk-windows-shell.py", *ssh_args, run, command, env=self.env, timeout=timeout)

    def install_cfw(self, run, installed):
        self.boot_ssh(run)
        self.ssh(run, GIGALOCKER_SH, timeout=60)
        self.ssh(run, "/usr/bin/mount_filesystems && /sbin/mount", timeout=1800)
        env = dict(self.env, VPHONE_WINDOWS_RUN=str(run), VPHONE_ECID=self.ecid() if not self.dry else "")
        # The installer accepts standalone mux overrides; always bind by supervisor state here.
        for key in ("VPHONE_MUX_ADDRESS", "USBMUXD_SOCKET_ADDRESS"):
            env.pop(key, None)
        self.cmd.note(f"VPHONE_WINDOWS_RUN={run}; CFW resource directory: {self.resources}")
        if not self.dry:
            self.work.mkdir(exist_ok=True)
        self.cmd.run(*self.cli, "cfw", "install", "-l", self.path.parent, self.path.name, "--keep-artifacts",
                     "--work-parent", self.work, env=env, cwd=self.resources)
        self.ssh(run, 'status=0; sync || status=1; for m in /mnt2 /mnt6 /mnt1; do '
                      '/sbin/umount "$m" || status=1; done; sync || status=1; exit "$status"', timeout=120)
        if not self.dry:
            installed.touch()

    def ecid(self):
        ecid = (self.path / "ecid").read_text(encoding="ascii").strip()
        if not 0 < int(ecid, 16) < (1 << 64):
            raise ValueError(f"invalid VM ECID: {ecid}")
        if (requested := os.environ.get("VPHONE_ECID")) and int(requested, 16) != int(ecid, 16):
            raise ValueError("VPHONE_ECID does not match this bundle")
        return ecid

    def cfw(self):
        self.stop_setup_run("recovery")
        staging = self.path / ".sshramdisk"
        installed = self.path / ".cfw-installed"
        nvram = self.path / "nvram.bin"
        if self.dry or not installed.is_file():
            if not self.dry:
                self.check_cfw_tools()
            self.cmd.note(f"using stock SSHRD staging under {staging}")
            if self.dry or not ((staging / "ssh-root.tar").is_file()
                                 and (staging / "ssh-root/usr/local/bin/dropbear").is_file()):
                if not self.dry:
                    for path in (staging / "ssh-root.tar", staging / "ssh-root"):
                        if path.exists():
                            self.cmd.note(f"preserved incomplete SSH stage: {preserve(path)}")
                self.cmd.tool("ssh-ramdisk-windows.py", "--runs", staging, "stage", env=self.env)
            if self.dry or not (staging / "out" / RAMDISK).is_file():
                self.cmd.tool("ssh-ramdisk-windows.py", "--runs", staging, "build", self.path.parent,
                              self.path.name, env=self.env)
            if self.dry:
                self.tree_mode("ssh", staging)
                self.cmd.tool("nvram-autoboot.py", nvram, "--auto-boot", "false")
            else:
                with offline(self.path):
                    self.tree_mode("ssh", staging)
                    self.cmd.tool("nvram-autoboot.py", nvram, "--auto-boot", "false")
            run = self.vm.next_run("recovery")
            self.vm.start(run, "recovery", "--no-gfx")
            try:
                self.install_cfw(run, installed)
            finally:
                self.vm.stop(run)
        if self.dry:
            self.finish_cfw(nvram, staging)
        else:
            with offline(self.path):
                self.finish_cfw(nvram, staging)

    def finish_cfw(self, nvram, staging):
        finalized = self.path / ".cfw-finalized"
        if self.dry or not finalized.is_file():
            flipped = self.path / ".snapshot-flipped"
            if self.dry or not flipped.is_file():
                self.cmd.run(*self.cli, "cfw", "flip-snapshot", self.path / "Disk.img", env=self.env)
                if not self.dry:
                    flipped.touch()
            self.cmd.tool("nvram-autoboot.py", nvram, "--auto-boot", "true")
            if self.dry or any(restore_tree(self.path).rglob("*.full-restore")):
                self.tree_mode("full", staging)
            self.cmd.tool("display-scale.py", nvram, str(self.options.scale % 3), env=self.env)
            if not self.dry:
                finalized.touch()
        if not self.options.keep_artifacts:
            self.cmd.note("remove the restored full firmware tree (use --keep-artifacts to retain it)")
            if not self.dry and any(self.path.glob("*_Restore")):
                shutil.rmtree(restore_tree(self.path))
        self.cmd.note(f"remove per-VM SSH ramdisk build files: {staging}")
        if not self.dry and staging.exists():
            shutil.rmtree(staging)

    def booted(self):
        def normal(after=None):
            run = self.vm.normal("--headless" if self.options.no_window else "--gfx", after=after)
            self.vm.health(run, self.options.boot_timeout)
            return run

        run = normal()
        if self.dry:
            self.vm.rpc(run, "setup.status")
            self.cmd.note("repeat setup.status until data_migration_done is true")
        else:
            self.vm.wait_until(run, "first-boot data migration", self.options.migration_timeout,
                               lambda remaining: self.vm.rpc(run, "setup.status", timeout=min(120, remaining))
                               .get("data_migration_done") is True, 30)
        if self.options.first_boot_check:
            self.cmd.run(self.options.first_boot_check, self.path, str(self.vm.cid),
                         env={**self.env, "VSOCK_UDS": str(self.vm.socket_for(run))})
        self.vm.rpc(run, "setup.skip", force=True)
        self.vm.unlock(run)
        self.vm.network(run)
        self.vm.guest_tool(run, "auto-lock-never.py", self.path, str(self.vm.cid),
                           "--vc", command_text(self.cli), env=self.env)
        restart = False
        if self.options.scale != 3:
            result = self.vm.guest_tool(run, "guest-dt-scale.py", str(self.vm.cid), str(self.options.scale),
                                        "--json", "--wait-screen", "120", capture=not self.dry)
            if not self.dry:
                result = json.loads(result)
                if (not isinstance(result, dict) or type(result.get("changed")) is not bool
                        or type(result.get("restart_required")) is not bool or type(result.get("scale")) is not int
                        or result["scale"] != self.options.scale or (result["changed"] and not result["restart_required"])):
                    raise ValueError("invalid guest device-tree scale result")
                restart = result["restart_required"]
        if self.options.trim:
            try:
                self.vm.guest_tool(run, "service-profile.py", str(self.vm.cid), "trimmed")
            except subprocess.CalledProcessError:
                print("warning: service profile was not fully applied", file=sys.stderr)
            restart = True
        if self.dry and self.options.scale != 3 and not self.options.trim:
            self.cmd.note("if display scale requires a restart:")
            restart = True
        if restart:
            self.vm.shutdown(run, self.options.shutdown_timeout)
            run = normal(after=run)
            self.vm.unlock(run)
        if self.options.scale == 1:
            self.vm.guest_tool(run, "guest-1x-logo.py", str(self.vm.cid))


SELF_CLI = (*PYTHON, WORKSPACE / "toolchain/run-swift.py",
            WORKSPACE / "build/swiftpm/out/Products/Debug-windows-x86_64/vphone-cli.exe")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default=os.environ.get("DEVICE", DEVICE))
    parser.add_argument("--ios", default=os.environ.get("IOS", IOS))
    parser.add_argument("--iphone", "--ipsw", default=os.environ.get("IPSW_PATH") or os.environ.get("IPSW_URL"),
                        help="iPhone IPSW path or URL")
    parser.add_argument("--cloudos", default=os.environ.get("CLOUDOS_IPSW_PATH") or os.environ.get("CLOUDOS_IPSW_URL"),
                        help="cloudOS IPSW path or URL")
    parser.add_argument("--library", type=Path, default=Path(os.environ.get("VSETUP_DEVICES", DEVICES)))
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--name", default=os.environ.get("NAME"))
    location.add_argument("--vm-dir", type=Path)
    parser.add_argument("--scale", type=int, choices=(1, 2, 3), default=os.environ.get("SCALE", "1"))
    parser.add_argument("--cid", type=int, default=os.environ.get("CID", "3"))
    parser.add_argument("--cache", type=Path, default=Path(os.environ.get("VSETUP_CACHE", WORKSPACE / "cache")))
    parser.add_argument("--rom-dir", type=Path, default=WORKSPACE / "roms/pinned")
    parser.add_argument("--gpu-driver-bundle", type=Path, default=os.environ.get("GPU_DRIVER_BUNDLE"))
    parser.add_argument("--idevicerestore", dest="restore_exe", type=Path,
                        default=os.environ.get("VPHONE_IDEVICERESTORE") or WORKSPACE / "build/windows-restore/idevicerestore.exe")
    parser.add_argument("--through", choices=STEPS, default="booted", help="stop after recording this step")
    parser.add_argument("--keep-artifacts", action="store_true", help="retain the full restore tree after CFW")
    # An erase restore takes about 45 minutes on a TCG host (2717 s observed); keep twice that.
    parser.add_argument("--restore-timeout", type=int, default=5400)
    parser.add_argument("--boot-timeout", type=int, default=os.environ.get("VPHONE_FIRST_BOOT_TIMEOUT", "1800"))
    parser.add_argument("--shutdown-timeout", type=int, default=os.environ.get("VPHONE_SHUTDOWN_TIMEOUT", "600"))
    parser.add_argument("--migration-timeout", type=int, default=os.environ.get("VPHONE_MIGRATION_TIMEOUT", "0"))
    parser.add_argument("--trim", action="store_true", default=os.environ.get("TRIM") == "1")
    parser.add_argument("--no-window", action="store_true")
    parser.add_argument("--list", action="store_true", help="list the pinned Windows pairing")
    parser.add_argument("--dry-run", action="store_true", help="print the plan without writing or running commands")
    args = parser.parse_args()
    if args.list:
        print(f"{DEVICE} iOS {IOS} (23G90), cloudOS 26.4 (23E5207q)")
        return
    if sys.platform != "win32" and not args.dry_run:
        parser.error("native Windows is required")
    if (args.device, args.ios) != (DEVICE, IOS) and not args.iphone:
        parser.error("non-default device or iOS requires an explicit --iphone IPSW path or URL")
    if args.ios.startswith("27.") and args.scale == 1:
        print("warning: iOS 27 does not go below 2x; using scale 2", file=sys.stderr)
        args.scale = 2
    if not 3 <= args.cid < (1 << 32) - 1:
        parser.error("--cid must be between 3 and 4294967294")
    if min(args.restore_timeout, args.boot_timeout, args.shutdown_timeout) <= 0 or args.migration_timeout < 0:
        parser.error("timeouts must be positive (migration permits 0 for unlimited)")
    name = args.name or f"vphone-{args.device.replace(',', '-')}-{args.ios.replace('.', '')}"
    if not args.vm_dir and (Path(name).name != name or name.startswith(".")):
        parser.error("--name must be a VM directory name, not a path; use --vm-dir for paths")
    args.vm = (args.vm_dir or args.library / name).resolve()
    if not args.vm.name or args.vm.name.startswith("."):
        parser.error("the VM directory name must not start with '.'")
    args.cache = args.cache.resolve()
    args.rom_dir = args.rom_dir.resolve()
    args.restore_exe = args.restore_exe.resolve()
    if args.gpu_driver_bundle:
        args.gpu_driver_bundle = args.gpu_driver_bundle.resolve()
    args.first_boot_check = os.environ.get("VPHONE_FIRST_BOOT_CHECK")
    if args.first_boot_check and not (Path(args.first_boot_check).is_absolute()
                                      and Path(args.first_boot_check).is_file()):
        parser.error("VPHONE_FIRST_BOOT_CHECK must name an absolute executable file")
    try:
        creator = Creator(args)
        print(f"VM: {args.vm} ({args.device}, iOS {args.ios}, scale {args.scale}x, CID {args.cid})", flush=True)
        creator.loop()
        if args.dry_run:
            print("Dry run complete; no commands executed.")
        else:
            print(f"Creation complete through {args.through}: {args.vm}")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"error: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "interrupted; re-run to resume\n")


if __name__ == "__main__":
    main()
