#!/usr/bin/env python3
"""Create and first-boot a Warwin phone bundle with the staged native Windows tools.

Runs from the developer checkout or from the packaged app (Warwin.exe runs it for a new user):
tools/warwin_paths.py says where the tools, downloads and caches are. Apple's firmware and the
VPhone release are downloaded on demand into the downloads folder (resumable, size- and
SHA-256-checked); a pinned file already there (e.g. copied in by hand) is verified and reused.
Each finished step is recorded in the phone's .create-state; running again resumes."""
import argparse
from contextlib import contextmanager
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
from urllib.parse import urlsplit
import urllib.request
import zipfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from windows_setup import (Commands, DEVICES, PYTHON, REPO, SETUP, TOOLS, VM, command_text, read_steps)
from windows_vm import CLANG64, INFERNO_MUX, QEMU, restore_tree
from warwin_paths import (APFS_TOOLS, DOWNLOADS, PACKAGED, RCODESIGN, RESTORE_EXE, ROMS as ROM_DIR, SETUP_CACHE,
                          SEVEN_ZIP, vphone_cli, workspace_path)

# The default pairing; setup/data/compatibility.json lists the others (`--list`).
DEVICE = "iPhone17,3"
IOS = "26.6.2"
COMPATIBILITY = SETUP / "data/compatibility.json"
# Windows reuses Apple's prelinked vphone600 kernels. GPU pins identify the
# exact driver from each image, not just its iPhoneOS platform version.
CLOUDOS = "26.4-23E5207q"
# cloudOS build -> (IPSW size, IPSW SHA-256 / Apple CDN ID, GPU module SHA-1).
CLOUD_IMAGES = {
    CLOUDOS: (1199454323, "c0ecdb4b310cf5239ab2b248dd3098eec297dc5aa3bbe6ada27273262b0b8b64",
              "b5d95b3886dfcfdeb45de7d60124697bd4916109"),
    "26.1-23B85": (935422803, "399b664dd623358c3de118ffc114e42dcd51c9309e751d43bc949b98f4e31349",
                   "f329249717b85e89c877fcb5fd40dc0289777ed9"),
    "26.2-23C55": (935734220, "0cb00f22e0f7a8b33995b49b2bdca77f781ed6093a09c570ac21b0f012bab908",
                   "be9b54528b216677e609ce3555786fcef0b5a37c"),
    "26.3-23D129": (1149944064, "edc92b58ab7e2f207a6407fd0a0e1a60f7d43bf9d93325bf6d3db3e154ee5525",
                   "b011d6dd1ddc1410d6179e80d41d90d0de69ed5f"),
    # Driver only: this image has no vphone600 boot components.
    "18.6-22G86": (423845112, "8b2181f68080c42ae57bb8bf516715841060ee3aaf8c0ff06e1cf627169ef574",
                   "5075e4283260d761f98b314eb77fbebbcad68602"),
}
CLOUDOS_CDN = "https://updates.cdn-apple.com/private-cloud-compute/"
# iPhone IPSW filename -> (size, SHA-256, Apple CDN URL). The firmware is
# never redistributed. Other restores come from vphone-cli's catalog.
PINNED = {
    "iPhone17,3_26.6.2_23G90_Restore.ipsw": (
        11254382122, "8c730c684c00c0f149d6654cdbbdab29be2ace8dc3a79dac8582f098245aaae1",
        "https://updates.cdn-apple.com/2026SummerFCS/29d685ce-f70d-45a0-9823-b1cd115f3927/"
        "iPhone17,3_26.6.2_23G90_Restore.ipsw"),
    "iPhone17,3_27.0.1_24A446_Restore.ipsw": (
        12343857610, "fc87bb9da8c03d0154d87531950f4a170195f6663ee5208653fa7a26bafb9469",
        "https://updates.cdn-apple.com/2026FallFCS/38dca0ee-bb5d-4132-ad13-62d57bcd6d32/"
        "iPhone17,3_27.0.1_24A446_Restore.ipsw"),
    "iPhone17,3_26.5_23F77_Restore.ipsw": (
        11119681311, "0cd766b0e03cb3fd015b98ece0cacf3e2b2001b2b2038dcd64dfb679f6d73acb",
        "https://updates.cdn-apple.com/2026SpringFCS/fullrestores/122-63074/5E6B4A05-BDBC-45FE-9606-22B8F4315989/"
        "iPhone17,3_26.5_23F77_Restore.ipsw"),
    # Apple CDN restores indexed by IPSW Downloads, not in the vphone-cli catalog.
    "iPhone17,3_18.6_22G86_Restore.ipsw": (
        9808998443, "7951ad882416581d98935c788f27afbdd2e62eebbabe309bf3dc3d413132a4e5",
        "https://updates.cdn-apple.com/2025SummerFCS/fullrestores/082-98952/853D36FA-A5F4-4B75-B5F3-8D38430F6132/"
        "iPhone17,3_18.6_22G86_Restore.ipsw"),
    "iPhone17,3_18.6.1_22G90_Restore.ipsw": (
        9808983128, "1756725779f11c2d4aa7a2a06b879e974984eace9cb85332dbb19872111905fa",
        "https://updates.cdn-apple.com/2025SummerFCS/fullrestores/093-07229/D567EFF0-6D62-461A-9F66-B2EAE22C2DD8/"
        "iPhone17,3_18.6.1_22G90_Restore.ipsw"),
}
# The lowest display scale a pairing's iOS renders correctly (compatibility.json's notes).
MIN_SCALE = {"iPhone19,4": 3}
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
# The device and iOS a creation was started with ("iPhone17,3 27.0.1"); a resumed run keeps them.
PAIRING = ".create-pairing"
BUNDLE = "AppleParavirtGPUMetalIOGPUFamily.bundle"
MODULE = "AppleParavirtGPUMetalIOGPUFamily"
GPU_FILES = (MODULE, "Info.plist", "_CodeSignature/CodeResources")
GPU_PATH = Path("Volume1/System/Library/Extensions") / BUNDLE
GIGALOCKER_SH = '''x=; for n in 1 2 3 4 5 6 7; do t=$(/System/Library/Filesystems/apfs.fs/apfs.util -p /dev/disk1s$n 2>/dev/null); [ "$t" = xART ] && x=/dev/disk1s$n; done
[ -n "$x" ] || x=/dev/disk1s3
/sbin/mount_apfs "$x" /mnt7 2>/dev/null
if [ -f /mnt7/AA.gl ]; then
  out=$(/usr/libexec/seputil --gigalocker-init /mnt7 2>&1)
  case $out in *"doesn't exist"*) want=${out#*Gigalocker file (}; want=${want%%)*}; mv /mnt7/AA.gl "$want" && echo "gigalocker: AA.gl -> $want";; esac
fi
true'''


