#!/usr/bin/env python3
"""Start, unlock, stop or change the service profile or display scale of a Warwin phone."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from windows_setup import Commands, DEVICES, PAUSE_READY, VM, read_steps


def cid_for(path, override):
    saved = path / "cid"
    cid = override if override is not None else int(saved.read_text(encoding="ascii")) if saved.is_file() else 3
    if not 3 <= cid < (1 << 32) - 1:
        raise ValueError("vsock CID must be between 3 and 4294967294")
    return cid


def vm_list(library):
    return sorted(p for p in library.glob("*/Disk.img") if "booted" in read_steps(p.parent))


def select_vm(name, library, disks):
    if name:
        candidate = Path(name)
        path = candidate if candidate.is_dir() else library / candidate
        if not (path / "Disk.img").is_file():
            raise ValueError(f"no VM at {path}; use --list")
        return path.resolve()
    if not disks:
        raise ValueError(f"no completed phones in {library}; create one with setup/create-phone.py first")
    if len(disks) == 1:
        return disks[0].parent
    for i, disk in enumerate(disks, 1):
        print(f" {i:2}) {disk.parent.name}")
    selected = input("Choose the VM: ").strip()
    if not selected.isdecimal() or not 1 <= int(selected) <= len(disks):
        raise ValueError("no such VM choice")
    return disks[int(selected) - 1].parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vm", nargs="?", help="a VM name in --library, or a bundle path")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--list", action="store_true")
    actions.add_argument("--stop", action="store_true", help="shut down the guest through vphoned")
    actions.add_argument("--trim", dest="profile", action="store_const", const="trimmed")
    actions.add_argument("--untrim", dest="profile", action="store_const", const="none")
    parser.add_argument("--library", type=Path, default=Path(os.environ.get("VSETUP_DEVICES", DEVICES)))
    parser.add_argument("--cid", type=int, help="override the CID recorded at creation")
    parser.add_argument("--no-window", action="store_true", help="keep the GPU attached without a window")
    parser.add_argument("--no-unlock", action="store_true", help="return once QEMU starts")
    parser.add_argument("--scale", type=int, choices=(1, 2, 3),
                        help="change iOS's screen scale (restarts the guest once; docs/ADVANCED.md)")
    parser.add_argument("--align32", action="store_true",
                        help="with --scale: round the width up to 32 pixels (fewer GPU copies, generic layout)")
    parser.add_argument("--dry-run", action="store_true")
    options = parser.parse_args()
    if sys.platform != "win32" and not (options.dry_run or options.list):
        parser.error("native Windows is required")
    commands = Commands(options.dry_run)
    library = options.library.resolve()
    try:
        disks = vm_list(library) if (options.list or not options.vm) else []
        if options.list:
            if not disks:
                print(f"No completed VMs in {library}")
            for disk in disks:
                vm = VM(commands, disk.parent, cid_for(disk.parent, options.cid))
                active = vm.running()
                status = f"{active[1]['mode']} (QEMU PID {active[1]['pids']['qemu']})" if active else "stopped"
                print(f"{vm.path.name:32s} {status}, vsock CID {vm.cid}")
            return
        path = select_vm(options.vm, library, disks)
        vm = VM(commands, path, cid_for(path, options.cid))
        if options.stop:
            active = vm.running()
            if not active:
                print(f"{path.name} has no active managed run")
            elif active[1]["mode"] != "normal":
                raise RuntimeError(f"not a normal boot; stop the owning run with tools/windows_vm.py stop {active[0]}")
            else:
                forced = vm.shutdown(active[0], 120, power_off=True)
                print(f"{path.name}: {'would shut down' if options.dry_run else 'stopped'}"
                      + (f" (powered off: {forced})" if forced else ""))
            return
        graphics = "--headless" if options.no_window else "--gfx"
        run = vm.normal(graphics)
        if not options.dry_run and (not options.no_unlock or options.profile or options.scale):
            (run / PAUSE_READY).unlink(missing_ok=True)
        if options.profile:
            run = vm.boot_health(run, 900, graphics=graphics)
            try:
                vm.guest_tool(run, "service-profile.py", str(vm.cid), options.profile)
            except subprocess.CalledProcessError:
                print("warning: service profile was not fully applied", file=sys.stderr)
            vm.shutdown(run, 120, power_off=True)
            run = vm.normal(graphics, after=run)
        if options.scale:
            run = vm.boot_health(run, 900, graphics=graphics)
            size = vm.scale(run, options.scale, options.align32)
            print(f"{path.name}: display {size} at {options.scale}x; restarting")
            run = vm.normal(graphics, after=run)
            if options.scale == 1:
                # iOS has no 1x boot logo; write ones halved from the guest's own @2x images.
                run = vm.boot_health(run, 900, graphics=graphics)
                vm.guest_tool(run, "guest-1x-logo.py", str(vm.cid))
        if not options.no_unlock:
            run = vm.boot_health(run, 900, graphics=graphics)
            vm.unlock(run)
            vm.launch_watchdog(run)
            vm.network(run)
            if not options.dry_run and not options.no_window:
                (run / PAUSE_READY).touch()
        print(f"{path.name}: {'would run' if options.dry_run else 'running'}; log: {run / 'qemu.log'}")
    except (OSError, EOFError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"error: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "interrupted\n")


if __name__ == "__main__":
    main()
