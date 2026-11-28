"""Shared command, supervisor and guest lifecycle for the Windows setup entrypoints."""
import importlib
import json
import os
from pathlib import Path
import plistlib
import socket
import subprocess
import sys
import time

SETUP = Path(__file__).resolve().parents[1]
REPO = SETUP.parent
TOOLS = REPO / "tools"
PYTHON = (sys.executable, "-B", "-u")
# iOS's cached screen scale (ArtworkDeviceScaleFactor), removed when the scale changes.
MOBILEGESTALT_CACHE = ("/private/var/containers/Shared/SystemGroup/systemgroup.com.apple.mobilegestaltcache"
                       "/Library/Caches/com.apple.MobileGestalt.plist")
sys.path.insert(0, str(TOOLS))
from vphoned_client import request, rpc
from warwin_paths import phones
from windows_vm import PAUSE_READY, process_alive, recover_stale

DEVICES = phones()
VSOCK_REFUSED = importlib.import_module("vsock-uds-connect").Refused
VPHONED_RETRY_AFTER = 300
VPHONED_RETRY_REFUSED_FOR = 120
FIRST_DATA_UNLOCK = b"Got first unlock unregistering for AKS events"

# The Lock Screen's own gesture, as 0..1 fractions of the screen: a finger from near the bottom
# edge to above the middle (the drag that unlocks from the QEMU window). It starts above the
# bottom 1%, which usb-touchscreen turns into Cmd+H instead of a touch.
UNLOCK_SWIPE = [(0.5, 0.97 - (0.97 - 0.38) * i / 12) for i in range(13)]


class QMP:
    """A QMP connection to a supervisor run's QEMU (127.0.0.1:port), checked against its -name."""

    def __init__(self, port, name=None, timeout=10):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout)
        try:
            self.stream = self.sock.makefile("rb")
            if "QMP" not in json.loads(self.stream.readline() or b"{}"):
                raise ConnectionError("no QMP greeting")
            self("qmp_capabilities")
            if name is not None and self("query-name").get("name") != name:
                raise RuntimeError("the QMP listener is not this VM's")
        except BaseException:
            self.close()
            raise

    def __call__(self, command, **arguments):
        self.sock.sendall(json.dumps({"execute": command, "arguments": arguments, "id": command}).encode() + b"\n")
        while line := self.stream.readline():
            message = json.loads(line)
            if message.get("id") == command:
                if "return" not in message:
                    raise RuntimeError(f"QMP {command}: {message.get('error', message)}")
                return message["return"]
        raise ConnectionError("QMP closed the connection")

    def close(self):
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def touch(self, points, interval=0.02):
        """Drag one finger through points (0..1 fractions) on the usb-touchscreen, through QEMU's
        input layer as the window's own mouse events go; the host cursor is not involved."""
        def move(x, y):
            return [{"type": "abs", "data": {"axis": axis, "value": round(min(max(v, 0.0), 1.0) * 0x7fff)}}
                    for axis, v in (("x", x), ("y", y))]

        first, *rest = points
        self("input-send-event", events=move(*first) + [{"type": "btn", "data": {"down": True, "button": "left"}}])
        try:
            for point in rest:
                time.sleep(interval)
                self("input-send-event", events=move(*point))
            time.sleep(interval)
        finally:
            self("input-send-event", events=[{"type": "btn", "data": {"down": False, "button": "left"}}])


def lock_state(guest_rpc, *, timeout=60):
    """{locked, screen_off, passcode_enabled} from device.snapshot. device.screen needs the
    oriented display geometry, which a locked Windows guest may not report."""
    return guest_rpc("device.snapshot", timeout=timeout).get("lock") or {}


