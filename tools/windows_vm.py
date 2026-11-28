#!/usr/bin/env python3
"""Start, inspect and stop a supervised Warwin VM on Windows."""

import argparse
from contextlib import ExitStack, contextmanager
from importlib import import_module
import json
import math
import os
from pathlib import Path
import plistlib
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid

# The embedded Windows Python ignores the script directory on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

TOOLS = Path(__file__).resolve().parent
from warwin_paths import DLL_DIR as CLANG64, INFERNO_MUX, QEMU, VUSB_USBIP

# Restore and recovery serve usbmuxd through Inferno's mux (INFERNO_MUX).
STAGES = {"dfu": {0x1227}, "recovery": {0x1281}, "restoreos": {0x12AB, 0x12A8, 0x12AC}}
DEVICE_RECORD = struct.Struct("!256s32sIIIHHHBBBBBB")
PAUSE_READY = "pause-on-minimize"


def port(value):
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return number


def positive_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("duration must be finite and positive")
    return seconds


def restore_tree(vm):
    trees = sorted(p for p in Path(vm).glob("*_Restore") if p.is_dir())
    if len(trees) != 1:
        raise ValueError(f"expected one *_Restore directory in {vm}; found {len(trees)}")
    return trees[0]


def python_tool(name, *args):
    return [sys.executable, "-B", "-u", TOOLS / name, *map(str, args)]


def usbip_tool(env, *args):
    """WARWIN_VUSB_USBIP: unset or `native` = the native exporter, `python` = tools/vusb-usbip.py,
    else an exporter's path. VPHONE_USB_TRACE=1 without a choice selects Python: only it writes traces."""
    override = env.get("WARWIN_VUSB_USBIP")
    if override == "python" or (not override and env.get("VPHONE_USB_TRACE") == "1"):
        return python_tool("vusb-usbip.py", *args)
    exe = VUSB_USBIP if override in (None, "", "native") else Path(override).resolve()
    if not exe.is_file():
        raise FileNotFoundError(f"USB/IP exporter missing: {exe}; build with tools/build-windows.py vusb")
    return [exe, *map(str, args)]


def read_state(run):
    path = Path(run).resolve() / "state.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeError(f"no running VM state in {path.parent}; see supervisor.log") from exc


def usb_device(usbip_port, timeout=0.5):
    """Return (vendor, product) from a USB/IP devlist without importing the device."""
    with socket.create_connection(("127.0.0.1", usbip_port), timeout) as sock, sock.makefile("rb") as stream:
        sock.sendall(struct.pack("!HHI", 0x0111, 0x8005, 0))
        version, code, status, count = struct.unpack("!HHII", stream.read(12))
        if (version, code, status) != (0x0111, 5, 0) or count > 1:
            raise ValueError("unexpected USB/IP devlist reply")
        if count:
            record = DEVICE_RECORD.unpack(stream.read(DEVICE_RECORD.size))
            return record[5], record[6]
    return None


def stage_matches(device, stage):
    return device is not None and device[0] == 0x05AC and device[1] in STAGES[stage]


def usb_label(device):
    return "%04x:%04x" % device if device else "detached"


def wait_for_stage(run, stage, timeout=180):
    state = read_state(run)
    usbip_port = state["ports"].get("usbip")
    if usbip_port is None:
        raise ValueError("this VM was started without USB/IP")
    return _wait_usb(usbip_port, stage, time.monotonic() + timeout, lambda: read_state(run))


def _wait_usb(usbip_port, stage, deadline, check):
    device = None
    while (remaining := deadline - time.monotonic()) > 0:
        check()
        try:
            device = usb_device(usbip_port, min(0.5, remaining))
        except (OSError, struct.error):
            device = None
        if stage_matches(device, stage):
            return device
        time.sleep(0.15)
    raise TimeoutError(f"timed out waiting for {stage}; last USB stage: {usb_label(device)}")


