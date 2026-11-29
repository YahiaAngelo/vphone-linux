#!/usr/bin/env python3
"""Run a vresearch101 bundle with native Windows QEMU in the foreground."""

import argparse
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys

# The embedded Windows Python ignores the script directory on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from warwin_paths import gpu_cache


def port(value):
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("port must be in 1–65535")
    return number


def bundle_file(vm, name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
        raise ValueError(f"invalid bundle filename: {name!r}")
    path = vm / name
    if not path.is_file() or path.resolve().parent != vm:
        raise ValueError(f"missing local bundle file: {path}")
    return name


def save_mac(vm, config):
    """A random locally administered unicast MAC, saved as config.plist's networkConfig.macAddress."""
    octets = bytearray(os.urandom(6))
    octets[0] = (octets[0] & 0xFE) | 0x02
    mac = ":".join(f"{b:02x}" for b in octets)
    path = vm / "config.plist"
    raw = path.read_bytes()
    config.setdefault("networkConfig", {"mode": "nat"})["macAddress"] = mac
    fmt = plistlib.FMT_BINARY if raw.startswith(b"bplist") else plistlib.FMT_XML
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(plistlib.dumps(config, fmt=fmt))
    tmp.replace(path)
    return mac


def host_audio(value):
    """WARWIN_HOST_AUDIO, the guest speaker on Windows: unset or 0 adds no sound device; 1 or
    wasapi plays through WASAPI to the default output device (following it when it changes);
    dsound uses QEMU's DirectSound backend instead. The guest gets one output stream only, so
    the host microphone is never opened. Returns the -audiodev value, or None."""
    if value in (None, "", "0"):
        return None
    backend = {"1": "wasapi", "wasapi": "wasapi", "dsound": "dsound"}.get(value)
    if backend is None:
        raise ValueError(f"WARWIN_HOST_AUDIO must be 0, 1, wasapi or dsound, not {value!r}")
    return f"{backend},id=warwin-audio"


def qemu_command(options):
    vm = options.vm
    config = plistlib.loads((vm / "config.plist").read_bytes())
    if config["platformType"] != "vresearch101":
        raise ValueError("config.plist is not a vresearch101 bundle")
    ecid = int((vm / "ecid").read_text(encoding="ascii").strip(), 16)
    if not 0 < ecid < 1 << 64 or ecid != plistlib.loads(config["machineIdentifier"])["ECID"]:
        raise ValueError("ecid does not match the VM's machineIdentifier")
    disk = bundle_file(vm, config["diskImage"])
    nvram = bundle_file(vm, config["nvramStorage"])
    sep = bundle_file(vm, config["sepStorage"])
    avp = bundle_file(vm, config["romImages"]["avpBooter"])
    sep_rom = bundle_file(vm, config["romImages"]["avpSEPBooter"])
    if (vm / "Disk.qcow2").exists():
        raise ValueError("the Windows launcher accepts raw bundles, not a Disk.qcow2 overlay")
    # SMP (as run-vphone.sh's) overrides the bundle's vCPU count for an experiment.
    cpus = int(os.environ.get("SMP") or config["cpuCount"])
    memory_mib, extra = divmod(config["memorySize"], 1 << 20)
    if cpus < 1 or memory_mib < 1 or extra:
        raise ValueError("config.plist requires positive cpuCount and memorySize in whole MiB")
    memory = f"{memory_mib}M"
    machine = f"vresearch101,ecid=0x{ecid:x},sep-rom={sep_rom}"
    graphics = []
    if not options.no_gfx:
        width_height = (vm / "gfx-res").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[1-9][0-9]*x[1-9][0-9]*", width_height):
            raise ValueError("gfx-res must contain WIDTHxHEIGHT")
        machine += f",gfx-device=apple-gfx-mmio,gfx-modes={width_height}@60,memory-backend=shared"
        graphics = [
            "-object", f"memory-backend-ram,id=shared,size={memory},share=on",
            "-device", "qemu-xhci,id=input",
            "-device", "usb-kbd,bus=input.0,port=1",
            "-device", "usb-hub,bus=input.0,port=2,nonremovable=1",
            "-device", "usb-touchscreen,bus=input.0,port=2.1",
        ]
    # Match the Linux launcher's cache for full iOS boots. Restore does not need it.
    tb_size = os.environ.get("TB_SIZE", "2048" if graphics else "0")
    command = [str(options.qemu), "-machine", machine, "-accel", f"tcg,tb-size={tb_size}",
               "-smp", f"{cpus},maxcpus={cpus + 1}", "-m", memory,
               "-nodefaults", "-display", "none", "-monitor", "none", "-serial", "stdio",
               "-bios", avp, *graphics,
               "-drive", f"file={nvram},if=pflash,format=raw,offset=16384",
               "-drive", f"file={disk},if=pflash,format=raw",
               "-drive", f"file={disk},if=none,id=root-pci,format=raw",
               # DumpPanic clears the saved panic header via discard on the AUX drive.
               "-drive", f"file={nvram},if=none,id=aux-pci,format=raw,offset=16384,discard=unmap",
               "-drive", f"file={sep},if=none,id=sep-storage,format=raw"]
    network = config.get("networkConfig", {})
    normal = bool(options.vsock_uds or options.vsock_tcp_port)
    nat = normal and network.get("mode", "nat") != "off"
    # Normal boots only (the ones with vphoned's vsock); DFU, restore and the SSH ramdisk stay as verified.
    audio = host_audio(os.environ.get("WARWIN_HOST_AUDIO")) if normal else None
    if nat or audio:
        # vresearch101's MSI frame starts at SPI 32, on the PCIe INTx lines (SPIs 0x20-0x2f);
        # the NIC only comes up with the MSI vectors moved clear of them (INTIDs 80-143).
        command[2] += ",msi-base-spi=48"
    if nat:
        # NAT through QEMU's user-mode network on the standard virtio NIC
        # (1af4:1041) that Virtualization.framework presents and AppleVirtIONetwork binds. The
        # MAC is kept in config.plist, as vphone-cli does, so the guest sees one interface.
        mac = network.get("macAddress") or save_mac(vm, config)
        command += ["-netdev", "user,id=net0",
                    "-device", f"vresearch-virtio-net-pci,netdev=net0,mac={mac}"]
    if options.qmp_port:
        command += ["-qmp", f"tcp:127.0.0.1:{options.qmp_port},server=on,wait=off"]
    if options.vusb_port:
        command += ["-chardev", f"socket,id=vusb,host=127.0.0.1,port={options.vusb_port},server=on,wait=off",
                    "-global", "vresearch-vusb.chardev=vusb"]
    if normal:
        # Userspace virtio-vsock (vphoned on port 1339). Host side: Firecracker's
        # "CONNECT <port>\n" -> "OK <n>\n" on the Unix socket and/or loopback TCP port;
        # tools/vsock-uds-connect.py speaks it.
        vsock = f"virtio-vsock-uds-pci,guest-cid={options.cid}"
        if options.vsock_uds:
            vsock += ",uds-path=" + str(options.vsock_uds).replace(",", ",,")
        if options.vsock_tcp_port:
            vsock += f",tcp-port={options.vsock_tcp_port}"
        command += ["-device", vsock]
        if os.environ.get("WARWIN_HOST_BATTERY") == "1":
            command += ["-device", "vresearch-battery-pci"]
        if audio:
            # The guest's VPhoneVirtIOSound HAL plugin publishes it as the iPhone speaker.
            command += ["-audiodev", audio, "-device", "virtio-sound-pci,audiodev=warwin-audio,streams=1"]
    return command


def display_scale(vm):
    """The bundle's display scale (1-3), from gfx-res against its 3x size in gfx-res.3x."""
    def width(name, default):
        try:
            return int((vm / name).read_text(encoding="ascii").split("x")[0])
        except (OSError, ValueError):
            return default
    return max(1, min(3, round(3 * width("gfx-res", 1290) / width("gfx-res.3x", 1290))))


def qemu_env(options, base):
    """QEMU's environment: `base` plus the launcher defaults (an existing value wins)."""
    env = dict(base, REIMS_VGPU_WINDOW="0" if options.headless or options.no_gfx else "1")
    # A supervisor can opt in with its own QEMU name; never reuse an inherited session.
    env.pop("WARWIN_WINDOW_SESSION", None)
    # The window is just "Warwin for Windows" with Warwin's icon (title bar and taskbar);
    # the controls are listed in the README, not the title.
    env.setdefault("REIMS_VGPU_WINDOW_TITLE", "Warwin for Windows")
    env.setdefault("REIMS_VGPU_SIM_TITLE_HINT", "0")
    icon = Path(__file__).resolve().parent.parent / "app/assets/warwin.png"
    if icon.is_file():
        env.setdefault("REIMS_VGPU_WINDOW_ICON", str(icon))
    # Match vresearch101's builtin input topology without enabling the other
    # QEMU defaults. The guest sees port 2 as the internal touchscreen hub.
    env.setdefault("VPHONE_XHCI_NONREMOVABLE", "0x1fe")
    # Poll the boot keyboard every 125 us instead of 8 ms: key presses reach iOS in ~0.1 ms
    # instead of ~60 ms (docs/PERFORMANCE.md, input). VPHONE_KBD_FAST_POLL=0 restores the 8 ms interval.
    env.setdefault("VPHONE_KBD_FAST_POLL", "1")
    # Keep each touch contact's start and end when the HID poller catches up after a stall, so a
    # two-finger drag from the bottom edge no longer falls back to Home (false Home 2/2 boots off,
    # 0/2 on; normal Home, Back, Control Center unchanged). VPHONE_TOUCH_PRESERVE_EDGES=0 turns it off.
    env.setdefault("VPHONE_TOUCH_PRESERVE_EDGES", "1")
    # The TCG switches run-vphone.sh sets (docs/PERFORMANCE.md, "Launcher switches"):
    # 16 KiB target pages with the page-count range-flush check, checked cross-page links,
    # inline return-address prefetch, and broadcast TLB flushes as a barrier. Each one's
    # documented off value restores QEMU's behaviour for an A/B comparison.
    for name, value in (("VPHONE_TARGET_PAGE_BITS", "14"), ("VPHONE_TLB_RANGE_PAGES", "1"),
                        ("VPHONE_XPAGE_LINKS", "1"), ("VPHONE_RET_PREFETCH", "2"),
                        ("QEMU_TLB_UNSYNCED", "2")):
        env.setdefault(name, value)
    # Windows TCG: synchronous exceptions and ERET without the BQL when no EL-change hook needs it,
    # and cross-vCPU TLB work done lazily inside the running vCPU's loop. Same-session A/B (two holds,
    # both orders): guestbench 7.26 vs 8.16 s median, warm Settings ~57 vs ~51 fps, Home ~43 vs ~33 fps,
    # checksums equal (docs/PERFORMANCE.md). Each switch's 0 restores QEMU's behaviour.
    for name, value in (("VPHONE_EXC_NOBQL", "1"), ("VPHONE_LAZY_WORK", "128"), ("VPHONE_WORK_IN_LOOP", "1")):
        env.setdefault(name, value)
    # NVIDIA otherwise keeps the GPU at idle clocks between the guest's bursts (P5, 300-870 MHz);
    # this asks the driver to hold clocks while the window presents, without admin rights or
    # driver settings (docs/PERFORMANCE.md, Windows host). About 40 W instead of 23 W while
    # drawing; REIMS_VGPU_LOW_LATENCY_BOOST=0 turns it off.
    env.setdefault("REIMS_VGPU_LOW_LATENCY_BOOST", "1")
    # reims-vgpu keeps its translated shaders and pipeline records under $HOME/.cache. Pin them
    # to Warwin's own cache folder, so a caller's HOME (or none) never starts a cold cache.
    cache = gpu_cache()
    cache.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(cache)
    if not options.no_gfx and display_scale(options.vm) >= 2:
        # At 2x and 3x the GPU is bound by reading guest-RAM surfaces over PCIe: keep textures in
        # VRAM and recopy only the pages the guest wrote (QEMU's TCG dirty log). Measured 3x
        # Settings 25.6 -> 40.3 fps; at 1x the guest is the limit and it cost 7-23% (PERFORMANCE.md).
        env.setdefault("REIMS_VGPU_EXACT", "host_page_textures")
    if not options.no_gfx and "REIMS_VGPU_CENSUS_DIR" not in env:
        # As on Linux: a degradation reims-vgpu would die at is recorded and relayed, so one
        # app's use of an unmodelled Metal corner costs an inexact frame, not the VM.
        census = options.vm / ".windows-census"
        census.mkdir(exist_ok=True)
        env["REIMS_VGPU_CENSUS_DIR"] = str(census)
    return env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vm", type=Path)
    parser.add_argument("--qemu", type=Path, required=True, help="graphics-capable qemu-system-aarch64.exe")
    parser.add_argument("--qmp-port", type=port, help="listen for QMP on loopback")
    parser.add_argument("--vusb-port", type=port, help="listen for DFU/recovery USB on loopback")
    parser.add_argument("--vsock-uds", type=Path, metavar="PATH",
                        help="add virtio-vsock with its host side on this Unix socket "
                             "(guest-to-host port P connects to PATH_P)")
    parser.add_argument("--vsock-tcp-port", type=port, metavar="PORT",
                        help="add virtio-vsock with its host side on 127.0.0.1:PORT")
    parser.add_argument("--cid", type=int, default=3, help="guest CID for virtio-vsock (default 3)")
    display = parser.add_mutually_exclusive_group()
    display.add_argument("--headless", action="store_true", help="keep the GPU attached without opening a window")
    display.add_argument("--no-gfx", action="store_true", help="omit the GPU for stock firmware restore")
    options = parser.parse_args()
    if sys.platform != "win32":
        parser.error("use run-vphone.sh on Linux")
    ports = [p for p in (options.qmp_port, options.vusb_port, options.vsock_tcp_port) if p is not None]
    if len(ports) != len(set(ports)):
        parser.error("QMP, VUSB and vsock must use different ports")
    if not 3 <= options.cid < 0xFFFFFFFF:
        parser.error("--cid must be in 3–4294967294")
    import msvcrt

    try:
        options.vm = options.vm.resolve(strict=True)
        if options.vsock_uds:
            # QEMU runs inside the bundle: pass an absolute path.
            options.vsock_uds = options.vsock_uds.resolve()
            options.vsock_uds.parent.mkdir(parents=True, exist_ok=True)
        options.qemu = options.qemu.resolve(strict=True)
        command = qemu_command(options)
        env = qemu_env(options, os.environ)
        with (options.vm / ".windows-qemu.lock").open("a+b") as lock:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise ValueError("cannot lock the bundle; it may be running in another launcher") from error
            with subprocess.Popen(command, cwd=options.vm, env=env) as qemu:
                while True:
                    try:
                        return qemu.wait()
                    except KeyboardInterrupt:
                        # Ctrl+C is also delivered to QEMU. Keep the lock until the VM exits.
                        continue
    except (OSError, ValueError, KeyError, TypeError, plistlib.InvalidFileException) as error:
        parser.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
