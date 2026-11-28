#!/usr/bin/env python3
"""Erase-restore a managed Warwin phone, or just boot its SSH ramdisk."""

import argparse
from importlib import import_module
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time

# The embedded Windows Python ignores the script directory on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from warwin_paths import RESTORE_DLLS, RESTORE_EXE
from windows_vm import (positive_seconds, read_state, restore_tree,
                        stage_matches, terminate, usb_device, usb_label)

MUX = import_module("usbmux-connect")
FINISHED = b"Status: Restore Finished"
EXIT_GRACE = 120


def _log_lines(path, offset, pending, *, final=False):
    if not path.exists():
        return offset, pending, ()
    with path.open("rb") as log:
        log.seek(offset)
        data = log.read()
        offset = log.tell()
    lines = (pending + data).split(b"\n")
    remainder = b"" if final else lines.pop()
    return offset, remainder, lines



class RestoreProgress:
    """Report observed restore phases, plus an ETA for ASR upload only."""

    PHASES = (
        (b"Sending RestoreRamDisk (", "Sending the restore ramdisk"),
        (b"Sending filesystem now", "Sending the iOS filesystem"),
        (b"Done sending filesystem", "Finishing the installed volumes"),
        (b"(seal_system_volume)", "Sealing the system volume"),
        (b"(unmount_filesystems)", "Unmounting the restored volumes"),
    )
    UPLOAD = re.compile(rb"progress: 2 (0(?:\.[0-9]+)?|1(?:\.0+)?)")

    def __init__(self):
        self.phase = -1
        self.started = 0.
        self.percent = 0
        self.offset, self.pending = 0, b""

    def follow(self, lines, console, final):
        # Publish only the newest phase in a batch. A checkpoint's completed
        # message has the same name as its started message and won't repeat it.
        phase = self.phase
        for line in lines:
            for i in range(len(self.PHASES) - 1, phase, -1):
                if self.PHASES[i][0] in line:
                    phase = i
                    break
        if phase != self.phase:
            self.phase = phase
            self.started = time.monotonic()
            print(f"setup-progress: {self.PHASES[phase][1]}", flush=True)
        self.offset, self.pending, progress = _log_lines(console, self.offset, self.pending, final=final)
        if self.phase != 1:
            return
        fractions = [float(m[1]) for line in progress if (m := self.UPLOAD.fullmatch(line.strip()))]
        if not fractions:
            return
        fraction = max(fractions)
        percent = round(fraction * 100)
        if percent <= self.percent:
            return
        self.percent = percent
        detail = f"{percent}%"
        elapsed = time.monotonic() - self.started
        if 5 <= percent < 100 and elapsed >= 5:
            seconds = max(1, round(elapsed * (1 - fraction) / fraction))
            left = f"{round(seconds / 60)} min" if seconds >= 90 else f"{seconds} s"
            detail += f" | about {left} left"
        print(f"setup-progress: {detail} | Sending the iOS filesystem", flush=True)

def _ssh_reachable(address, product, ecid, timeout):
    try:
        devices = [device for device in MUX.list_tcp_devices(address, min(1, timeout)) if device[1] == product]
        device_id, = MUX.candidate_ids(devices, ecid)
        with MUX.connect_tcp(address, device_id, 22, timeout):
            return True
    except (OSError, EOFError, ValueError, RuntimeError):
        return False


def _monitor(process, state, log, boot_ramdisk, timeout, *, progress=None, console=None):
    deadline = time.monotonic() + timeout
    address = f"127.0.0.1:{state['ports']['mux']}"
    usbip_port = state["ports"]["usbip"]
    state_file = Path(state["run"]) / "state.json"
    offset, pending = 0, b""
    last_device = None
    finished = None
    ecid = MUX.parse_ecid(state["ecid"])
    while (remaining := deadline - time.monotonic()) > 0:
        if not state_file.is_file():
            raise RuntimeError("VM stopped during restore")
        status = process.poll()
        if not boot_ramdisk and finished is None:
            offset, pending, lines = _log_lines(log, offset, pending, final=status is not None)
            if progress is not None:
                progress.follow(lines, console, status is not None)
            if any(line.rstrip().endswith(FINISHED) for line in lines):
                finished = time.monotonic()
                print(FINISHED.decode(), flush=True)
        if not boot_ramdisk and status is not None:
            if finished is not None and status == 0:
                return
            raise RuntimeError(f"idevicerestore exited {status}; guest reported Restore Finished: {finished is not None}")
        if finished is not None and time.monotonic() - finished >= EXIT_GRACE:
            print("Guest restore finished; closing the host's post-reboot wait", flush=True)
            return

        try:
            device = usb_device(usbip_port, min(0.5, remaining))
        except (OSError, struct.error):
            device = None
        if device != last_device:
            print(f"USB: {usb_label(device)}", flush=True)
            last_device = device
        if boot_ramdisk:
            if stage_matches(device, "restoreos"):
                probe_timeout = min(5, deadline - time.monotonic())
                if probe_timeout > 0 and _ssh_reachable(address, device[1], ecid, probe_timeout):
                    print("SSH ramdisk accepted a connection on port 22 through usbmuxd", flush=True)
                    return
            elif status is not None and status != 0:
                raise RuntimeError(f"idevicerestore exited {status} before the ramdisk registered over USB")
        time.sleep(0.4)
    target = "the SSH ramdisk's mux port 22" if boot_ramdisk else "Restore Finished"
    raise TimeoutError(f"timed out waiting for {target}")