def _write_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _reserve_ports(requested, stack):
    sockets = {}
    # Hold the explicitly requested ports first; an automatic port cannot take one.
    for purpose, number in sorted(requested.items(), key=lambda pair: pair[1] is None):
        sock = stack.enter_context(socket.socket())
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", number or 0))
        sockets[purpose] = sock
    return sockets


@contextmanager
def _qmp(ports, name):
    with socket.create_connection(("127.0.0.1", ports["qmp"]), 1) as sock, sock.makefile("rb") as stream:
        def reply(request_id):
            while line := stream.readline():
                message = json.loads(line)
                if request_id is None and "QMP" in message:
                    return message
                if request_id is not None and message.get("id") == request_id:
                    if "return" not in message:
                        raise RuntimeError(f"QMP {request_id}: {message}")
                    return message["return"]
            raise ConnectionError("QMP closed the connection")

        def execute(command):
            sock.sendall(json.dumps({"execute": command, "id": command}).encode() + b"\n")
            return reply(command)

        reply(None)
        execute("qmp_capabilities")
        if execute("query-name").get("name") != name:
            raise RuntimeError("the QMP listener is not this VM")
        yield execute


class _PhoneWindow:
    """Find only the owned QEMU's SDL window, not the similarly titled Warwin terminal."""

    def __init__(self, pid):
        import ctypes
        from ctypes import wintypes

        self.pid = pid
        self.hwnd = None
        self.owner = wintypes.DWORD()
        self.owner_ptr = ctypes.byref(self.owner)
        user32 = ctypes.WinDLL("user32")
        for name, result, args in (
            ("FindWindowExW", wintypes.HWND, (wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)),
            ("GetWindowThreadProcessId", wintypes.DWORD, (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))),
            ("IsWindowVisible", wintypes.BOOL, (wintypes.HWND,)),
            ("IsIconic", wintypes.BOOL, (wintypes.HWND,)),
        ):
            fn = getattr(user32, name)
            fn.restype, fn.argtypes = result, args
            setattr(self, name, fn)

    def owns(self, hwnd):
        return self.GetWindowThreadProcessId(hwnd, self.owner_ptr) and self.owner.value == self.pid

    def minimized(self):
        hwnd = self.hwnd
        if not hwnd or not self.owns(hwnd) or not self.IsWindowVisible(hwnd):
            hwnd = None
            while hwnd := self.FindWindowExW(None, hwnd, "SDL_app", None):
                if self.owns(hwnd) and self.IsWindowVisible(hwnd):
                    break
            self.hwnd = hwnd
        return bool(hwnd and self.IsIconic(hwnd))


def _offer_host_clock(cid, vsock):
    """The guest's clock stood still while paused and timed may take hours to notice: offer it
    the host's time (vphoned's time.clock, as the Linux window does every minute)."""
    from vphoned_client import rpc

    for attempt in range(3):
        try:
            answer = rpc(cid, vsock, "time.clock", timeout=30, time=time.time())
        except (OSError, ValueError) as exc:
            if attempt == 2:
                print(f"Could not give iOS the host's time: {exc}", flush=True)
            time.sleep(2)
        else:
            if answer.get("changed"):
                print(f"Moved the iOS clock {answer.get('offset', 0):.0f} s to the host's time", flush=True)
            return


