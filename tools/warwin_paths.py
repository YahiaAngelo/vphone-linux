"""Where Warwin's parts live, for the developer checkout and for the packaged app alike.

Developer checkout (`D:\\warwin\\dev\\warwin\\tools\\warwin_paths.py`):
    WORKSPACE = dev\\           QEMU from dev\\build\\qemu-pvg, its DLLs from dev\\toolchain\\msys64\\clang64\\bin
Packaged app (`D:\\warwin\\Warwin\\runtime\\warwin\\tools\\warwin_paths.py`):
    RUNTIME = Warwin\\runtime\\  QEMU and its DLLs in runtime\\qemu\\

Phones (VM bundles): $WARWIN_PHONES, else the app's `phones\\` folder (Warwin\\phones, next to the dev
folder in a developer setup), else dev\\vms. $WARWIN_QEMU selects another QEMU build for every boot.
"""
import os
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
SCRIPTS = TOOLS.parent                       # the checkout, or runtime\warwin in the app
PACKAGED = SCRIPTS.parent.name.lower() == "runtime" and (SCRIPTS.parent / "qemu").is_dir()

if PACKAGED:
    RUNTIME = SCRIPTS.parent
    APP = RUNTIME.parent
    WORKSPACE = None
    QEMU_DIR = RUNTIME / "qemu"
    DLL_DIR = QEMU_DIR
else:
    RUNTIME = None
    WORKSPACE = SCRIPTS.parent                # dev\
    APP = WORKSPACE.parent / "Warwin"
    QEMU_DIR = WORKSPACE / "build/qemu-pvg"
    DLL_DIR = WORKSPACE / "toolchain/msys64/clang64/bin"

QEMU = Path(os.environ.get("WARWIN_QEMU") or QEMU_DIR / "qemu-system-aarch64.exe")


def phones():
    """The folder of VM bundles."""
    if os.environ.get("WARWIN_PHONES"):
        return Path(os.environ["WARWIN_PHONES"])
    if PACKAGED or (APP / "phones").is_dir():
        return APP / "phones"
    return WORKSPACE / "vms"


def workspace_path(relative):
    """A developer-workspace path (restore and firmware tooling); None in the packaged app."""
    return WORKSPACE / relative if WORKSPACE else None


def gpu_cache():
    """Where reims-vgpu keeps compiled shaders and pipelines ($WARWIN_CACHE, else the app's cache)."""
    return Path(os.environ.get("WARWIN_CACHE") or APP / "cache")