def restore(options):
    import msvcrt

    state = read_state(options.run)
    ports = state["ports"]
    if not {"usbip", "mux"} <= ports.keys():
        raise ValueError("start the VM in DFU or recovery with the mux daemon enabled")
    tree = restore_tree(state["vm"])
    if not (tree / "BuildManifest.plist").is_file():
        raise ValueError(f"restore tree has no BuildManifest.plist: {tree}")
    executable = options.idevicerestore.resolve(strict=True)
    with (options.run / ".restore.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("another restore is already running for this VM") from exc
        device = usb_device(ports["usbip"])
        if not (stage_matches(device, "dfu") or stage_matches(device, "recovery")):
            raise RuntimeError(f"restore requires DFU or recovery, not {usb_label(device)}")
        output = Path(tempfile.mkdtemp(prefix="restore-", dir=state["run"]))
        env = dict(os.environ, VPHONE_USBIP_PORT=str(ports["usbip"]),
                   USBMUXD_SOCKET_ADDRESS=f"127.0.0.1:{ports['mux']}",
                   VPHONE_RESTORE_TIMEOUT_SCALE=str(options.timeout_scale),
                   VPHONE_RESTORE_BOOT_ARGS_EXTRA=options.boot_args_extra,
                   TMP=str(output), TEMP=str(output), TMPDIR=str(output))
        dll_path = env.get("VPHONE_IDEVICERESTORE_PATH") or os.pathsep.join(map(str, RESTORE_DLLS))
        env["PATH"] = os.pathsep.join((dll_path, env.get("PATH", "")))
        if env.get("VPHONE_USB_TRACE") == "1":
            env.setdefault("VPHONE_USB_TRACE_FILE", str(output / "usb-trace.jsonl"))
        log = output / "restore.log"
        command = [executable, "--ecid", state["ecid"], "--erase", "--no-input", "--cache-path", output,
                   f"--logfile={log}"]
        progress = None
        if not options.boot_ramdisk and os.environ.get("WARWIN_SETUP_PROGRESS") == "1":
            progress = RestoreProgress()
            # A user-supplied restore tool can still restore without this optional flag.
            try:
                help_result = subprocess.run([executable, "--help"], cwd=output, env=env, stdin=subprocess.DEVNULL,
                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
                if b"--plain-progress" in help_result.stdout:
                    command.append("--plain-progress")
            except (OSError, subprocess.TimeoutExpired):
                pass
        if options.boot_ramdisk:
            command.append("--no-restore")
        if options.debug:
            command.append("--debug")
        command.append(tree)
        print(f"{usb_label(device)}: {state['ecid']}\nRestore log: {log}", flush=True)
        console_path = output / "console.log"
        with console_path.open("wb") as console:
            process = subprocess.Popen(command, cwd=output, env=env, stdin=subprocess.DEVNULL,
                                       stdout=console, stderr=subprocess.STDOUT,
                                       creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
            try:
                _monitor(process, state, log, options.boot_ramdisk, options.timeout,
                         progress=progress, console=console_path)
            finally:
                terminate(process)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="running VM's Windows harness run directory")
    parser.add_argument("--boot-ramdisk", action="store_true", help="boot the ramdisk without restoring the disk")
    parser.add_argument("--idevicerestore", type=Path,
                        default=os.environ.get("VPHONE_IDEVICERESTORE") or RESTORE_EXE)
    parser.add_argument("--timeout", type=positive_seconds, default=5400, help="overall deadline in seconds")
    parser.add_argument("--timeout-scale", type=int, default=os.environ.get("VPHONE_RESTORE_TIMEOUT_SCALE") or "10")
    parser.add_argument("--boot-args-extra", default=os.environ.get("VPHONE_RESTORE_BOOT_ARGS_EXTRA", "serial=3"))
    parser.add_argument("-d", "--debug", action="store_true")
    options = parser.parse_args()
    if sys.platform != "win32":
        parser.error("native Windows is required")
    if options.timeout_scale < 1:
        parser.error("--timeout-scale must be a positive integer")
    try:
        restore(options)
    except (OSError, RuntimeError, ValueError, struct.error, subprocess.SubprocessError) as exc:
        parser.exit(1, f"error: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "interrupted\n")


if __name__ == "__main__":
    main()