def _windows_time_zone():
    """Translate the Windows dynamic time-zone key through the OS's CLDR mapping."""
    import ctypes as ct
    from ctypes import wintypes as wt

    class DynamicTimeZone(ct.Structure):
        _fields_ = [
            ("bias", wt.LONG), ("standard_name", wt.WCHAR * 32),
            ("standard_date", wt.WORD * 8), ("standard_bias", wt.LONG),
            ("daylight_name", wt.WCHAR * 32), ("daylight_date", wt.WORD * 8),
            ("daylight_bias", wt.LONG), ("key", wt.WCHAR * 128),
            ("dynamic_daylight_disabled", wt.BYTE),
        ]

    zone = DynamicTimeZone()
    get_zone = ct.WinDLL("kernel32", use_last_error=True).GetDynamicTimeZoneInformation
    get_zone.argtypes, get_zone.restype = [ct.POINTER(DynamicTimeZone)], wt.DWORD
    if get_zone(ct.byref(zone)) == 0xffffffff:
        raise ct.WinError(ct.get_last_error())
    if not zone.key:
        raise ValueError("Windows has no dynamic time-zone key")
    if zone.dynamic_daylight_disabled:
        # Etc/GMT names reverse the sign; IANA has no generic fractional-offset fixed zones.
        bias = zone.bias + zone.standard_bias
        if bias % 60 or not -14 * 60 <= bias <= 12 * 60:
            raise ValueError(f"iOS has no fixed time zone for Windows bias {bias} minutes")
        return f"Etc/GMT{bias // 60:+d}" if bias else "Etc/UTC"
    translate = ct.CDLL("icu.dll", winmode=0x800).ucal_getTimeZoneIDForWindowsID
    translate.argtypes = [wt.LPCWSTR, ct.c_int32, ct.c_char_p, wt.LPWSTR, ct.c_int32,
                          ct.POINTER(ct.c_int32)]
    translate.restype = ct.c_int32
    out, error = ct.create_unicode_buffer(128), ct.c_int32()
    n = translate(zone.key, -1, None, out, len(out), ct.byref(error))
    if error.value > 0 or not 0 < n < len(out):
        raise ValueError(f"Windows ICU could not map {zone.key!r} (status {error.value})")
    return out.value


class _HostClock:
    """One in-flight RPC worker. Nothing polls from inside the guest."""
    def __init__(self, cid, vsock):
        self.cid = cid
        self.vsock = vsock
        self.capabilities = None
        self.zone = None
        self.next_at = 0
        self.job = None

    def resume(self):
        # If a pre-pause worker is still running, leave the offer pending until it finishes.
        self.next_at = 0

    def update(self):
        now = time.monotonic()
        if now < self.next_at or (self.job is not None and self.job.is_alive()):
            return
        self.next_at = now + (5 if self.capabilities is None else 60)
        self.job = threading.Thread(target=self._sync, daemon=True)
        self.job.start()

    def _sync(self):
        from vphoned_client import request, rpc

        if self.capabilities is None:
            try:
                health = request(self.cid, self.vsock, "GET", "/v1/health", timeout=4)
                if health.get("status") != "ok" or not isinstance(health.get("capabilities"), list):
                    return
                self.capabilities = health["capabilities"]
            except (OSError, ValueError):
                return
        if "clock" in self.capabilities:
            try:
                answer = rpc(self.cid, self.vsock, "time.clock", timeout=30, time=time.time())
                if answer.get("changed"):
                    print(f"Moved the iOS clock {answer.get('offset', 0):.3f} s to the host's time", flush=True)
            except (OSError, ValueError):
                # timed may reject a single offer; the next periodic or resume offer is enough.
                pass
        if "timezone" in self.capabilities:
            try:
                zone = _windows_time_zone()
                if zone != self.zone:
                    answer = rpc(self.cid, self.vsock, "time.timezone", timeout=15, identifier=zone)
                    if answer.get("identifier") != zone:
                        raise ValueError(f"iOS did not report requested zone {zone!r}: {answer!r}")
                    self.zone = zone
                    print(f"iOS time zone follows Windows: {zone}", flush=True)
            except (OSError, ValueError) as exc:
                print(f"Could not give iOS the Windows time zone: {exc}", flush=True)


def _host_clock(cid, vsock, mode, env):
    if mode == "normal" and vsock and env.get("WARWIN_HOST_CLOCK") == "1":
        return _HostClock(cid, str(vsock))
    return None