def unlock_guest(guest_rpc, qmp=None, *, timeout=600, note=print, alive=lambda: None):
    """Get a passcode-free guest past its Lock Screen; returns the final lock state.

    Vphoned can start before SpringBoard. Wait briefly for the Lock Screen or SpringBoard's
    startup notification, then try a bottom-edge swipe on a lit, passcode-free Lock Screen.
    This system gesture needs no display geometry and works when repeated Home presses don't.
    Keep screen.unlock for waking the screen, and QMP and guest swipes as fallbacks.
    """
    started = time.monotonic()
    deadline = started + timeout
    windows = sys.platform == "win32"
    first_home_end = started + 60 if windows else deadline
    errors = []

    def attempt(label, action):
        try:
            action()
            return True
        except (OSError, ValueError, RuntimeError) as exc:
            errors.append(f"{label}: {exc}")

    def settled(wait):
        end = min(time.monotonic() + wait, deadline)
        while True:
            remaining = end - time.monotonic()
            if windows:
                if remaining <= 0:
                    return None
                alive()
            try:
                state = lock_state(guest_rpc, timeout=remaining if windows else 60)
                if state.get("locked") is False and state.get("screen_off") is False:
                    return state
            except (OSError, ValueError) as exc:
                errors.append(f"device.snapshot: {exc}")
            remaining = end - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(0.5, remaining) if windows else 2)

    def swipe_qmp():
        with qmp() as connection:
            connection.touch(UNLOCK_SWIPE)

    def swipe_vphoned(*, timeout=30):
        def touch(phase, x, y):
            guest_rpc("input.touch", timeout=timeout, phase=phase, x=x, y=y, edge=2)

        touch("down", *UNLOCK_SWIPE[0])
        try:
            for point in UNLOCK_SWIPE[1:]:
                time.sleep(0.03)
                touch("move", *point)
        finally:
            touch("up", *UNLOCK_SWIPE[-1])

    def wake():
        if lock_state(guest_rpc).get("screen_off"):
            guest_rpc("input.button", timeout=30, name="wake")
            time.sleep(2)

    def home(wait, rpc_timeout):
        try:
            result = guest_rpc("screen.unlock", timeout=rpc_timeout, timeout_ms=int(max(1, wait) * 1000))
            if result.get("locked") is False and (not windows or result.get("screen_off") is False):
                return result
        except (OSError, ValueError) as exc:
            errors.append(f"screen.unlock: {exc}")
        return None

    def initial_lock(wait):
        end = min(time.monotonic() + wait, deadline)
        while (remaining := end - time.monotonic()) > 0:
            alive()
            try:
                state = lock_state(guest_rpc, timeout=min(3, remaining))
                if state.get("locked") is True or state.get("screen_off") is True:
                    return state
                startup = guest_rpc("notify.state", timeout=min(3, remaining),
                                    name="com.apple.springboard.finishedstartup").get("state")
                if startup != 0:
                    return state
            except (OSError, ValueError) as exc:
                errors.append(f"checking the Lock Screen: {exc}")
                break
            if (remaining := end - time.monotonic()) > 0:
                time.sleep(min(0.5, remaining))
        return {}

    def swipe_until_unlocked(until):
        """The Windows unlock (WARWIN_UNLOCK_LOOP=0 turns it off): wait for SpringBoard's Lock Screen and repeat the edge swipe.

        While iOS is still starting, device.snapshot can take longer than initial_lock's 3 s, and
        one late reply used to skip the swipe for up to a minute of Home presses that a booting
        SpringBoard ignores. Here a late reply is only retried. Before SpringBoard posts
        finishedstartup the lock state reads "unlocked and lit", so that reading is not trusted.
        Returns the unlocked state, or None to fall back on the paths below."""
        while (remaining := until - time.monotonic()) > 0:
            alive()
            try:
                state = lock_state(guest_rpc, timeout=min(15, remaining))
                up = guest_rpc("notify.state", timeout=min(15, remaining),
                               name="com.apple.springboard.finishedstartup").get("state") != 0
            except (OSError, ValueError) as exc:
                errors.append(f"checking the Lock Screen: {exc}")
                time.sleep(0.5)
                continue
            if state.get("passcode_enabled") is True:
                return None
            if state.get("locked") is True and state.get("screen_off") is True:
                if result := home(min(3, remaining), min(8, remaining + 5)):
                    return result
                continue
            if state.get("locked") is True:
                if attempt("vphoned edge swipe", lambda: swipe_vphoned(timeout=5)) and (state := settled(4)):
                    note("unlocked by a vphoned edge swipe")
                    return state
                continue
            if up and state.get("locked") is False and state.get("screen_off") is False:
                return state
            time.sleep(0.5)
        return None

    # Cold-boot A/B (logs/perf/bootguest-ab1): the old path's first lock check timed out and cost ~20 s
    # (stock 127.3 s, then 106.9 s when it didn't); with the loop 107.2 and 108.8 s, unlocked first try.
    if windows and os.environ.get("WARWIN_UNLOCK_LOOP") != "0":
        note("waiting for the Lock Screen, then swiping up from its bottom edge")
        if result := swipe_until_unlocked(min(deadline, started + 150)):
            return result

    if windows:
        state = initial_lock(30)
        if state.get("locked") is True and state.get("passcode_enabled") is False:
            if state.get("screen_off") is True and (remaining := deadline - time.monotonic()) > 0:
                # Give vphoned time to undim without waiting a minute for Home.
                if result := home(min(3, remaining), min(8, remaining + 5)):
                    return result
                state = initial_lock(1)
            if state.get("locked") is True and state.get("screen_off") is False:
                note("trying a vphoned edge swipe on the Lock Screen")
                if attempt("vphoned edge swipe", lambda: swipe_vphoned(timeout=3)) and (state := settled(3)):
                    note("unlocked by a vphoned edge swipe")
                    return state

    swipes = ([("QMP touchscreen swipe", swipe_qmp)] if qmp else []) + [("vphoned edge swipe", swipe_vphoned)]
    while (remaining := deadline - time.monotonic()) > 0:
        alive()
        # The early readiness probe counts against the first Home attempt's one-minute budget.
        wait = min(60, remaining, max(10, first_home_end - time.monotonic()))
        if result := home(wait, min(wait + 5 if windows else 90, remaining + 5)):
            return result
        first_home_end = deadline
        if state := settled(5):
            return state
        for label, swipe in swipes:
            note(f"screen.unlock did not unlock ({errors[-1] if errors else 'still locked'}); trying a {label}")
            attempt("wake", wake)
            attempt(label, swipe)
            if state := settled(10):
                note(f"unlocked by a {label}")
                return state
        time.sleep(min(5, max(0, deadline - time.monotonic())))
    raise TimeoutError("the screen did not unlock" + (f"; last errors: {'; '.join(errors[-3:])}" if errors else ""))


