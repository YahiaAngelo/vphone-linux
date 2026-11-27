"""Where Warwin's parts live, for the developer checkout and for the packaged app alike.

Developer checkout (`D:\\warwin\\dev\\warwin\\tools\\warwin_paths.py`):
    WORKSPACE = dev\\           QEMU from dev\\build\\qemu-pvg, its DLLs from dev\\toolchain\\msys64\\clang64\\bin;
                               phone-creation tools from dev\\build, dev\\toolchain, dev\\vendor, dev\\roms
Packaged app (`D:\\warwin\\Warwin\\runtime\\warwin\\tools\\warwin_paths.py`):
    RUNTIME = Warwin\\runtime\\  QEMU and its DLLs in runtime\\qemu\\; the phone-creation tools in
                               runtime\\create\\ (tools/package-app.py lays it out)

Phones (VM bundles): $WARWIN_PHONES, else the app's `phones\\` folder (Warwin\\phones, next to the dev
folder in a developer setup), else dev\\vms. $WARWIN_QEMU selects another QEMU build for every boot.
Downloads (Apple firmware, the VPhone release): Warwin\\downloads (dev\\firmware in a checkout).
Creation caches: Warwin\\cache\\setup (dev\\cache in a checkout).
"""
import os
from pathlib import Path
import sys

TOOLS = Path(__file__).resolve().parent
SCRIPTS = TOOLS.parent                       # the checkout, or runtime\warwin in the app
PACKAGED = SCRIPTS.parent.name.lower() == "runtime" and (SCRIPTS.parent / "qemu").is_dir()

if PACKAGED:
    RUNTIME = SCRIPTS.parent
    APP = RUNTIME.parent
    WORKSPACE = None
    QEMU_DIR = RUNTIME / "qemu"
    DLL_DIR = QEMU_DIR
    VUSB_USBIP = TOOLS / "vusb-usbip.exe"
    CREATE = RUNTIME / "create"
    # Each executable has the DLLs it loads beside it.
    VPHONE_CLI = (CREATE / "vphone-cli/vphone-cli.exe",)
    RESTORE_EXE = CREATE / "restore/idevicerestore.exe"
    RESTORE_DLLS = (CREATE / "restore",)
    BIN = CREATE / "bin"
    SEVEN_ZIP = BIN / "7z.exe"
    RCODESIGN = BIN / "rcodesign.exe"
    APFS_TOOLS = BIN                         # apfs-inject.exe, apfs-sftp-server.exe
    ROMS = CREATE / "roms"
    INFERNO_MUX = CREATE / "inferno-muxd"
    DOWNLOADS = APP / "downloads"
    SETUP_CACHE = APP / "cache/setup"
else:
    RUNTIME = None
    WORKSPACE = SCRIPTS.parent                # dev\
    APP = WORKSPACE.parent / "Warwin"
    QEMU_DIR = WORKSPACE / "build/qemu-pvg"
    DLL_DIR = WORKSPACE / "toolchain/msys64/clang64/bin"
    VUSB_USBIP = WORKSPACE / "build/vusb-usbip/release/vusb-usbip.exe"
    CREATE = None
    # run-swift.py puts the Swift runtime and codec DLLs on PATH.
    VPHONE_CLI = (WORKSPACE / "toolchain/run-swift.py",
                  WORKSPACE / "build/swiftpm/out/Products/Debug-windows-x86_64/vphone-cli.exe")
    RESTORE_EXE = WORKSPACE / "build/windows-restore/idevicerestore.exe"
    RESTORE_DLLS = (WORKSPACE / "build/windows-recovery", WORKSPACE / "toolchain/restore/bin", DLL_DIR)
    BIN = None
    SEVEN_ZIP = DLL_DIR / "7z.exe"
    RCODESIGN = WORKSPACE / "toolchain/rcodesign/bin/rcodesign.exe"
    APFS_TOOLS = SCRIPTS / ".build/windows-apfs"
    ROMS = WORKSPACE / "roms/pinned"
    INFERNO_MUX = WORKSPACE / "vendor/inferno-muxd"
    DOWNLOADS = WORKSPACE / "firmware"
    SETUP_CACHE = WORKSPACE / "cache"

QEMU = Path(os.environ.get("WARWIN_QEMU") or QEMU_DIR / "qemu-system-aarch64.exe")


def vphone_cli(python=(sys.executable, "-B", "-u")):
    """The vphone-cli command line: the packaged exe, or run-swift.py's wrapper in a checkout."""
    return VPHONE_CLI if PACKAGED else (*python, *VPHONE_CLI)


def phones():
    """The folder of VM bundles."""
    if os.environ.get("WARWIN_PHONES"):
        return Path(os.environ["WARWIN_PHONES"])
    if PACKAGED or (APP / "phones").is_dir():
        return APP / "phones"
    return WORKSPACE / "vms"


def workspace_path(relative):
    """A developer-workspace path (build outputs reused when present); None in the packaged app."""
    return WORKSPACE / relative if WORKSPACE else None


def gpu_cache():
    """Where reims-vgpu keeps compiled shaders and pipelines ($WARWIN_CACHE, else the app's cache)."""
    return Path(os.environ.get("WARWIN_CACHE") or APP / "cache")