def setup_progress(text):
    if os.environ.get("WARWIN_SETUP_PROGRESS") == "1":
        print(f"setup-progress: {text}", flush=True)


def digest(path, algorithm, label=None):
    """The file's hex digest; with label, prints `verify: ...` progress lines while hashing."""
    h = hashlib.new(algorithm)
    meter = Meter("verify", label, path.stat().st_size) if label else None
    with path.open("rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
            if meter:
                meter.update(f.tell())
    if meter:
        meter.update(path.stat().st_size, final=True)
    return h.hexdigest()


def gb(n):
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def duration(seconds):
    seconds = round(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600} h {seconds % 3600 // 60} min"
    return f"{seconds // 60} min {seconds % 60} s" if seconds >= 60 else f"{seconds} s"


class Meter:
    """`download: NAME 1.2 of 11.3 GB (10%), 24 MB/s, 7 min left` lines, at most every 2 s."""

    def __init__(self, verb, label, total, done=0):
        self.verb, self.label, self.total = verb, label, total
        self.start, self.base, self.last = time.monotonic(), done, 0.0

    def update(self, done, final=False):
        now = time.monotonic()
        if not final and now - self.last < 2:
            return
        self.last = now
        rate = (done - self.base) / max(now - self.start, 1e-3)
        text = f"{self.verb}: {self.label} {gb(done)}"
        if self.total:
            text += f" of {gb(self.total)} ({100 * done // self.total}%)"
            if self.verb == "verify" and rate > 0 and done < self.total and os.environ.get("WARWIN_SETUP_PROGRESS") == "1":
                text += f", about {duration((self.total - done) / rate)} left"
        if self.verb == "download" and rate > 0:
            text += f", {rate / 1e6:.1f} MB/s"
            if self.total and done < self.total:
                left = (self.total - done) / rate
                text += f", {left / 60:.0f} min left" if left >= 90 else f", {left:.0f} s left"
        print(text, flush=True)


def download(url, path, size, sha256, label):
    """Downloads url to path through path.part, continuing a partial .part with an HTTP range
    request and retrying network errors; the result must have `size` bytes and the SHA-256.
    The SHA-256 is computed as the bytes arrive (a continued .part's earlier bytes are read once
    first), so a finished download is not read again. A .part that fails the check is deleted
    (the next run starts over)."""
    part = path.with_name(path.name + ".part")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        # An interrupted copy continues; a full-size one is checked like a finished download.
        if not part.exists() and path.stat().st_size <= size:
            path.replace(part)
        else:
            print(f"  [setup] preserved a wrong-size {path.name}: {preserve(path)}", flush=True)
    if part.is_file() and part.stat().st_size > size:
        print(f"  [setup] preserved an oversized download: {preserve(part)}", flush=True)
    host = urlsplit(url).hostname
    failures = 0
    # SHA-256 of the .part's first `hashed` bytes.
    sha, hashed = hashlib.sha256(), 0
    while (done := part.stat().st_size if part.is_file() else 0) < size:
        headers = {"User-Agent": "Warwin"}
        if done:
            headers["Range"] = f"bytes={done}-"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as reply:
                if done and reply.status != 206:
                    done = 0          # the server ignored the range: start over
                if done:
                    print(f"download: {label}: continuing at {gb(done)}", flush=True)
                meter = Meter("download", label, size, done)
                if sha256 and hashed != done:
                    sha, hashed = hashlib.sha256(), 0
                    if done:
                        with part.open("rb") as earlier:
                            check = Meter("verify", f"{label} (downloaded part)", done)
                            while hashed < done and (chunk := earlier.read(min(8 << 20, done - hashed))):
                                sha.update(chunk)
                                hashed += len(chunk)
                                check.update(hashed)
                            check.update(hashed, final=True)
                with part.open("r+b" if done else "wb") as out:
                    out.seek(done)
                    out.truncate()
                    while chunk := reply.read(1 << 20):
                        out.write(chunk)
                        if sha256 and hashed == done:
                            sha.update(chunk)
                            hashed += len(chunk)
                        done += len(chunk)
                        if done > size:
                            raise ValueError(f"{url} sent more than the expected {size} bytes")
                        meter.update(done)
                        failures = 0
                meter.update(done, final=True)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and done == size:
                break
            if exc.code < 500 and exc.code not in (408, 429):
                raise RuntimeError(f"{host} refused the download of {label} (HTTP {exc.code})") from exc
            failures += 1
            reason = f"HTTP {exc.code}"
        except (OSError, http.client.HTTPException) as exc:
            failures += 1
            reason = getattr(exc, "reason", None) or exc
        else:
            if done >= size:
                continue
            failures += 1
            reason = "the connection closed early"
        if failures > 8:
            raise RuntimeError(f"cannot download {label} from {host} ({reason}); check the internet "
                               "connection and run again: the download continues where it stopped")
        delay = min(60, 5 * failures)
        print(f"download: {label}: {reason}; retrying in {delay} s", flush=True)
        time.sleep(delay)
    if sha256 and hashed == size and part.stat().st_size == size:
        actual = sha.hexdigest()
        print(f"verify: {label} SHA-256 computed while downloading", flush=True)
    else:
        actual = digest(part, "sha256", label) if sha256 else None
    if sha256 and actual != sha256:
        part.unlink()
        raise ValueError(f"the download of {label} is damaged (its SHA-256 differs from the pinned one); "
                         "it was deleted, run again to download it again")
    part.replace(path)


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


def pairings():
    """Standard iPhone/iPad pairings whose boot and graphics images Windows can stage."""
    data = json.loads(COMPATIBILITY.read_text(encoding="utf-8"))
    names = {d["id"]: d.get("name", d["id"]) for d in data["devices"]}
    return [dict(p, deviceName=names.get(p["device"], p["device"])) for p in data["pairings"]
            if p.get("ipsw") and p.get("preset") == "standard" and p.get("cloudOS") in CLOUD_IMAGES
            and p.get("gpuCloudOS", p["cloudOS"]) in CLOUD_IMAGES and p["cloudOS"] != "18.6-22G86"
            and not p.get("unsupported") and not p.get("requiresMacBuilder")
            and p["device"].startswith(("iPhone", "iPad"))]


def tested(pairing):
    if pairing.get("windowsTested"):
        return "tested on Windows"
    if pairing.get("windowsOnly"):
        return "experimental on Windows"
    if pairing.get("linuxTested"):
        return "tested on Linux, not yet on Windows"
    return "tested on macOS only"


def min_scale(device, ios):
    """iOS 27 does not go below 2x; some devices need their 3x."""
    return max(MIN_SCALE.get(device, 1), 2 if int(ios.split(".")[0]) >= 27 else 1)


def list_pairings(choices, tsv):
    if tsv:
        # For Warwin.exe: device, its name, iOS version, build, tested, 1 for the default.
        for p in choices:
            print("\t".join((p["device"], p["deviceName"], p["osVersion"], p["build"], tested(p),
                             "1" if (p["device"], p["osVersion"]) == (DEVICE, IOS) else "0")))
        return
    print("Windows iOS choices; * is the default:")
    for p in choices:
        mark = "*" if (p["device"], p["osVersion"]) == (DEVICE, IOS) else " "
        scale = min_scale(p["device"], p["osVersion"])
        print(f"  {mark} --device {p['device']:<11} --ios {p['osVersion']:<7} {p['deviceName']:<20} "
              f"build {p['build']:<9} cloudOS {p['cloudOS']:<14} {tested(p)}"
              + (f"; {scale}x display or larger" if scale > 1 else ""))


def catalog_url(cli, env, device, name):
    """Apple's URL of the restore IPSW `name` in vphone-cli's firmware catalog, or None."""
    out = subprocess.run([*cli, "fw", "catalog", "--json", "--device", device], capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=600, env=env)
    if out.returncode or "{" not in out.stdout:
        raise RuntimeError(f"vphone-cli fw catalog failed: {(out.stderr or out.stdout).strip()[-300:]}")
    data = json.loads(out.stdout[out.stdout.index("{"):])
    for entry in (data, *data.get("devices", ())):
        for pairing in entry.get("pairings", ()):
            url = (pairing.get("ios") or {}).get("url", "")
            if urlsplit(url).path.rsplit("/", 1)[-1] == name:
                return url
    return None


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
        self.cli = vphone_cli(PYTHON)
        self.release = self.cache / "vphone-release" / RELEASE
        self.resources = self.release / RESOURCE_DIR
        self.gpu_sha1 = CLOUD_IMAGES[options.gpu_cloudos][2]
        gpu_root = self.cache if options.gpu_cloudos == CLOUDOS else self.cache / "gpu-drivers" / options.gpu_cloudos
        self.gpu_cache = gpu_root / BUNDLE
        self.env = dict(os.environ, PATH=os.pathsep.join((str(CLANG64), os.environ.get("PATH", ""))))
        self.env["VPHONE_PYTHON"] = sys.executable
        self.env["VPHONE_LINUX_ROOT"] = str(REPO)
        self.env["VPHONE_ROOT"] = str(self.cache)
        self.env.setdefault("VPHONE_RCODESIGN", str(RCODESIGN))
        self.env.setdefault("VPHONE_WINAPFS_BUILD", str(APFS_TOOLS))
        self.env.setdefault("VPHONE_APFS_SFTP_SERVER", str(APFS_TOOLS / "apfs-sftp-server.exe"))
        if PACKAGED:
            # The packaged tools carry their DLLs beside them; temporary files stay in the cache.
            self.env.setdefault("VPHONE_CLANG64_BIN", str(APFS_TOOLS))
            tmp = self.cache / "tmp"
            if not self.dry:
                tmp.mkdir(parents=True, exist_ok=True)
            self.env.update(TMP=str(tmp), TEMP=str(tmp), TMPDIR=str(tmp))
        self.work = self.path / ".cfw-work"
        self.image_tried = False      # static_gpu runs at most once per run
        self.inputs = {key: self.resolve_ipsw(key, getattr(options, key)) for key in ("iphone", "cloudos")}
        self.gpu_input = (self.inputs["cloudos"] if options.gpu_cloudos == options.cloudos_build else
                          self.resolve_ipsw("gpu", None))

    def loop(self):
        gfx, gfx3 = self.path / "gfx-res", self.path / "gfx-res.3x"
        if not self.dry and gfx.is_file() and gfx3.is_file():
            # The bundle's display scale: its render height against the 3x panel's (config.plist's
            # "scale" is the panel's native scale, 3 at every display scale).
            height = int(gfx.read_text(encoding="ascii").strip().split("x")[1])
            height3 = int(gfx3.read_text(encoding="ascii").strip().split("x")[1])
            scale = round(height * 3 / height3)
            if scale != self.options.scale:
                raise ValueError(f"existing bundle display scale {scale} does not match --scale "
                                 f"{self.options.scale}; pass the bundle's scale")
        # The 1x boot-logo helper (guest-1x-logo.py) needs no Pillow: it falls back to the stdlib.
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
        total = 0.0
        for step in STEPS[:STEPS.index(self.options.through) + 1]:
            if step in self.steps:
                self.cmd.note(f"{step} (already done)")
                continue
            print(f"==> {step}", flush=True)
            started = time.monotonic()
            try:
                getattr(self, step.replace("-", "_"))()
                self.mark(step)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
                raise RuntimeError(f"{step} failed after {duration(time.monotonic() - started)}: {exc}\n"
                                   f"Re-run the same command to resume: {self.state}") from exc
            seconds = time.monotonic() - started
            total += seconds
            if not self.dry:
                self.cmd.note(f"{step} took {duration(seconds)}")
                # Per-step wall times (step, seconds, finish time), appended by every run.
                with (self.path / ".create-times").open("a", encoding="ascii", newline="\n") as f:
                    f.write(f"{step}\t{seconds:.0f}\t{time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
        if total and not self.dry:
            self.cmd.note(f"this run's steps took {duration(total)}")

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
        tools = [p for p in self.cli if isinstance(p, Path)]
        for path in (*tools, QEMU, self.options.restore_exe, INFERNO_MUX / "muxd.py", SEVEN_ZIP):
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
        self.cmd.note(f"check Windows' OpenSSH client {ssh}")
        if not self.dry and not ssh.is_file():
            raise ValueError(f"Windows' OpenSSH client is missing ({ssh}): add \"OpenSSH Client\" in Settings > "
                             "System > Optional features, then run again")
        for path in (APFS_TOOLS / "apfs-inject.exe", Path(self.env["VPHONE_APFS_SFTP_SERVER"]),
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
        self.cmd.note(f"record {self.options.device} iOS {self.options.ios} in {self.path / PAIRING}")
        if not self.dry:
            (self.path / PAIRING).write_text(f"{self.options.device} {self.options.ios}\n", encoding="ascii",
                                             newline="\n")

    def resolve_ipsw(self, key, value):
        """(path, URL or None, bytes or None, SHA-256 or None, catalog) of one IPSW input. A
        listed restore that is not pinned has no URL yet (catalog True): fetch_ipsw finds it in
        vphone-cli's firmware catalog when it has to download it."""
        if key == "iphone":
            name = self.options.ipsw
            size, sha256, pinned_url = PINNED.get(name, (None, None, None))
        else:
            build = self.options.cloudos_build if key == "cloudos" else self.options.gpu_cloudos
            name = f"cloudOS-{build}.ipsw"
            size, sha256, _ = CLOUD_IMAGES[build]
            pinned_url = CLOUDOS_CDN + sha256
        if value and urlsplit(value).scheme not in ("https", "http"):
            path = Path(value).resolve()
            return (path, None, *((size, sha256) if path.name == name else (None, None)), False)
        if value and value != pinned_url:
            remote_name = urlsplit(value).path.rsplit("/", 1)[-1]
            if not remote_name.lower().endswith(".ipsw"):
                remote_name = f"{key}-{hashlib.sha256(value.encode()).hexdigest()[:12]}.ipsw"
            return (DOWNLOADS / remote_name, value, *((size, sha256) if remote_name == name else (None, None)),
                    False)
        return DOWNLOADS / name, pinned_url, size, sha256, not pinned_url

    def fetch_ipsw(self, path, url, size, sha256, catalog):
        if catalog and (self.dry or not existing(path)):
            self.cmd.note(f"find {path.name} in vphone-cli's firmware catalog (Apple's download URL)")
            if self.dry:
                url = f"<catalog URL of {path.name}>"
            else:
                url = catalog_url(self.cli, self.env, self.options.device, path.name)
                if not url:
                    raise ValueError(f"vphone-cli's firmware catalog has no {path.name}; pass --iphone with "
                                     "its URL or path")
        if url and size is None and not self.dry:
            # An unpinned URL: the server's length.
            try:
                with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=15) as reply:
                    if reply.headers.get("Content-Length", "").isdigit():
                        size = int(reply.headers["Content-Length"])
            except OSError as exc:
                raise RuntimeError(f"cannot reach {urlsplit(url).hostname}: {exc}") from exc
            if size is None:
                raise ValueError(f"{url} reports no size; download it yourself and pass its path")
        complete = existing(path) and (size is None or path.stat().st_size == size)
        if url and (self.dry or not complete):
            self.cmd.note(f"download {url} into {path}")
            if not self.dry:
                download(url, path, size, sha256, path.name)
        elif sha256:
            # A pinned file already in place (an earlier run's, or one copied in by hand).
            self.cmd.note(f"verify SHA-256 {sha256}  {path}")
            if not self.dry and complete and digest(path, "sha256", path.name) != sha256:
                raise ValueError(f"{path} is not Apple's {path.name} (SHA-256 differs); delete it and run "
                                 "again to download it")
        self.cmd.note(f"verify IPSW {path} ({size or 'any'} bytes and readable ZIP BuildManifest)")
        if not self.dry:
            if not existing(path) or (size is not None and path.stat().st_size != size):
                raise ValueError(f"{path}: missing IPSW or wrong size (expected {size} bytes)")
            with zipfile.ZipFile(path) as z:
                plistlib.loads(z.read("BuildManifest.plist"))

    def firmware(self):
        cloudos, iphone = self.inputs["cloudos"], self.inputs["iphone"]
        # Most useful on a cold cache: independent Apple requests can fill the link while the
        # smaller cloudOS download is still in flight. Keep cached inputs on the normal schedule
        # to avoid contending for the same disk while verifying, and never write one path twice.
        def cold(spec):
            path, url, size, _, catalog = spec
            return (url or catalog) and (not existing(path) or size is not None and path.stat().st_size != size)

        overlap = (os.environ.get("WARWIN_SETUP_PARALLEL") == "1" and
                   iphone[0] not in (cloudos[0], self.gpu_input[0]) and
                   (self.dry or cold(iphone) and cold(cloudos)))

        def fetch_cloudos():
            self.fetch_ipsw(*cloudos)
            if self.options.gpu_cloudos != self.options.cloudos_build and not self.find_gpu():
                self.fetch_ipsw(*self.gpu_input)

        if self.dry:
            if overlap:
                self.cmd.note("begin the iOS download in parallel with cloudOS")
            fetch_cloudos()
            self.fetch_ipsw(*iphone)
            self.early_inputs()
            return
        failure = []

        def fetch():
            try:
                self.fetch_ipsw(*iphone)
            except BaseException as exc:  # re-raised below, on the main thread
                failure.append(exc)

        # A daemon thread: Ctrl+C/Ctrl+Break ends the process and leaves a resumable .part.
        thread = threading.Thread(target=fetch, name="iphone-ipsw", daemon=True)
        if not overlap:
            fetch_cloudos()
        thread.start()
        if overlap:
            fetch_cloudos()
        self.early_inputs()
        while thread.is_alive():
            thread.join(0.5)          # short joins keep Ctrl+C/Ctrl+Break responsive
        if failure:
            raise failure[0]

    def early_inputs(self):
        """Host-only inputs of later steps, made while the iOS IPSW downloads: the GPU driver
        (gpu-driver) and the VPhone release resources (prepare). A failure is left to its step."""
        if not self.options.gpu_driver_bundle and not self.find_gpu():
            self.gpu_from_image()
        try:
            self.ensure_resources()
        except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
            self.cmd.note(f"release resources not fetched yet ({exc}); the prepare step retries")

    def valid_gpu(self, path):
        return all(existing(path / file) for file in GPU_FILES) and digest(path / MODULE, "sha1") == self.gpu_sha1

    def find_gpu(self):
        override = self.options.gpu_driver_bundle
        if override:
            candidates = [override]
        else:
            candidates = [self.gpu_cache]
            if self.options.gpu_cloudos == CLOUDOS:
                candidates.append(self.cache / "vphone-release" / BUNDLE)
                # Reuse the output of an existing native stock restore, not its restored disk.
                if build := workspace_path("build"):
                    candidates.extend(p / "drivers" / GPU_PATH for p in
                                      build.glob("windows-stock-cloudos-restore-*") if p.is_dir())
        for path in candidates:
            if self.valid_gpu(path):
                return path
        if override and not self.dry:
            raise ValueError(f"{override}: expected the complete {self.options.gpu_cloudos} GPU bundle "
                             f"(module SHA-1 {self.gpu_sha1})")
        return None

    def promote_gpu(self, path):
        if path == self.gpu_cache:
            return
        self.gpu_cache.parent.mkdir(parents=True, exist_ok=True)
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
                   f"--logfile={log}", self.gpu_input[0])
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
        self.cmd.run(SEVEN_ZIP, "x", stock.path / "Disk.img", f"-o{dest}", GPU_PATH.as_posix(), "-r", "-y")
        bundle = dest / GPU_PATH
        self.cmd.note(f"verify GPU module SHA-1 {self.gpu_sha1}: {bundle / MODULE}")
        if not self.dry:
            if not self.valid_gpu(bundle):
                raise ValueError(f"stock driver from {work} does not match expected build")
            self.promote_gpu(bundle)
            shutil.rmtree(work)

    def image_key(self, path):
        """The `encryption_key` an AEA archive carries in its authenticated prologue (PCC images
        such as this cloudOS do), as vphone-cli takes it, or None. A wrong key fails the
        archive's HMAC check when decrypting."""
        with path.open("rb") as f:
            head = f.read(12)
            if len(head) != 12 or head[:4] != b"AEA1":
                raise ValueError(f"{path.name} is not an AEA archive")
            size = int.from_bytes(head[8:12], "little")
            data = f.read(size)
        fields, offset = {}, 0
        while offset + 4 <= len(data):
            length = int.from_bytes(data[offset:offset + 4], "little")
            if length <= 4 or offset + length > len(data):
                break
            key, _, value = data[offset + 4:offset + length].partition(b"\0")
            fields[key] = value
            offset += length
        key = fields.get(b"encryption_key", b"").decode("ascii", "replace")
        if len(key) == 64 and all(c in "0123456789abcdefABCDEF" for c in key):
            return f"hex:{key}"
        return None

    def static_gpu(self):
        """Reads the GPU driver straight from the cloudOS IPSW's System volume image (an AEA-
        encrypted raw APFS container that carries its own key), no VM: the bundle a stock restore
        installs is byte-identical. False when the image has no embedded key."""
        if self.dry:
            return self.read_gpu_image(self.cache / "stock-cloudos-image")
        self.drop_interrupted_extractions()
        self.cache.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="stock-cloudos-image-", dir=self.cache))
        try:
            return self.read_gpu_image(work)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def read_gpu_image(self, work):
        setup_progress("Reading Apple's GPU driver from cloudOS")
        ipsw = self.gpu_input[0]
        disk = work / "System.dmg"
        if self.dry:
            self.cmd.note(f"copy the System volume image (BuildManifest OS) out of {ipsw}; if it is AEA "
                          f"with an embedded key, decrypt it into {disk}")
            self.cmd.run(*self.cli, "fw", "aea-decrypt", "-i", work / "<OS image>.aea", "-o", disk,
                         "--key-value", "hex:<embedded key>", env=self.env)
        else:
            with zipfile.ZipFile(ipsw) as z:
                manifest = plistlib.loads(z.read("BuildManifest.plist"))
                images = {i["Manifest"]["OS"]["Info"]["Path"] for i in manifest["BuildIdentities"]
                          if "OS" in i["Manifest"]}
                if len(images) != 1:
                    raise ValueError(f"the cloudOS BuildManifest names {len(images)} System volume images")
                image = images.pop()
                source = work / Path(image).name
                self.cmd.note(f"copy the System volume image {image} out of {ipsw.name}")
                with z.open(image) as src, source.open("wb") as dst:
                    shutil.copyfileobj(src, dst, 8 << 20)
            if source.suffix == ".aea":
                key = self.image_key(source)
                if not key:
                    self.cmd.note(f"{image} carries no key; its driver needs a stock restore")
                    return False
                # Checks every segment's HMAC: a wrong key or a damaged image fails here.
                self.cmd.run(*self.cli, "fw", "aea-decrypt", "-i", source, "-o", disk, "--key-value", key,
                             env=self.env)
                source.unlink()
            else:
                source.rename(disk)
        dest = work / "drivers"
        self.cmd.run(SEVEN_ZIP, "x", "-tapfs", disk, f"-o{dest}", f"System/Library/Extensions/{BUNDLE}", "-r", "-y")
        bundle = dest / "System/Library/Extensions" / BUNDLE
        self.cmd.note(f"verify GPU module SHA-1 {self.gpu_sha1}: {bundle / MODULE}")
        if not self.dry:
            if not self.valid_gpu(bundle):
                raise ValueError(f"the GPU driver in {ipsw.name} does not match the expected build")
            self.promote_gpu(bundle)
        return True

    def gpu_from_image(self):
        """static_gpu once per run, a failure only noted: True when it cached the driver."""
        if self.image_tried:
            return False
        self.image_tried = True
        try:
            return self.static_gpu()
        except (OSError, ValueError, KeyError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
            self.cmd.note(f"could not read the GPU driver from the cloudOS image: {exc}")
            return False

    def gpu_driver(self):
        if gpu := self.find_gpu():
            self.cmd.note(f"using verified cached GPU bundle: {gpu}")
            if not self.dry and not self.options.gpu_driver_bundle:
                self.promote_gpu(gpu)
            return
        if self.gpu_from_image() and not self.dry:
            return
        self.cmd.note("extracting the GPU driver from a stock cloudOS restore" +
                      (" if reading the image fails" if self.dry else ""))
        if self.dry:
            self.extract_gpu(self.cache / "stock-cloudos-example")
        else:
            self.drop_interrupted_extractions()
            min_space(self.cache)
            self.cache.mkdir(parents=True, exist_ok=True)
            self.extract_gpu(Path(tempfile.mkdtemp(prefix="stock-cloudos-", dir=self.cache)))

    def drop_interrupted_extractions(self):
        """An interrupted extraction leaves its temporary folder, and maybe its VM, behind."""
        for old in self.cache.glob("stock-cloudos-*"):
            if not old.is_dir():
                continue
            run = old / "dfu"
            if (run / "state.json").is_file() and not (run / "stopped").exists():
                self.cmd.tool("windows_vm.py", "stop", run)
            self.cmd.note(f"remove an interrupted GPU-driver extraction: {old}")
            shutil.rmtree(old)

    def ensure_resources(self):
        if all(existing(self.resources / name) for name in RESOURCES):
            self.cmd.note(f"using cached release resources: {self.resources}")
            return
        archive = DOWNLOADS / RELEASE_ZIP
        if self.dry or not (existing(archive) and archive.stat().st_size == RELEASE_SIZE):
            self.cmd.note(f"download {RELEASE_URL} into {archive}")
            if not self.dry:
                download(RELEASE_URL, archive, RELEASE_SIZE, RELEASE_SHA256, RELEASE_ZIP)
        else:
            self.cmd.note(f"verify SHA-256 {RELEASE_SHA256}  {archive}")
            if digest(archive, "sha256") != RELEASE_SHA256:
                raise ValueError(f"{archive}: SHA-256 differs from the official {RELEASE} asset; delete it and "
                                 "run again to download it")
        self.cmd.note(f"extract {RESOURCE_DIR} from {archive} into {self.release}")
        if self.dry:
            return
        self.release.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="release-", dir=self.release.parent) as tmp:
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
        setup_progress("Unpacking the restore images and staging the GPU driver")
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
        setup_progress("Applying the virtual iPhone's boot patches")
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
        setup_progress("Connecting to the phone in restore mode")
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
        cryptex = None
        try:
            cryptex = self.start_cryptex_decrypt()
            self.cmd.tool("windows_vm.py", "wait", run, "dfu")
            self.cmd.tool("restore-windows.py", run, "--debug", "--timeout", str(self.options.restore_timeout),
                          "--idevicerestore", self.options.restore_exe)
            if not self.dry:
                finished.touch()
        finally:
            try:
                self.vm.stop(run)
            finally:
                self.finish_cryptex_decrypt(cryptex)

    def cryptex_image(self):
        """The restore tree's SystemOS cryptex (iPhone-BuildManifest's Cryptex1,SystemOS), which only
        `cfw install` reads: the restore's own identity installs no cryptex."""
        tree = restore_tree(self.path)
        manifest = plistlib.loads((tree / "iPhone-BuildManifest.plist").read_bytes())
        paths = {i["Manifest"]["Cryptex1,SystemOS"]["Info"]["Path"] for i in manifest["BuildIdentities"]
                 if "Cryptex1,SystemOS" in i["Manifest"]}
        restored = plistlib.loads((tree / "BuildManifest.plist").read_bytes())
        if len(paths) != 1 or any("Cryptex1,SystemOS" in i["Manifest"] for i in restored["BuildIdentities"]):
            return None
        return tree / paths.pop()

    def start_cryptex_decrypt(self):
        """Decrypts the SystemOS cryptex beside the restore tree while the VM restores, so `cfw
        install` finds it already plain (as after `restore --offline`) instead of decrypting it
        itself; vphone-cli fetches its key from Apple's key service as cfw install would. Returns
        (process, output, image, log) or None; a failure leaves the decryption to cfw install."""
        if self.dry:
            self.cmd.note("while the VM restores: vphone-cli fw aea-decrypt the SystemOS cryptex, then replace "
                          "the encrypted image in the restore tree (cfw install reads a plain one as is)")
            return None
        try:
            image = self.cryptex_image()
            if not image or image.suffix != ".aea" or not image.is_file():
                return None
            with image.open("rb") as f:
                if f.read(4) != b"AEA1":
                    return None
        except (OSError, KeyError, ValueError, plistlib.InvalidFileException) as exc:
            self.cmd.note(f"not decrypting the SystemOS cryptex early: {exc}")
            return None
        output = image.with_name(f".{image.name}.plain")
        log = self.path / ".cryptex-decrypt.log"
        argv = (*self.cli, "fw", "aea-decrypt", "-i", image, "-o", output)
        self.cmd.note(f"{command_text(argv)} (background, during the restore; log {log})")
        with log.open("wb") as out:
            process = subprocess.Popen(argv, cwd=REPO, env=self.env, stdin=subprocess.DEVNULL, stdout=out,
                                       stderr=subprocess.STDOUT, creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        return process, output, image, log

    def finish_cryptex_decrypt(self, cryptex):
        if not cryptex:
            return
        process, output, image, log = cryptex
        try:
            if process.poll() is None and (self.path / ".restore-finished").is_file():
                self.cmd.note("waiting for the SystemOS cryptex decryption to finish")
                process.wait()
            if process.poll() == 0 and output.is_file():
                # The plain image keeps the encrypted image's name, as `restore --offline` leaves
                # it; cfw install tells the two apart by the AEA1 magic.
                output.replace(image)
                self.cmd.note(f"SystemOS cryptex decrypted in place: {image}")
                return
            self.cmd.note(f"SystemOS cryptex not decrypted early (see {log}); cfw install decrypts it")
        finally:
            if process.poll() is None:
                # The restore failed or was interrupted. In a checkout vphone-cli runs under
                # run-swift.py, so end the whole process tree.
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
                process.wait()
            try:
                output.unlink(missing_ok=True)
            except OSError as exc:
                self.cmd.note(f"could not remove {output}: {exc}")

    def tree_mode(self, mode, staging, ramdisk=None):
        paths = ("--sshrd", staging / "out" / ramdisk, "--sshroot", staging / "ssh-root",
                 "--stock-rtsc", staging / f"stock-{ramdisk}.trustcache") if mode == "ssh" else ()
        self.cmd.tool("restore-tree-mode.py", self.path.parent, self.path.name, mode,
                      *paths, "--vc", command_text(self.cli), env=self.env)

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
        setup_progress("Preparing the installed system volumes")
        self.ssh(run, GIGALOCKER_SH, timeout=60)
        self.ssh(run, "/usr/bin/mount_filesystems && /sbin/mount", timeout=1800)
        env = dict(self.env, VPHONE_WINDOWS_RUN=str(run), VPHONE_ECID=self.ecid() if not self.dry else "")
        # The installer accepts standalone mux overrides; always bind by supervisor state here.
        for key in ("VPHONE_MUX_ADDRESS", "USBMUXD_SOCKET_ADDRESS"):
            env.pop(key, None)
        self.cmd.note(f"VPHONE_WINDOWS_RUN={run}; CFW resource directory: {self.resources}")
        setup_progress("Installing the cryptex trees and Warwin's guest helpers")
        if not self.dry:
            self.work.mkdir(exist_ok=True)
        self.cmd.run(*self.cli, "cfw", "install", "-l", self.path.parent, self.path.name, "--keep-artifacts",
                     "--resources", self.resources, "--work-parent", self.work, env=env, cwd=self.resources)
        setup_progress("Flushing and unmounting the system volumes")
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
                self.ensure_resources()
            ramdisk = "RestoreRamDisk.dmg"
            if not self.dry:
                with (restore_tree(self.path) / "BuildManifest.plist").open("rb") as f:
                    manifest = plistlib.load(f)
                ramdisk = Path(__import__("restore-tree-mode").component_path(manifest, "RestoreRamDisk")).name
            self.cmd.note(f"using stock SSHRD staging under {staging}")
            if self.dry or not ((staging / "ssh-root.tar").is_file()
                                 and (staging / "ssh-root/usr/local/bin/dropbear").is_file()):
                if not self.dry:
                    for path in (staging / "ssh-root.tar", staging / "ssh-root"):
                        if path.exists():
                            self.cmd.note(f"preserved incomplete SSH stage: {preserve(path)}")
                self.cmd.tool("ssh-ramdisk-windows.py", "--runs", staging, "stage", env=self.env)
            if self.dry or not (staging / "out" / ramdisk).is_file():
                self.cmd.tool("ssh-ramdisk-windows.py", "--runs", staging, "build", self.path.parent,
                              self.path.name, env=self.env)
            if self.dry:
                self.tree_mode("ssh", staging, ramdisk)
                self.cmd.tool("nvram-autoboot.py", nvram, "--auto-boot", "false")
            else:
                with offline(self.path):
                    self.tree_mode("ssh", staging, ramdisk)
                    self.cmd.tool("nvram-autoboot.py", nvram, "--auto-boot", "false")
            run = self.vm.next_run("recovery")
            setup_progress("Booting the maintenance ramdisk")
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
        setup_progress("Finalizing the boot snapshot and display settings")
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
        early = os.environ.get("WARWIN_SETUP_EARLY_SKIP") == "1" and not self.options.first_boot_check
        status = {}
        skip_written = False
        setup_progress("Waiting for iOS to finish migrating data")
        if self.dry:
            self.vm.rpc(run, "setup.status")
            self.cmd.note("repeat setup.status until data_migration_done is true")
            if early:
                self.cmd.note("during migration, try to write Setup Assistant preferences without a respring")
        else:
            if early:
                try:
                    status = self.vm.rpc(run, "setup.status", timeout=10)
                    if status.get("data_migration_done") is False and status.get("running") is False:
                        reply = self.vm.rpc(run, "setup.skip", timeout=10, force=True)
                        skip_written = (reply.get("pending") is False and reply.get("running") is False and
                                        reply.get("respring") == {"restarted": False, "reason": "data_migration_pending"})
                except (OSError, ValueError, KeyError) as exc:
                    self.cmd.note(f"early Setup Assistant skip did not confirm success: {exc}")

            def migrated(remaining):
                nonlocal status
                status = self.vm.rpc(run, "setup.status", timeout=min(120, remaining))
                return status.get("data_migration_done") is True

            self.vm.wait_until(run, "first-boot data migration", self.options.migration_timeout,
                               migrated, 2 if early else 30)
        if self.options.first_boot_check:
            self.cmd.run(self.options.first_boot_check, self.path, str(self.vm.cid),
                         env={**self.env, "VSOCK_UDS": str(self.vm.socket_for(run))})
        if not (skip_written and status.get("pending") is False and status.get("running") is False):
            setup_progress("Finishing Setup Assistant")
            self.vm.rpc(run, "setup.skip", force=True)
        else:
            self.cmd.note("Setup Assistant stayed skipped after migration; SpringBoard did not need a restart")
        setup_progress("Unlocking the iPhone")
        self.vm.unlock(run)
        self.vm.network(run)
        setup_progress("Applying the iPhone's display and lock settings")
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
            setup_progress("Restarting to apply the guest settings")
            self.vm.shutdown(run, self.options.shutdown_timeout)
            run = normal(after=run)
            self.vm.unlock(run)
        if self.options.scale == 1:
            self.vm.guest_tool(run, "guest-1x-logo.py", str(self.vm.cid))


def interrupted(*_):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default=os.environ.get("DEVICE"),
                        help=f"the device to emulate (default {DEVICE}; see --list)")
    parser.add_argument("--ios", default=os.environ.get("IOS"), help=f"the iOS version (default {IOS}; see --list)")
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
    parser.add_argument("--cache", type=Path, default=Path(os.environ.get("VSETUP_CACHE", SETUP_CACHE)))
    parser.add_argument("--rom-dir", type=Path, default=ROM_DIR)
    parser.add_argument("--gpu-driver-bundle", type=Path, default=os.environ.get("GPU_DRIVER_BUNDLE"))
    parser.add_argument("--idevicerestore", dest="restore_exe", type=Path,
                        default=os.environ.get("VPHONE_IDEVICERESTORE") or RESTORE_EXE)
    parser.add_argument("--through", choices=STEPS, default="booted", help="stop after recording this step")
    parser.add_argument("--keep-artifacts", action="store_true", help="retain the full restore tree after CFW")
    # An erase restore takes about 45 minutes on a TCG host (2717 s observed); keep twice that.
    parser.add_argument("--restore-timeout", type=int, default=5400)
    parser.add_argument("--boot-timeout", type=int, default=os.environ.get("VPHONE_FIRST_BOOT_TIMEOUT", "1800"))
    parser.add_argument("--shutdown-timeout", type=int, default=os.environ.get("VPHONE_SHUTDOWN_TIMEOUT", "600"))
    parser.add_argument("--migration-timeout", type=int, default=os.environ.get("VPHONE_MIGRATION_TIMEOUT", "0"))
    parser.add_argument("--trim", action="store_true", default=os.environ.get("TRIM") == "1")
    parser.add_argument("--no-window", action="store_true")
    parser.add_argument("--list", action="store_true", help="list the devices and iOS versions Windows creates")
    parser.add_argument("--tsv", action="store_true", help="with --list: tab-separated lines for Warwin.exe")
    parser.add_argument("--dry-run", action="store_true", help="print the plan without writing or running commands")
    args = parser.parse_args()
    choices = pairings()
    if args.list:
        list_pairings(choices, args.tsv)
        return
    if sys.platform != "win32" and not args.dry_run:
        parser.error("native Windows is required")
    name = args.name or f"vphone-{(args.device or DEVICE).replace(',', '-')}-{(args.ios or IOS).replace('.', '')}"
    if not args.vm_dir and (Path(name).name != name or name.startswith(".")):
        parser.error("--name must be a VM directory name, not a path; use --vm-dir for paths")
    args.vm = (args.vm_dir or args.library / name).resolve()
    # A started creation continues with its own device and iOS (Warwin.exe resumes without them).
    recorded = args.vm / PAIRING
    if recorded.is_file():
        device, ios = recorded.read_text(encoding="ascii").split()
        if (args.device or device, args.ios or ios) != (device, ios):
            parser.error(f"{args.vm} is being created as {device} iOS {ios}; pass those or another --name")
        args.device, args.ios = device, ios
    args.device, args.ios = args.device or DEVICE, args.ios or IOS
    pairing = next((p for p in choices if (p["device"], p["osVersion"]) == (args.device, args.ios)), None)
    if not pairing and not args.iphone:
        parser.error(f"Windows does not create {args.device} iOS {args.ios} (see --list); pass --iphone with "
                     "an IPSW path or URL to try another restore")
    if pairing and not pairing.get("windowsTested"):
        print(f"warning: {args.device} iOS {args.ios} is {tested(pairing)}", file=sys.stderr)
    args.ipsw = pairing["ipsw"] if pairing else None
    args.cloudos_build = pairing["cloudOS"] if pairing else CLOUDOS
    args.gpu_cloudos = pairing.get("gpuCloudOS", args.cloudos_build) if pairing else args.cloudos_build
    if args.scale < (low := min_scale(args.device, args.ios)):
        print(f"warning: {args.device} iOS {args.ios} needs a {low}x display or larger; using scale {low}",
              file=sys.stderr)
        args.scale = low
    if not 3 <= args.cid < (1 << 32) - 1:
        parser.error("--cid must be between 3 and 4294967294")
    if min(args.restore_timeout, args.boot_timeout, args.shutdown_timeout) <= 0 or args.migration_timeout < 0:
        parser.error("timeouts must be positive (migration permits 0 for unlimited)")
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
    # Warwin.exe stops a creation with Ctrl+Break: finish like Ctrl+C, stopping setup VMs on the way out.
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, interrupted)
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