def command_text(argv):
    return subprocess.list2cmdline(list(map(str, argv)))


def read_steps(vm):
    state = vm / ".create-state"
    return set(state.read_text(encoding="ascii").splitlines()) if state.is_file() else set()


class Commands:
    def __init__(self, dry_run):
        self.dry_run = dry_run

    def note(self, message):
        print(f"  [{'dry-run' if self.dry_run else 'setup'}] {message}", flush=True)

    def run(self, *argv, env=None, capture=False, cwd=REPO, **options):
        self.note(command_text(argv))
        if not self.dry_run:
            return subprocess.run(argv, cwd=cwd, env=env, text=True, check=True,
                                  stdout=subprocess.PIPE if capture else None, **options).stdout

    def tool(self, script, *args, **options):
        return self.run(*PYTHON, TOOLS / script, *args, **options)


class VM:
    def __init__(self, commands, path, cid):
        self.commands = commands
        self.path = path
        self.cid = cid
        self.runs = path / ".windows-runs"
        self.scanned = {}
        self.started = None
        self.track_data_unlock = False
        self.data_unlock_seen = False

    def running(self):
        if not self.commands.dry_run:
            for run in recover_stale(self.path):
                self.commands.note(f"finished {run.name}, which an unclean stop left behind (see its supervisor.log)")
        live = [p for p in self.runs.glob("*/state.json") if not (p.parent / "stopped").exists()]
        if not live:
            return None
        if len(live) != 1:
            raise RuntimeError(f"multiple active supervisor states in {self.runs}")
        state = json.loads(live[0].read_text(encoding="utf-8"))
        if Path(state["vm"]) != self.path or Path(state["run"]) != live[0].parent:
            raise RuntimeError(f"supervisor state does not belong to {self.path}: {live[0]}")
        return live[0].parent, state

    def next_run(self, mode, *, after=None):
        i = 1
        while (run := self.runs / f"{mode}-{i}").exists() or run == after:
            i += 1
        return run

    def start(self, run, mode, graphics):
        args = ["start", self.path, run, "--mode", mode, graphics]
        if mode == "normal":
            target = self.socket_for(run)
            if len(os.fsencode(target)) >= 108:
                raise ValueError(f"vsock path exceeds 107 bytes; use a shorter VM path: {target}")
            args.extend(("--cid", str(self.cid), "--vsock-uds", target))
        self.commands.tool("windows_vm.py", *args)

    def stop(self, run):
        self.commands.tool("windows_vm.py", "stop", run)

    def socket_for(self, run):
        return run / "v.sock"

    def normal(self, graphics="--gfx", *, after=None):
        active = None if self.commands.dry_run else self.running()
        if active:
            run, state = active
            if state["mode"] != "normal":
                raise RuntimeError(f"VM is still in {state['mode']} mode: {run}")
            launch = json.loads((run / "launch.json").read_text(encoding="utf-8"))
            if not launch.get("vsock_uds") or launch.get("cid", 3) != self.cid:
                raise RuntimeError(f"running VM's vsock settings differ; stop {run} first")
            return run
        run = self.next_run("normal", after=after)
        self.start(run, "normal", graphics)
        self.started = run
        return run

    def assert_running(self, run):
        try:
            state = json.loads((run / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise RuntimeError(f"VM exited; see {run / 'qemu.log'} and {run / 'supervisor.log'}") from None
        if not process_alive(state["pids"]["qemu"]):
            raise RuntimeError(f"VM exited (QEMU is gone); see {run / 'qemu.log'} and {run / 'supervisor.log'}")
        # A panicked guest stays up (it does not reboot), so waits would only run out.
        log = run / "qemu.log"
        start = self.scanned.get(run, 0)
        try:
            with log.open("rb") as handle:
                handle.seek(start)
                data = handle.read()
        except FileNotFoundError:
            return
        # Keep the last partial line for the next scan.
        end = data.rfind(b"\n") + 1
        self.scanned[run] = start + end
        for line in data[:end].splitlines():
            if line.startswith(b"panic(cpu "):
                self.stop(run)
                raise RuntimeError(f"guest panicked: {line.decode('utf-8', 'replace')}; the VM was stopped, "
                                   f"re-run to resume (see {log})")
            if self.track_data_unlock and not self.data_unlock_seen and FIRST_DATA_UNLOCK in line:
                self.data_unlock_seen = True

    def rpc(self, run, method, *, timeout=120, **params):
        if self.commands.dry_run:
            self.commands.tool("vphoned_client.py", "--vsock", self.socket_for(run), method,
                               json.dumps(params, separators=(",", ":")))
            return None
        return rpc(self.cid, str(self.socket_for(run)), method, timeout=timeout, **params)

    def health(self, run, timeout, *, allow_restart=False):
        """Wait for HTTP health, returning False only when an opted-in restart is due."""
        if self.commands.dry_run:
            self.commands.tool("vphoned_client.py", "--vsock", self.socket_for(run), "health")
            return True
        started = time.monotonic()
        refused_since = None
        restart = False
        self.track_data_unlock = allow_restart
        self.data_unlock_seen = False

        def ready(remaining):
            nonlocal refused_since, restart
            try:
                answer = request(self.cid, str(self.socket_for(run)), "GET", "/v1/health",
                                 timeout=min(10, remaining))
            except VSOCK_REFUSED:
                if allow_restart:
                    now = time.monotonic()
                    if refused_since is None:
                        refused_since = now
                    if (self.data_unlock_seen and now - started >= VPHONED_RETRY_AFTER
                            and now - refused_since >= VPHONED_RETRY_REFUSED_FOR):
                        restart = True
                        return True
                raise
            except (OSError, ValueError):
                refused_since = None
                raise
            refused_since = None
            return answer.get("status") == "ok"

        try:
            self.wait_until(run, "vphoned health", timeout, ready, 1, slow=180)
            return not restart
        finally:
            self.track_data_unlock = False

    def boot_health(self, run, timeout, *, graphics=None):
        """Wait for a normal boot and return its ready run (which may be a replacement)."""
        allow_restart = (graphics is not None and run == self.started
                         and os.environ.get("WARWIN_VPHONED_BOOT_RETRY") == "1")
        try:
            if not self.health(run, timeout, allow_restart=allow_restart):
                self.commands.note(f"{run.name}: vphoned's vsock has repeatedly refused after iOS unlocked its "
                                   "data volume; powering off and restarting once")
                self.stop(run)
                run = self.normal(graphics, after=run)
                self.health(run, timeout)
            if run == self.started:
                self.started = None   # Do not auto-restart a boot that already reached health.
            return run
        except TimeoutError as exc:
            if self.commands.dry_run:
                raise
            refused = isinstance(exc.last_error, VSOCK_REFUSED)
            self.commands.note("vphoned never answered; powering the VM off")
            self.stop(run)
            raise RuntimeError(
                f"iOS did not come up within {timeout // 60:.0f} min: "
                + ("it never accepted a connection on vphoned's vsock port 1339"
                   if refused else f"vphoned did not answer ({exc.last_error or 'no reply'})")
                + f". The phone was powered off; start it again (iOS replays its file system journal, which "
                f"takes seconds). If this repeats, see {run / 'qemu.log'}") from exc
        except KeyboardInterrupt:
            if not self.commands.dry_run and run == self.started and (run / "state.json").is_file():
                self.stop(run)
            raise

    def wait_until(self, run, label, timeout, ready, interval, *, slow=None):
        self.commands.note(f"waiting for {label}; guest log: {run / 'qemu.log'}")
        started = time.monotonic()
        deadline = started + timeout if timeout else float("inf")
        last_error = None
        while (remaining := deadline - time.monotonic()) > 0:
            self.assert_running(run)
            try:
                if ready(remaining):
                    return
            except (OSError, ValueError) as exc:
                last_error = exc
            if slow is not None and time.monotonic() - started >= slow:
                self.commands.note(f"still waiting for {label} after {slow // 60:.0f} min "
                                   f"(last error: {last_error}); giving up after {timeout // 60:.0f} min")
                slow = None
            delay = min(interval, deadline - time.monotonic())
            if delay > 0:
                time.sleep(delay)
        error = TimeoutError(f"timed out waiting for {label}; see {run / 'qemu.log'}"
                             + (f" (last error: {last_error})" if last_error else ""))
        error.last_error = last_error
        raise error

    def unlock(self, run, timeout=600):
        if self.commands.dry_run:
            self.commands.note("try the vphoned bottom-edge swipe first if the passcode-free Lock Screen is lit")
            self.rpc(run, "screen.unlock", timeout_ms=60000)
            self.commands.note("if still locked: swipe up through QMP input-send-event (usb-touchscreen), "
                               "then as vphoned bottom-edge input.touch")
            return
        self.commands.note(f"unlocking the screen; guest log: {run / 'qemu.log'}")
        try:
            state = json.loads((run / "state.json").read_text(encoding="utf-8"))
            name = json.loads((run / "launch.json").read_text(encoding="utf-8"))["name"]
            port = state["ports"].get("qmp")
            qmp = (lambda: QMP(port, name)) if port else None
            unlock_guest(lambda method, timeout=120, **params: self.rpc(run, method, timeout=timeout, **params),
                         qmp, timeout=timeout, note=self.commands.note, alive=lambda: self.assert_running(run))
            self.commands.note("screen is unlocked")
        except TimeoutError as exc:
            print(f"warning: iOS is up but {exc}; swipe up in the window", file=sys.stderr)

    def launch_watchdog(self, run, scale=10):
        """Scale FrontBoard's launch watchdog (docs/TROUBLESHOOTING.md): the ~15 s limit for an
        app's first frame is wall-clock time, and cold launches under emulation exceeded it
        (Settings killed with 0x8badf00d). SpringBoard reads the default only when it starts, so a
        change restarts it once and unlocks again; the default persists across boots."""
        if self.commands.dry_run:
            self.rpc(run, "settings.set", domain="com.apple.springboard", key="FBLaunchWatchdogScale",
                     value=float(scale), type="float")
            return
        current = self.rpc(run, "settings.get", domain="com.apple.springboard", key="FBLaunchWatchdogScale")
        if current.get("value") == scale:
            return
        self.commands.note(f"FrontBoard launch watchdog x{scale}; restarting SpringBoard once")
        self.rpc(run, "settings.set", domain="com.apple.springboard", key="FBLaunchWatchdogScale",
                 value=float(scale), type="float")
        self.rpc(run, "services.kickstart", label="com.apple.SpringBoard", kill=True, force=True)
        # The restarted SpringBoard comes up on the Lock Screen; an unlock sent before it is up
        # reaches the old one (seen: the VM was left locked). Wait for the new Lock Screen.
        try:
            self.wait_until(run, "SpringBoard's Lock Screen", 120, lambda remaining: self.rpc(
                run, "device.info", timeout=min(30, remaining)).get("lock", {}).get("locked") is True, 3)
        except TimeoutError as exc:
            print(f"warning: {exc}", file=sys.stderr)
        self.unlock(run)

    def scale(self, run, scale, align32=False):
        """tools/set-scale.sh for Windows (docs/ADVANCED.md "Display scale"): set the guest device
        tree's scale, drop iOS's cached screen scale, shut the guest down, patch LLB's display scale
        in nvram.bin and write the matching gfx-res. The VM's 3x size is kept in gfx-res.3x."""
        three = self.path / "gfx-res.3x"
        if not three.is_file():
            status = self.commands.tool("display-scale.py", self.path / "nvram.bin", capture=True)
            if not self.commands.dry_run:
                if "boot video (3x)" not in status:
                    raise RuntimeError(f"the VM is not at 3x and has no gfx-res.3x; write its 3x size to {three}")
                gfx = self.path / "gfx-res"
                three.write_text(gfx.read_text(encoding="ascii") if gfx.is_file() else "1290x2796\n", encoding="ascii")
        width3, height3 = (int(v) for v in (three.read_text(encoding="ascii").strip() if three.is_file()
                                             else "1290x2796").split("x"))
        width = width3 // 3 * scale if not align32 else (width3 // 3 + 31) // 32 * 32 * scale
        size = f"{width3}x{height3}" if scale == 3 and not align32 else f"{width}x{height3 // 3 * scale}"
        try:
            # --wait-screen requires --json; the JSON result is not needed here (iOS 26 takes the
            # scale from LLB; the device tree matters for iOS 27).
            self.guest_tool(run, "guest-dt-scale.py", str(self.cid), str(scale), "--json", "--wait-screen", "120",
                            capture=not self.commands.dry_run)
        except subprocess.CalledProcessError:
            # iOS 26 takes the scale from LLB alone; iOS 27 also needs the device tree.
            print("warning: the guest device tree was not changed", file=sys.stderr)
        try:
            self.rpc(run, "files.remove", path=MOBILEGESTALT_CACHE, force=True)
        except (OSError, ValueError) as exc:
            self.commands.note(f"no MobileGestalt cache removed ({exc})")
        self.shutdown(run, 120, power_off=True)
        self.commands.tool("display-scale.py", self.path / "nvram.bin", "0" if scale == 3 else str(scale))
        if self.commands.dry_run:
            self.commands.note(f"write {size} to {self.path / 'gfx-res'}")
        else:
            (self.path / "gfx-res").write_text(size + "\n", encoding="ascii")
        return size

    def network(self, run, timeout=180):
        """Give the guest's NAT NIC a network service and wait for its IPv4 address.

        AppleVirtIOPCITransport marks the virtio NIC built-in, and iOS creates services on its
        own only for non-built-in adapters, so a NIC that appears after the first-boot set has
        none. /usr/sbin/addNetworkInterface creates the missing DHCP service; it is kept, so
        later boots skip this."""
        if self.commands.dry_run:
            self.commands.note("create the guest's network service with /usr/sbin/addNetworkInterface if it has no IPv4")
            return
        with open(self.path / "config.plist", "rb") as handle:
            if plistlib.load(handle).get("networkConfig", {}).get("mode", "nat") == "off":
                return

        def address():
            entries = self.rpc(run, "device.network", timeout=60).get("addresses", [])
            return next((e for e in entries if e.startswith("en") and "." in e.split()[-1]), None)

        if address():
            return
        self.commands.note("guest NIC has no IPv4 address; creating its network service")
        self.rpc(run, "script.eval", timeout=120,
                 source='JSON.stringify(proc.run("/usr/sbin/addNetworkInterface", [], ""))')
        try:
            self.wait_until(run, "guest IPv4 address", timeout, lambda remaining: address() is not None, 5)
        except TimeoutError:
            print("warning: the guest NIC got no IPv4 address; networking is unavailable", file=sys.stderr)
            return
        self.commands.note(f"guest network: {address()}")

    def shutting_down(self, run):
        """Whether launchd has begun shutting iOS down in this run (its serial log says so)."""
        try:
            log = (run / "qemu.log").read_bytes()
        except FileNotFoundError:
            return False
        return b"<Notice>: shutdown " in log or b"System reboot initiated by" in log

    def shutdown(self, run, timeout, *, power_off=False):
        """Shut iOS down through vphoned and wait for the supervisor's stopped marker.

        A refused vsock connection never reached vphoned, so nothing is shutting iOS down unless
        launchd already is (a shutdown asked for earlier ends vphoned first): that is known at
        once instead of after `timeout`. With power_off, such a guest, or one that does not finish
        in time, is powered off through QMP (iOS replays its APFS journal on the next start), and
        the reason is returned; without it, TimeoutError."""
        if not self.commands.dry_run:
            (run / PAUSE_READY).unlink(missing_ok=True)
        try:
            self.rpc(run, "system.shutdown", force=True)
        except (OSError, ValueError) as exc:
            # The guest may already be powering off and cut the reply short (seen as "missing or
            # invalid vphoned HTTP status"): the supervisor's stopped marker decides.
            failure = exc
        else:
            failure = None
        if self.commands.dry_run:
            return None
        unreachable = isinstance(failure, ConnectionRefusedError) and not self.shutting_down(run)
        deadline = time.monotonic() + (0 if unreachable else timeout)
        while not (run / "stopped").is_file():
            if time.monotonic() >= deadline:
                reason = (f"vphoned is not running ({failure})" if unreachable
                          else f"iOS did not finish within {timeout} s"
                          + (f"; shutdown request: {failure}" if failure else ""))
                if not power_off:
                    raise TimeoutError(f"VM did not shut down; see {run / 'qemu.log'} ({reason})")
                self.commands.note(f"iOS could not shut down ({reason}); powering the VM off")
                self.stop(run)
                return reason
            time.sleep(1)
        return None

    def guest_tool(self, run, script, *args, env=None, **options):
        env = os.environ.copy() if env is None else dict(env)
        env["VSOCK_UDS"] = str(self.socket_for(run))
        return self.commands.tool(script, *args, "--vsock", self.socket_for(run), env=env, **options)