class _IdlePause:
    def __init__(self, pid, run, ports, name, cid, vsock, clock=None):
        self.window = _PhoneWindow(pid)
        self.ready = run / PAUSE_READY
        self.ports = ports
        self.name = name
        self.cid = cid
        self.vsock = vsock
        self.clock = clock
        self.owned = False
        self.minimized = False
        self.retry_at = 0

    def update(self):
        minimized = self.window.minimized() and self.ready.is_file()
        if (minimized == self.minimized and (minimized or not self.owned)
                or time.monotonic() < self.retry_at):
            return
        try:
            if minimized or self.owned:
                with _qmp(self.ports, self.name) as command:
                    state = command("query-status")["status"]
                    if minimized and state == "running":
                        self.owned = True  # Keep ownership if the stop reply is lost.
                        command("stop")
                        print("Paused iOS while its window is minimized", flush=True)
                    elif not minimized and state == "paused":
                        command("cont")
                        print("Resumed iOS", flush=True)
                        if self.clock is not None:
                            self.clock.resume()
                        elif self.vsock:
                            threading.Thread(target=_offer_host_clock, args=(self.cid, self.vsock),
                                             daemon=True).start()
                    elif not minimized and state == "running" and self.clock is not None:
                        self.clock.resume()  # A cont whose reply was lost still resumed.
            if not minimized:
                self.owned = False
            self.minimized = minimized
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"Could not {'pause' if minimized else 'resume'} iOS: {exc}", flush=True)
            self.retry_at = time.monotonic() + 2


def terminate(process):
    if process is not None and process.poll() is None:
        process.terminate()
        process.wait(8)


def _check_workers(run, children):
    if (run / "stop").exists():
        raise InterruptedError("stop requested")
    for name, child in children.items():
        if (status := child.poll()) is not None:
            raise RuntimeError(f"{name} exited with status {status}; see {run / (name + '.log')}")


def _wait_listening(run, children, worker, marker, deadline):
    log = run / f"{worker}.log"
    while True:
        _check_workers(run, children)
        if marker in log.read_bytes():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{worker} did not become ready; see {log}")
        time.sleep(0.1)


