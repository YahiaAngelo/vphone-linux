#!/usr/bin/env python3
"""Write an empty vresearch101 bundle with a 64 GiB sparse disk.

Usage: make-bundle.py VM_DIR [DEVICE_ID [SCALE]] [--rom-dir DIR]

The default device is iPhone17,3. With --rom-dir the bundle also receives
OpenAVB.bin and OpenSEP.bin and can be started in DFU. ZERO_DISK=0 skips
creating the three storage files (dry-run validation).
"""
import argparse
import json
import os
import plistlib
import shutil
import sys
import uuid
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
parser.add_argument("vm", type=Path)
parser.add_argument("device", nargs="?", default="iPhone17,3")
parser.add_argument("scale", nargs="?", type=float, default=1.0)
parser.add_argument("--rom-dir", type=Path, help="directory containing OpenAVB.bin and OpenSEP.bin")
args = parser.parse_args()
vm, device = args.vm, args.device
if not vm.name or vm.name.startswith("."):
    parser.error("the VM's directory name must not start with '.'")
roms = ("OpenAVB.bin", "OpenSEP.bin")
if args.rom_dir:
    for name in roms:
        if not (args.rom_dir / name).is_file():
            parser.error(f"missing ROM: {args.rom_dir / name}")
ecid = uuid.uuid4().int >> 17 & (1 << 63) - 1

screen = [1290, 2796, 460, 3.0]
data_path = Path(__file__).resolve().parent.parent / "data" / "compatibility.json"
try:
    devices = json.load(open(data_path))["devices"]
    for dev in devices:
        if dev["id"] == device and dev.get("screen"):
            screen = dev["screen"]
            break
except (OSError, KeyError, json.JSONDecodeError):
    pass

vm.mkdir(parents=True, exist_ok=True)
storage = (("Disk.img", 64 << 30), ("nvram.bin", 33570816), ("SEPStorage", 512 << 10))
create_storage = os.environ.get("ZERO_DISK") != "0"
if args.rom_dir:
    # Unlike Linux setup's caller, standalone creation owns the complete bundle.
    names = ("config.plist", "ecid", "gfx-res", "gfx-res.3x", *roms)
    if create_storage:
        names += tuple(name for name, _ in storage)
    for name in names:
        if os.path.lexists(vm / name):
            parser.error(f"refusing to replace {vm / name}")
    for name in roms:
        with (args.rom_dir / name).open("rb") as source, (vm / name).open("xb") as target:
            shutil.copyfileobj(source, target)
plistlib.dump({
    "schemaVersion": 2,
    "platformType": "vresearch101",
    "cpuCount": 8,
    "memorySize": 8 * 2**30,
    "screenConfig": {
        "width": screen[0], "height": screen[1],
        "pixelsPerInch": screen[2], "scale": screen[3],
    },
    "romImages": {"avpBooter": "OpenAVB.bin", "avpSEPBooter": "OpenSEP.bin"},
    # vphone-cli 2.13's manifest requires the storage names and the network config (its MAC
    # stays empty until the first boot), and reads the guest's product type from it.
    "diskImage": "Disk.img",
    "nvramStorage": "nvram.bin",
    "sepStorage": "SEPStorage",
    "networkConfig": {"mode": "nat", "macAddress": ""},
    "guestProductType": device,
    "machineIdentifier": plistlib.dumps({"ECID": ecid}, fmt=plistlib.FMT_BINARY),
}, open(os.path.join(vm, "config.plist"), "wb"))
open(os.path.join(vm, "ecid"), "w").write("0x%x\n" % ecid)

def make_storage(path, size):
    with path.open("xb") as f:
        if sys.platform != "win32":
            f.truncate(size)
            return

        import ctypes
        from ctypes import wintypes
        import msvcrt

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = msvcrt.get_osfhandle(f.fileno())
        set_sparse = kernel.DeviceIoControl
        set_sparse.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        )
        set_sparse.restype = wintypes.BOOL
        returned = wintypes.DWORD()
        fsctl_set_sparse = 0x900C4
        if not set_sparse(handle, fsctl_set_sparse, None, 0, None, 0,
                          ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())

        # The Windows CRT truncate path can explicitly write zeros even on a sparse file.
        # Move the Windows file pointer and set EOF instead; this leaves an unallocated hole.
        seek = kernel.SetFilePointerEx
        seek.argtypes = (wintypes.HANDLE, ctypes.c_longlong, ctypes.c_void_p, wintypes.DWORD)
        seek.restype = wintypes.BOOL
        set_end = kernel.SetEndOfFile
        set_end.argtypes = (wintypes.HANDLE,)
        set_end.restype = wintypes.BOOL
        if not seek(handle, size, None, 0) or not set_end(handle):
            raise ctypes.WinError(ctypes.get_last_error())


if create_storage:
    for name, size in storage:
        make_storage(vm / name, size)

# The display scale (1 | 2 | 3) lowers the guest's render scale below the
# panel's native one (tools/display-scale.py patches the LLB's display-scale
# to it); the host's window then shows the same UI points at fewer pixels.
# The device's screen is the native panel [w, h, ppi, native-scale]; the
# render size is the UI points (native / native scale) times the flag.
flag = args.scale
native_w, native_h, _ppi, native_scale = screen[0], screen[1], screen[2], screen[3]
# Exact points: iOS picks a device's own layout by its screen size in points, and a rounded
# size gets the generic iPhone one (docs/ADVANCED.md, "Display scale").
render_w = round(native_w / native_scale * flag)
render_h = round(native_h / native_scale * flag)
with open(os.path.join(vm, "gfx-res"), "w") as f:
    f.write(f"{render_w}x{render_h}\n")
# The native size, which tools/set-scale.sh derives every scale from.
with open(os.path.join(vm, "gfx-res.3x"), "w") as f:
    f.write(f"{native_w}x{native_h}\n")

print(f"bundle ready: {vm} (ECID 0x{ecid:x}, screen {native_w}x{native_h} "
      f"native @{native_scale}x, flag {flag}x -> render {render_w}x{render_h})")