def _start_worker(run):
    import msvcrt

    launch = json.loads((run / "launch.json").read_text(encoding="utf-8"))
    vm = Path(launch["vm"])
    mode = launch["mode"]
    name = launch["name"]
    deadline = time.monotonic() + launch["timeout"]
    children = {}
    ports = {}
    try:
        with ExitStack() as resources, (vm / ".windows-qemu.lock").open("a+b") as lock:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError(f"bundle locked by another launcher: {vm}") from exc
            try:
                reservations = _reserve_ports(launch["ports"], resources)
                ports = {key: sock.getsockname()[1] for key, sock in reservations.items()}
                launcher = import_module("run-warwin")
                opts = argparse.Namespace(vm=vm, qemu=Path(launch["qemu"]), qmp_port=ports["qmp"],
                                          vusb_port=ports.get("vusb"), no_gfx=launch["no_gfx"],
                                          headless=launch["headless"], cid=launch.get("cid", 3), vsock_tcp_port=None,
                                          vsock_uds=Path(launch["vsock_uds"]) if launch["vsock_uds"] else None)
                if opts.vsock_uds:
                    opts.vsock_uds.parent.mkdir(parents=True, exist_ok=True)
                command = launcher.qemu_command(opts) + ["-name", name]
                if mode != "dfu":
                    config = plistlib.loads((vm / "config.plist").read_bytes())
                    nvram = vm / config["nvramStorage"]
                    subprocess.run(python_tool("nvram-autoboot.py", nvram, "--auto-boot",
                                               "false" if mode == "recovery" else "true"), check=True)
                ecid = int((vm / "ecid").read_text(encoding="ascii").strip(), 16)
                env = launcher.qemu_env(opts, os.environ)
                env["PATH"] = os.pathsep.join((str(CLANG64), env.get("PATH", "")))
                if env.get("VPHONE_USB_TRACE") == "1":
                    env.setdefault("VPHONE_USB_TRACE_FILE", str(run / "usb-trace.jsonl"))
                usbip = (usbip_tool(env, f"tcp:{ports['vusb']}", "--port", ports["usbip"])
                         if "usbip" in ports else None)

                def spawn(key, argv, cwd, *release):
                    with (run / f"{key}.log").open("wb") as log:
                        for port_key in release:
                            reservations[port_key].close()
                        # The supervisor is detached (no console), so each console child would
                        # otherwise get a console of its own: a terminal window per boot.
                        children[key] = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                                         stdout=log, stderr=subprocess.STDOUT,
                                                         creationflags=subprocess.CREATE_NO_WINDOW)

                _check_workers(run, children)
                qemu_ports = ("qmp", "vusb") if opts.vusb_port else ("qmp",)
                spawn("qemu", command, vm, *qemu_ports)
                while True:
                    _check_workers(run, children)
                    try:
                        with _qmp(ports, name):
                            pass
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("QMP did not become ready") from None
                        time.sleep(0.1)
                device = None
                if usbip is not None:
                    spawn("usbip", usbip, run, "usbip")
                    _wait_listening(run, children, "usbip", b"USB/IP listening on ", deadline)
                    device = _wait_usb(ports["usbip"], mode, deadline, lambda: _check_workers(run, children))
                if "mux" in ports:
                    spawn("mux", python_tool("vusb-muxd.py", "--usbip-port", ports["usbip"],
                                             "--port", ports["mux"], "--inferno-mux", launch["inferno_mux"]),
                          run, "mux")
                    _wait_listening(run, children, "mux", b"usbmuxd listening on ", deadline)
                _write_json(run / "state.json", {
                    "vm": str(vm), "run": str(run), "mode": mode, "ports": ports, "ecid": f"0x{ecid:016x}",
                    "initial_usb": usb_label(device) if "usbip" in ports else None,
                    "pids": {key: child.pid for key, child in children.items()},
                })
                clock = _host_clock(opts.cid, opts.vsock_uds, mode, env)
                pause = (_IdlePause(children["qemu"].pid, run, ports, name, opts.cid,
                                    str(opts.vsock_uds) if opts.vsock_uds else None, clock)
                         if mode == "normal" and not (opts.headless or opts.no_gfx)
                         and env.get("WARWIN_PAUSE_ON_MINIMIZE", "1") != "0" else None)
                while children["qemu"].poll() is None and not (run / "stop").exists():
                    _check_workers(run, children)
                    if pause is not None:
                        pause.update()
                    if clock is not None and not (pause and pause.owned):
                        clock.update()
                    time.sleep(0.2)
            finally:
                try:
                    qemu = children.get("qemu")
                    if qemu is not None and qemu.poll() is None:
                        try:
                            with _qmp(ports, name) as command:
                                command("quit")
                            qemu.wait(8)
                        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                            print(f"QMP quit failed ({exc}); terminating owned QEMU", flush=True)
                            terminate(qemu)
                finally:
                    try:
                        terminate(children.get("mux"))
                    finally:
                        terminate(children.get("usbip"))
    except InterruptedError:
        pass
    finally:
        (run / "state.json").unlink(missing_ok=True)
        (run / "stopped").touch()


def start(options):
    """Launch a detached supervisor and return its state once QMP and USB are ready."""
    vm = options.vm.resolve(strict=True)
    qemu = options.qemu.resolve(strict=True)
    run = options.run.resolve()
    mode = options.mode
    if mode == "normal" and any((options.vusb_port, options.usbip_port, options.mux_port)):
        raise ValueError("the normal boot path does not start restore USB services")
    if options.no_mux and options.mux_port:
        raise ValueError("--no-mux cannot be used with --mux-port")
    if options.vsock_uds:
        help_text = subprocess.check_output(python_tool("run-warwin.py", "--help"), text=True)
        if "--vsock-uds" not in help_text:
            raise ValueError("run-warwin.py does not support --vsock-uds")
    ports = {"qmp": options.qmp_port}
    if mode != "normal":
        ports.update(vusb=options.vusb_port, usbip=options.usbip_port)
        if not options.no_mux:
            ports["mux"] = options.mux_port
    explicit = [n for n in ports.values() if n is not None]
    if len(explicit) != len(set(explicit)):
        raise ValueError("QMP, VUSB, USB/IP and mux must use distinct ports")
    launch = {
        "vm": str(vm), "qemu": str(qemu), "name": "warwin-" + uuid.uuid4().hex,
        "ports": ports, "mode": mode, "timeout": options.timeout,
        "no_gfx": options.no_gfx or not (options.gfx or options.headless or mode == "normal"),
        "headless": options.headless,
        "inferno_mux": str(options.inferno_mux.resolve()) if options.inferno_mux else None,
        "cid": getattr(options, "cid", 3),
        "vsock_uds": str(options.vsock_uds.resolve()) if options.vsock_uds else None,
    }
    run.mkdir(parents=True)
    _write_json(run / "launch.json", launch)
    with (run / "supervisor.log").open("wb") as log:
        worker = subprocess.Popen(python_tool("windows_vm.py", "_supervise", run), cwd=run,
                                  stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                  creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    try:
        while worker.poll() is None:
            try:
                return read_state(run)
            except RuntimeError:
                time.sleep(0.15)
    except KeyboardInterrupt:
        stop(run)
        raise
    raise RuntimeError(f"VM startup failed; see {run / 'supervisor.log'}")


def stop(run):
    """Ask the run's supervisor to QMP quit and reap only its own children."""
    run = Path(run).resolve()
    if not (run / "launch.json").is_file():
        raise ValueError(f"not a Windows VM run: {run}")
    if not (run / "stopped").exists():
        (run / "stop").touch()
        deadline = time.monotonic() + 40
        while not (run / "stopped").exists():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"VM supervisor did not finish stopping; see {run / 'supervisor.log'}")
            time.sleep(0.1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    boot = commands.add_parser("start", help="start a VM with a new directory for state and logs")
    boot.add_argument("vm", type=Path)
    boot.add_argument("run", type=Path)
    boot.add_argument("--mode", choices=("dfu", "recovery", "normal"), default="dfu")
    boot.add_argument("--qemu", type=Path, default=QEMU)
    for key in ("qmp", "vusb", "usbip", "mux"):
        boot.add_argument(f"--{key}-port", type=port)
    boot.add_argument("--no-mux", action="store_true", help="skip the mux daemon (USB probing only)")
    boot.add_argument("--inferno-mux", type=Path, default=INFERNO_MUX)
    boot.add_argument("--cid", type=int, default=3, help="guest CID for userspace vsock")
    boot.add_argument("--vsock-uds", type=Path)
    boot.add_argument("--timeout", type=positive_seconds, default=180, help="startup timeout in seconds")
    graphics = boot.add_mutually_exclusive_group()
    graphics.add_argument("--gfx", action="store_true", help="attach the GPU and open a window")
    graphics.add_argument("--headless", action="store_true", help="attach the GPU without a window")
    graphics.add_argument("--no-gfx", action="store_true", help="omit the GPU (default in DFU and recovery)")
    wait = commands.add_parser("wait", help="wait for a USB stage without importing the device")
    wait.add_argument("run", type=Path)
    wait.add_argument("stage", choices=STAGES)
    wait.add_argument("--timeout", type=positive_seconds, default=180)
    commands.add_parser("stop", help="stop the VM and its USB helpers").add_argument("run", type=Path)
    if len(sys.argv) == 3 and sys.argv[1] == "_supervise":
        _start_worker(Path(sys.argv[2]))
        return
    options = parser.parse_args()
    if options.command == "start" and not 3 <= options.cid < (1 << 32) - 1:
        parser.error("--cid must be between 3 and 4294967294")
    if sys.platform != "win32":
        parser.error("native Windows is required")
    try:
        if options.command == "start":
            print(json.dumps(start(options), indent=2))
        elif options.command == "wait":
            print(usb_label(wait_for_stage(options.run, options.stage, options.timeout)))
        else:
            stop(options.run)
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"error: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "interrupted\n")


if __name__ == "__main__":
    main()
