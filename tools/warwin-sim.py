#!/usr/bin/env python3
"""Drive a running Warwin phone like `xcrun simctl` (and idb) drive a Simulator, through vphoned.

    python tools/warwin-sim.py [--vm NAME|PATH] [--vsock TARGET] [--cid CID] [--json] COMMAND ...

On Windows the phone library is D:/warwin/Warwin/phones (override with $WARWIN_PHONES). Select the
only phone with an active run, or name one with --vm (or $WARWIN_VM), as
a name, a bundle path or a run directory. Its vphoned socket is the run's v.sock. --vsock (default
$VSOCK_UDS) names a socket directly. On Linux, the guest is reached by CID (default $CID or 3)
over AF_VSOCK or $VSOCK_DIR/CID.sock, as tools/vphoned_client.py does.

Coordinates are screen points (430x932 on the 3x iPhone17,3 guest), as in UIKit.

Not offered, because neither vphoned nor QEMU can do them: `push` (no APNs/remote-notification
simulation; `notify.post` posts a Darwin notification, which an app's push handlers never see),
`privacy` grants (no TCC method), `ui appearance` (no method). `forward` needs the Windows run's QMP
and a QEMU user-mode (slirp) netdev; it changes nothing in the guest. tools/warwin-mcp.py serves
the same operations to coding agents over MCP.
"""
import argparse
import base64
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile

# The embedded Windows Python ignores the script directory on sys.path.
sys.dont_write_bytecode = True
TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS.parent / "setup" / "lib"))
from vphoned_client import VphonedError, connect, request, rpc
from windows_setup import DEVICES, QMP, VM, Commands, lock_state, read_steps, unlock_guest

START_VM = TOOLS.parent / "setup" / "warwin.py"
SYSTEM_VERSION = "/System/Library/CoreServices/SystemVersion.plist"
# Upstream's built-in app download repair (not an Apple Account sign-in fix).
STORE_SERVICES = ("com.apple.appstored", "com.apple.itunesstored", "com.apple.appstorecomponentsd",
                  "com.apple.akd", "com.apple.amsaccountsd", "com.apple.appleaccountd")
STORE_HOSTS = ("apps.apple.com", "itunes.apple.com", "gsa.apple.com")
# input.button names; "lock" is the side button, checked to have locked.
BUTTONS = {"home": "home", "lock": "power", "power": "power", "volume-up": "volume-up",
           "volume-down": "volume-down", "mute": "mute", "wake": "wake"}
# A Face ID iPhone has no app switcher button. Its gesture, a swipe up from the bottom edge that
# rests before lifting, opens the switcher only as an edge touch (input.touch edge 2): from the
# plain touchscreen SpringBoard takes no system gesture. 0..1 screen fractions.
APP_SWITCHER = [(0.5, 0.99 - 0.37 * i / 12) for i in range(13)]
FAILURES = (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError,
            plistlib.InvalidFileException)


class Target:
    """One guest: its vphoned endpoint and, for a Windows supervisor run, the run's state."""

    def __init__(self, cid, vsock, vm=None, run=None, state=None, launch=None):
        self.cid, self.vsock, self.vm, self.run, self.state, self.launch = cid, vsock, vm, run, state, launch

    def rpc(self, method, timeout=30, **params):
        return rpc(self.cid, self.vsock, method, timeout=timeout, **params)

    def health(self, timeout=10):
        return request(self.cid, self.vsock, "GET", "/v1/health", timeout=timeout)

    def version(self):
        system = self.rpc("files.plist", path=SYSTEM_VERSION)["plist"]
        return {"version": system["ProductVersion"], "build": system["ProductBuildVersion"]}

    def qmp_connection(self):
        if not self.state or not self.state["ports"].get("qmp"):
            raise RuntimeError("this needs a Windows supervisor run (QMP); pass --vm, not only --vsock")
        return QMP(self.state["ports"]["qmp"], self.launch["name"])

    def qmp(self, command, **arguments):
        with self.qmp_connection() as connection:
            return connection(command, **arguments)

    def hmp(self, line):
        return self.qmp("human-monitor-command", **{"command-line": line})

    def http(self, method, path, *, body=None, length=0, out=None, timeout=600):
        """A raw vphoned HTTP exchange that streams: body is a binary file sent as the request body,
        out a binary file the 200 reply's body goes to. Returns (status, reply bytes when not out)."""
        with connect(self.cid, self.vsock, timeout) as sock:
            head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
            if body is not None:
                head += f"Content-Type: application/octet-stream\r\nContent-Length: {length}\r\n"
            sock.sendall((head + "\r\n").encode("ascii"))
            if body is not None:
                while chunk := body.read(1 << 20):
                    sock.sendall(chunk)
            with sock.makefile("rb") as reply:
                status = reply.readline(4096).split()
                if len(status) < 2 or not status[1].isdigit():
                    raise ValueError("missing or invalid vphoned HTTP status")
                size = None
                while (line := reply.readline(65536)) not in (b"\r\n", b""):
                    key, _, value = line.partition(b":")
                    if key.strip().lower() == b"content-length":
                        size = int(value)
                if size is None:
                    raise ValueError("missing vphoned Content-Length")
                code = int(status[1])
                if code != 200 or out is None:
                    data = reply.read(size)
                    if code != 200:
                        try:
                            error = json.loads(data).get("error", data)
                        except ValueError:
                            error = data[:200]
                        raise ValueError(f"{path.split('?')[0]}: {error} (HTTP {code})")
                    return code, data
                left = size
                while left and (chunk := reply.read(min(left, 1 << 20))):
                    out.write(chunk)
                    left -= len(chunk)
                if left:
                    raise ValueError(f"short download: {size - left} of {size} bytes")
                return code, size


def library():
    return Path(os.environ.get("VSETUP_DEVICES", DEVICES)).resolve()


def vm_cid(path):
    saved = path / "cid"
    return int(saved.read_text(encoding="ascii")) if saved.is_file() else 3


def running(path):
    """(run, state, launch) of the VM bundle's active supervisor run, or None."""
    active = VM(Commands(False), path, vm_cid(path)).running()
    if not active:
        return None
    run, state = active
    return run, state, json.loads((run / "launch.json").read_text(encoding="utf-8"))


def vm_path(name):
    """The VM bundle NAME names (a library name, bundle path or run directory), or the library's
    only VM when NAME is empty."""
    if not name:
        bundles = sorted(p.parent for p in library().glob("*/config.plist"))
        if len(bundles) != 1:
            raise RuntimeError(f"{len(bundles)} VMs in {library()}; choose one with --vm")
        return bundles[0]
    path = Path(name)
    path = (path if path.is_dir() else library() / name).resolve()
    if (path / "state.json").is_file():  # a run directory
        path = Path(json.loads((path / "state.json").read_text(encoding="utf-8"))["vm"]).resolve()
    if not (path / "config.plist").is_file():
        raise ValueError(f"no VM at {path}; see `list`")
    return path


def resolve(args):
    vsock = args.vsock or os.environ.get("VSOCK_UDS")
    cid = args.cid if args.cid is not None else int(os.environ.get("CID", "3"))
    name = args.vm or os.environ.get("WARWIN_VM")
    if not name and (vsock or sys.platform != "win32"):
        return Target(cid, vsock)
    if name:
        path = vm_path(name)
        found = running(path)
        if not found:
            raise RuntimeError(f"{path.name} is not running; start it with `boot` (setup/warwin.py)")
    else:
        active = [(p, found) for p in sorted(library().glob("*/config.plist"))
                  if (found := running(p.parent))]
        if len(active) != 1:
            raise RuntimeError(f"{len(active)} running VMs in {library()}; choose one with --vm")
        path, found = active[0][0].parent, active[0][1]
    run, state, launch = found
    if state["mode"] != "normal" or not launch.get("vsock_uds"):
        raise RuntimeError(f"{path.name} runs in {state['mode']} mode without vphoned: {run}")
    return Target(args.cid if args.cid is not None else launch.get("cid", 3),
                  vsock or launch["vsock_uds"], path, run, state, launch)


def emit(args, result, text):
    print(json.dumps(result, indent=2) if args.json else text)


# Operations shared with tools/warwin-mcp.py: each returns data and prints nothing.

def status(t):
    health = t.health(30)
    result = {"vm": str(t.vm) if t.vm else None, "run": str(t.run) if t.run else None, "vsock": t.vsock,
              "cid": t.cid, "health": {k: v for k, v in health.items() if k != "capabilities"},
              "capabilities": " ".join(health.get("capabilities", []))}
    if t.state:
        result.update(mode=t.state["mode"], ecid=t.state["ecid"], qmp_port=t.state["ports"]["qmp"],
                      qemu_pid=t.state["pids"].get("qemu"))
    result["guest"] = t.version()
    for key, call in (("lock", lambda: lock_state(t.rpc)), ("foreground", lambda: t.rpc("apps.foreground", timeout=60)),
                      ("screen", lambda: t.rpc("display.metrics", timeout=30))):
        try:
            result[key] = call()
        except FAILURES as exc:
            result[key] = {"error": str(exc)}
    return result


def screenshot(t, max_dimension=None, quality=None):
    """(JPEG bytes, metadata) of the guest screen; max_dimension scales it down in the guest."""
    params = {k: v for k, v in (("max_dimension", max_dimension), ("quality", quality)) if v is not None}
    frame = t.rpc("screen.screenshot", timeout=120, **params)
    data = base64.b64decode(frame.pop("data"), validate=True)
    return data, frame


def compact(element):
    """The parts of a ui.tree element an agent acts on, in points: frame [x, y, width, height] and
    tap, the point vphoned taps for it (the frame's center)."""
    out = {k: element[k] for k in ("role", "label", "identifier", "value") if element.get(k) not in (None, "")}
    frame = element.get("frame") or {}
    if all(k in frame for k in ("x", "y", "width", "height")):
        out["frame"] = [round(frame[k], 1) for k in ("x", "y", "width", "height")]
    if "x" in element and "y" in element:
        out["tap"] = [round(element["x"], 1), round(element["y"], 1)]
    if element.get("clickable"):
        out["clickable"] = True
    if element.get("enabled") is False:
        out["enabled"] = False
    return out


def _ax_rpc(t, method, timeout=90, **params):
    """Retry only an explicit, pre-action flat AX list failure, never an ambiguous dispatch."""
    if os.environ.get("WARWIN_AX_RETRY") == "0":
        return t.rpc(method, timeout=timeout, **params)

    # IcliKit queries the verified foreground app's flat AX list before selecting
    # or tapping. AX can be unready even after RunningBoard reports the app foregrounded.
    # Do not turn a failed query into an empty tree (in particular for wait_gone).
    start = time.monotonic()
    wait_ms = params.get("timeout_ms")
    budget = timeout if wait_ms is None else wait_ms / 1000
    delays = iter((0.25, 0.5, 1.0, 2.0))
    elapsed = 0
    while True:
        try:
            result = t.rpc(method, timeout=timeout - elapsed, **params)
        except VphonedError as exc:
            error = exc.error
            if (exc.status != 400 or not isinstance(error, dict) or error.get("code") != "failed"
                    or error.get("message") not in ("AX element query failed (-25215)",
                                                    "AX element query failed (-25216)")):
                raise
            delay = next(delays, None)
            if delay is None or time.monotonic() - start + delay >= budget:
                raise
            time.sleep(delay)
            elapsed = time.monotonic() - start
            if elapsed >= budget:
                raise
            if wait_ms is not None:
                params["timeout_ms"] = wait_ms - int(elapsed * 1000)
        else:
            if wait_ms is not None and elapsed:
                result["waited_ms"] += int(elapsed * 1000)
            return result


def describe_ui(t, clickable_only=False, max_elements=500):
    """The frontmost app's visible accessibility elements, compacted (ui.tree, flat)."""
    tree = _ax_rpc(t, "ui.tree", visible_only=True, clickable_only=clickable_only, max_elements=max_elements)
    return {"pid": tree.get("pid"), "count": tree.get("count"), "truncated": bool(tree.get("truncated")),
            "elements": [compact(e) for e in tree.get("elements") or []]}


def describe_text(described):
    lines = [f"frontmost app pid {described['pid']}: {described['count']} visible elements"
             f"{' (truncated)' if described['truncated'] else ''}; points: frame x,y wxh, tap x,y"]
    for e in described["elements"]:
        words = [f"[{e.get('role', '?')}]"]
        if "label" in e:
            words.append(json.dumps(e["label"], ensure_ascii=False))
        if "identifier" in e:
            words.append(f"id={e['identifier']}")
        if "value" in e:
            words.append(f"value={json.dumps(e['value'], ensure_ascii=False)}")
        if e.get("frame"):
            x, y, w, h = e["frame"]
            words.append(f"frame {x:g},{y:g} {w:g}x{h:g}")
        if e.get("tap"):
            words.append(f"tap {e['tap'][0]:g},{e['tap'][1]:g}")
        words += (["clickable"] if e.get("clickable") else []) + (["disabled"] if e.get("enabled") is False else [])
        lines.append(" ".join(words))
    return "\n".join(lines)


def tap_element(t, text=None, identifier=None, role=None, match="contains", index=0):
    params = {k: v for k, v in (("text", text), ("identifier", identifier), ("role", role)) if v}
    if not params.keys() & {"text", "identifier"}:
        raise ValueError("pass a label text or an identifier")
    return _ax_rpc(t, "ui.tap_element", match=match, index=index, **params)


def wait_element(t, text=None, identifier=None, gone=False, timeout=10.0, role=None, match="contains"):
    params = {k: v for k, v in (("text", text), ("identifier", identifier), ("role", role)) if v}
    if not params.keys() & {"text", "identifier"}:
        raise ValueError("pass a label text or an identifier")
    return _ax_rpc(t, "ui.wait_gone" if gone else "ui.wait", timeout=timeout + 60, match=match,
                  timeout_ms=int(timeout * 1000), **params)


def press_button(t, name):
    if name == "app-switcher":
        def touch(phase, x, y):
            t.rpc("input.touch", timeout=30, phase=phase, x=x, y=y, edge=2)

        touch("down", *APP_SWITCHER[0])
        try:
            for point in APP_SWITCHER[1:]:
                time.sleep(0.04)
                touch("move", *point)
            for i in range(8):  # rest, with tiny moves, so the release is not a flick home
                time.sleep(0.2)
                touch("move", APP_SWITCHER[-1][0], APP_SWITCHER[-1][1] - 0.002 * (i % 2))
        finally:
            touch("up", *APP_SWITCHER[-1])
        return {"button": name}
    result = t.rpc("input.button", timeout=30, name=BUTTONS[name])
    if name == "lock":
        # The power press is only a lock if the screen went off: a press the guest sees as
        # held opens Siri instead (seen on the Windows QEMU guest).
        deadline = time.monotonic() + 10
        while not ((screen := lock_state(t.rpc)).get("locked") and screen.get("screen_off")):
            if time.monotonic() > deadline:
                raise RuntimeError(f"the power press did not lock the guest (lock state: {screen})")
            time.sleep(0.5)
        result["screen"] = screen
    return result


def unlock(t, timeout=300):
    qmp = t.qmp_connection if t.state and t.state["ports"].get("qmp") else None
    return unlock_guest(t.rpc, qmp, timeout=timeout, note=lambda message: print(message, file=sys.stderr))


ACCESSIBILITY_DOMAIN = "com.apple.Accessibility"


# Liquid Glass "off" is iOS's own Reduce Transparency (Settings > Accessibility > Display & Text Size),
# the key Settings writes: glass draws as opaque fills, without the blur and refraction passes. iOS 26
# has no off switch; Display & Brightness > Liquid Glass only picks Clear or Tinted. The SwiftUI
# Solarium feature-flag override, the other candidate, reverts apps to the iOS 18 design but leaves
# SpringBoard's Dock and Control Center as blank white shapes (docs/APP-DEVELOPMENT-WINDOWS.md).
GLASS_KEY = "EnhancedBackgroundContrastEnabled"
# libAccessibility's cache and status notifications for that key: running apps restyle at once.
GLASS_NOTIFICATIONS = ("com.apple.accessibility.cache.enhance.background.contrast",
                       "com.apple.accessibility.enhance.background.contrast.status")


def liquid_glass(t):
    """"on" (iOS's default) or "off" (Reduce Transparency set)."""
    value = t.rpc("settings.get", timeout=30, domain=ACCESSIBILITY_DOMAIN, key=GLASS_KEY).get("value")
    return "off" if value else "on"


def set_liquid_glass(t, state, respring=True, timeout=300):
    """Turn Liquid Glass on, off or (state "toggle") over; the preference persists across reboots.
    A change restarts SpringBoard, since a live switch leaves Control Center half-restyled, then
    gets past the Lock Screen it comes back to."""
    before = liquid_glass(t)
    if state == "toggle":
        state = "on" if before == "off" else "off"
    if state == "off":
        t.rpc("settings.set", timeout=30, domain=ACCESSIBILITY_DOMAIN, key=GLASS_KEY, type="int", value=1)
    else:  # iOS's default is the key's absence
        t.rpc("settings.delete", timeout=30, domain=ACCESSIBILITY_DOMAIN, key=GLASS_KEY)
    for name in GLASS_NOTIFICATIONS:
        t.rpc("notify.post", timeout=30, name=name)
    result = {"liquid_glass": state, "changed": state != before}
    if result["changed"] and respring:
        result["respring"] = t.rpc("system.respring", timeout=90, force=True)
        if not result["respring"].get("restarted"):
            raise RuntimeError(f"Liquid Glass is {state}, but SpringBoard did not restart: {result['respring']}")
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:  # the old SpringBoard's state can still read unlocked
            time.sleep(3)
            try:
                if lock_state(t.rpc).get("locked"):
                    break
            except (OSError, ValueError):
                pass
        result["unlock"] = unlock(t, timeout)
    return result


MOTION_KEY = "ReduceMotionEnabled"
MOTION_NOTIFICATIONS = ("com.apple.accessibility.cache.reduce.motion",
                        "com.apple.accessibility.reduce.motion.status")


def reduce_motion(t):
    value = t.rpc("settings.get", timeout=30, domain=ACCESSIBILITY_DOMAIN, key=MOTION_KEY).get("value")
    return "on" if value else "off"


def set_reduce_motion(t, state):
    """Set iOS's Reduce Motion preference without changing Prefer Cross-Fade Transitions."""
    changed = reduce_motion(t) != state
    if changed:
        if state == "on":
            t.rpc("settings.set", timeout=30, domain=ACCESSIBILITY_DOMAIN, key=MOTION_KEY, type="int", value=1)
        else:
            t.rpc("settings.delete", timeout=30, domain=ACCESSIBILITY_DOMAIN, key=MOTION_KEY)
        for notification in MOTION_NOTIFICATIONS:
            t.rpc("notify.post", timeout=30, name=notification)
    return {"reduce_motion": state, "changed": changed}


def swipe(t, x1, y1, x2, y2, seconds=0.3):
    return t.rpc("input.swipe", timeout=90, **{"from": [x1, y1], "to": [x2, y2], "seconds": seconds})


def type_text(t, text, delay_ms=30, paste=False):
    if paste:
        return t.rpc("input.paste", timeout=60, text=text)
    return t.rpc("input.type", timeout=max(30, len(text) * (delay_ms + 50) / 1000 + 30), text=text, delay_ms=delay_ms)


def list_apps(t, filter="all"):
    apps, cursor = [], None
    while True:
        page = t.rpc("apps.list", timeout=90, filter=filter, limit=1000, **({"cursor": cursor} if cursor else {}))
        apps += page.get("apps") or []
        if not page.get("truncated"):
            return apps
        cursor = page["next_cursor"]


def wait_foreground(t, bundle_id, timeout):
    deadline = time.monotonic() + timeout
    last = None
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            last = t.rpc("apps.foreground", timeout=max(1.0, remaining))
            if last.get("bundle_id") == bundle_id and last.get("verified") is True:
                return last
        except FAILURES as exc:
            last = str(exc)
        time.sleep(0.5)
    raise TimeoutError(f"{bundle_id} did not come to the foreground in {timeout:g} s; last: {last}")


def launch(t, bundle_id, url=None, wait=False, timeout=45):
    result = t.rpc("apps.launch", timeout=90, bundle_id=bundle_id, **({"url": url} if url else {}))
    if wait:
        result["foreground"] = wait_foreground(t, bundle_id, timeout)
    return result


def install(t, ipa):
    """Run tools/install-ipa.py (upload, then apps.install signs in the guest); returns its output."""
    endpoint = ["--vsock", t.vsock] if t.vsock else ["--cid", str(t.cid)]
    done = subprocess.run([sys.executable, "-B", "-u", TOOLS / "install-ipa.py", str(ipa), *endpoint],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1800)
    output = (done.stdout + done.stderr).strip()
    if done.returncode:
        raise RuntimeError(output or f"install-ipa.py exited with {done.returncode}")
    return output


def executable_of(t, bundle_id):
    executable = t.rpc("apps.info", timeout=60, bundle_id=bundle_id).get("executable")
    if not executable:
        raise RuntimeError(f"apps.info gave no executable for {bundle_id}")
    return Path(executable).name


def logs_capture(t, seconds=10.0, process=None, bundle_id=None, subsystem=None, level=None, contains=None,
                 max_lines=5000):
    """Log lines the guest writes during the next `seconds` (at most 60; logs.syslog)."""
    if bundle_id and not process:
        process = executable_of(t, bundle_id)
    params = {k: v for k, v in (("process", process), ("subsystem", subsystem), ("level", level),
                                ("message_contains", contains)) if v}
    return t.rpc("logs.syslog", timeout=seconds + 90, seconds=seconds, max_lines=max_lines, **params)


def crash_reports(t, bundle_id=None, limit=20):
    """The newest crash reports (logs.crashes), optionally of one app."""
    params = {"bundle_id": bundle_id} if bundle_id else {}
    return t.rpc("logs.crashes", timeout=60, limit=limit, **params).get("crashes") or []


def crash_summary(text, frames=20):
    """The headline of an .ips report: what ended the process and the crashed thread's frames."""
    header, _, body = text.partition("\n")
    try:
        head, report = json.loads(header), json.loads(body)
    except ValueError:
        return text[:4000]
    lines = [f"{head.get('app_name') or head.get('name')} {head.get('bundleID', '')} {head.get('timestamp', '')} "
             f"{head.get('os_version', '')}"]
    for key in ("exception", "termination", "asi"):
        if report.get(key):
            lines.append(f"{key}: {json.dumps(report[key], ensure_ascii=False)[:1500]}")
    threads, images = report.get("threads") or [], report.get("usedImages") or []
    crashed = next((th for th in threads if th.get("triggered")), None)
    if crashed:
        lines.append("crashed thread:")
        for frame in crashed.get("frames", [])[:frames]:
            index = frame.get("imageIndex", -1)
            image = images[index] if 0 <= index < len(images) else {}
            lines.append(f"  {image.get('name', '?'):32} {frame.get('symbol', '')}"
                         f"{' + ' + str(frame['symbolLocation']) if 'symbolLocation' in frame else ''}"
                         f" (offset {frame.get('imageOffset')})")
    return "\n".join(lines)


def log_line(entry, with_process=True):
    where = "/".join(x for x in (entry.get("subsystem"), entry.get("category")) if x)
    proc = f"{entry.get('process', '')} " if with_process else ""
    return f"{(entry.get('date') or '')[11:19]} {proc}{entry.get('level', '')} {where}: {entry.get('message', '')}"


def container(t, bundle_id, kind="data"):
    """An app's bundle (kind app) or data container (kind data) path in the guest."""
    if kind == "app":
        info = t.rpc("apps.info", timeout=60, bundle_id=bundle_id)
        path = info.get("path") or info.get("bundle_path")
    else:
        path = t.rpc("apps.data_dir", timeout=60, bundle_id=bundle_id).get("data_path")
    if not path:
        raise RuntimeError(f"no {kind} container for {bundle_id}")
    return path


def guest_path(t, path, bundle_id=None):
    """PATH in the guest: absolute, or relative to the app's data container with bundle_id."""
    if bundle_id:
        return f"{container(t, bundle_id).rstrip('/')}/{path.lstrip('/')}"
    if not path.startswith("/"):
        raise ValueError(f"{path}: a guest path must be absolute (or pass the app's bundle id)")
    return path


def push_file(t, local, remote, bundle_id=None, mode="644"):
    local = Path(local)
    remote = guest_path(t, remote, bundle_id)
    if remote.endswith("/"):
        remote += local.name
    query = urllib.parse.urlencode({"path": remote, "mode": mode}, quote_via=urllib.parse.quote)
    with local.open("rb") as body:
        _, reply = t.http("PUT", f"/v1/files/content?{query}", body=body, length=local.stat().st_size)
    result = {"path": remote, "bytes": local.stat().st_size}
    if bundle_id:
        # vphoned writes as root; the app runs as mobile and could not change the file.
        result["chown"] = t.rpc("files.chown", path=remote, owner="mobile:mobile")
    return result


def pull_file(t, remote, local, bundle_id=None):
    remote = guest_path(t, remote, bundle_id)
    local = Path(local)
    if local.is_dir():
        local /= Path(remote).name
    local.parent.mkdir(parents=True, exist_ok=True)
    partial = local.with_name(local.name + ".partial")
    with partial.open("wb") as out:
        _, size = t.http("GET", f"/v1/files/content?path={urllib.parse.quote(remote)}", out=out)
    partial.replace(local)
    return {"path": remote, "local": str(local), "bytes": size}


def list_files(t, path, bundle_id=None):
    path = guest_path(t, path, bundle_id)
    entries, cursor = [], None
    while True:
        page = t.rpc("files.list", timeout=60, path=path, limit=1000, **({"cursor": cursor} if cursor else {}))
        entries += page.get("entries") or page.get("files") or []
        if not page.get("truncated"):
            return {"path": path, "entries": entries}
        cursor = page["next_cursor"]


def start_vm(name=None, unlock=True, window=True):
    """setup/warwin.py: boot (or find the running) VM, then unlock it. Returns its output."""
    argv = [sys.executable, "-B", "-u", START_VM, str(vm_path(name or os.environ.get("WARWIN_VM")))]
    argv += [] if unlock else ["--no-unlock"]
    argv += [] if window else ["--no-window"]
    done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3600)
    output = (done.stdout + done.stderr).strip()
    if done.returncode:
        raise RuntimeError(output or f"warwin.py exited with {done.returncode}")
    return output


def stop_vm(name=None, dry_run=False):
    argv = [sys.executable, "-B", "-u", START_VM, str(vm_path(name or os.environ.get("WARWIN_VM"))), "--stop"]
    done = subprocess.run(argv + (["--dry-run"] if dry_run else []), stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=600)
    output = (done.stdout + done.stderr).strip()
    if done.returncode:
        raise RuntimeError(output or f"warwin.py --stop exited with {done.returncode}")
    return output


def ffmpeg():
    found = os.environ.get("FFMPEG") or shutil.which("ffmpeg")
    return found if found and Path(found).is_file() else None


def record_video(t, out, fps=4.0, seconds=None, max_dimension=960, stop=lambda: False, progress=None):
    """Screenshots at up to `fps` until `seconds` pass or stop() is true, kept as FRAMES/NNNNN.jpg with
    an ffconcat list of their real durations; then encoded to `out` when ffmpeg is found."""
    out = Path(out).resolve()
    frames = out.with_suffix("").with_name(out.stem + "-frames")
    frames.mkdir(parents=True, exist_ok=True)
    taken, start = [], time.monotonic()
    while not stop() and (seconds is None or time.monotonic() - start < seconds):
        due = start + len(taken) / fps
        if (delay := due - time.monotonic()) > 0:
            time.sleep(delay)
        at = time.monotonic() - start
        data, _ = screenshot(t, max_dimension=max_dimension)
        path = frames / f"{len(taken):05d}.jpg"
        path.write_bytes(data)
        taken.append((path, at))
        if progress:
            progress(len(taken), at)
    elapsed = time.monotonic() - start
    if not taken:
        raise RuntimeError("no frame was captured")
    lines = ["ffconcat version 1.0"]
    for i, (path, at) in enumerate(taken):
        end = taken[i + 1][1] if i + 1 < len(taken) else elapsed
        lines += [f"file '{path.name}'", f"duration {max(end - at, 0.001):.3f}"]
    lines.append(f"file '{taken[-1][0].name}'")  # the concat demuxer drops the last duration otherwise
    (frames / "frames.ffconcat").write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = {"frames": len(taken), "seconds": round(elapsed, 2), "achieved_fps": round(len(taken) / elapsed, 2),
              "frames_dir": str(frames)}
    if tool := ffmpeg():
        done = subprocess.run([tool, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                               "-i", str(frames / "frames.ffconcat"), "-vf",
                               "pad=ceil(iw/2)*2:ceil(ih/2)*2,format=yuv420p", "-r", str(max(fps, 1)),
                               "-c:v", "libx264", str(out)], capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError(f"ffmpeg failed: {done.stderr.strip()}")
        result["video"] = str(out)
        shutil.rmtree(frames)
        del result["frames_dir"]
    else:
        result["note"] = (f"ffmpeg not found (PATH or $FFMPEG): frames kept; encode later with "
                          f"ffmpeg -f concat -safe 0 -i {frames / 'frames.ffconcat'} -vf format=yuv420p {out}")
    return result


# Command-line handlers.

def cmd_list(args):
    rows = []
    for config in sorted(library().glob("*/config.plist")):
        path = config.parent
        row = {"name": path.name, "path": str(path), "created": "booted" in read_steps(path), "state": "Shutdown"}
        try:
            found = running(path)
        except FAILURES as exc:
            row.update(state="Unknown", error=str(exc))
            found = None
        if found:
            run, state, launch_ = found
            row.update(state="Booted", mode=state["mode"], run=str(run), ecid=state["ecid"],
                       vsock=launch_.get("vsock_uds"))
            if state["mode"] == "normal" and launch_.get("vsock_uds"):
                target = Target(launch_.get("cid", 3), launch_["vsock_uds"])
                try:
                    row.update(ios=target.health(5).get("ios"), **target.version())
                except FAILURES as exc:
                    row["vphoned"] = f"unreachable: {exc}"
        rows.append(row)
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    print(f"== Devices ({library()}) ==")
    for row in rows:
        detail = ", ".join(x for x in (
            row.get("mode"), row.get("version") and f"iOS {row['version']} ({row['build']})",
            row.get("vphoned"), row.get("error"), None if row["created"] else "not created") if x)
        print(f"    {row['name']} ({row.get('ecid', '-')}) ({row['state']}){f' [{detail}]' if detail else ''}")


def cmd_status(args):
    print(json.dumps(status(resolve(args)), indent=2))


def cmd_app_store_status(args):
    t = resolve(args)
    overrides = t.rpc("services.disabled")["disabled"]
    services = {label: overrides.get(label) for label in STORE_SERVICES}
    probes = {}
    for host in STORE_HOSTS:
        try:
            probes[host] = t.rpc("network.resolve", timeout=10, host=host, family="ipv4",
                                 port=443, first_only=True, timeout_ms=5000)
        except (OSError, VphonedError) as exc:
            probes[host] = {"rpc_error": str(exc)}

    lines = ["Store and account launchd overrides:"]
    for label, disabled in services.items():
        state = ("disabled" if disabled is True else
                 "explicitly enabled" if disabled is False else "no override reported")
        lines.append(f"  {label}: {state}")
    lines.append("Guest IPv4 DNS and TCP/443 (first address only):")
    for host, probe in probes.items():
        if "rpc_error" in probe:
            detail = f"probe unavailable: {probe['rpc_error']}"
        elif probe.get("status") != "resolved":
            detail = f"DNS {probe.get('status', 'unknown')}"
            if message := probe.get("message"):
                detail += f" ({message})"
        elif addresses := probe.get("addresses"):
            first = addresses[0]
            detail = f"{first['address']}, TCP {first.get('connect', 'not reported')}"
            if error := first.get("connect_error"):
                detail += f" ({error})"
        else:
            detail = "no IPv4 address returned"
        lines.append(f"  {host}: {detail}")
    limit = "Does not check TLS, Apple Account sign-in, or app downloads."
    lines.append(limit)
    emit(args, {"launchd_disabled_overrides": services, "ipv4_tcp_443": probes, "limit": limit}, "\n".join(lines))


def cmd_app_store_search(args):
    query = urllib.parse.urlencode(dict(term=args.term.strip(), country=args.country, media="software",
                                       entity="software", limit=args.limit))
    with urllib.request.urlopen("https://itunes.apple.com/search?" + query, timeout=12) as response:
        matches = json.load(response)["results"]
    apps = []
    for item in matches:
        app_id, name = item.get("trackId"), item.get("trackName")
        if type(app_id) is not int or app_id <= 0 or not name:
            continue
        apps.append(dict(id=app_id, name=name, developer=item.get("artistName"), price=item.get("formattedPrice"),
                         url=f"https://apps.apple.com/{args.country}/app/id{app_id}"))
    lines = [f"Apple App Store ({args.country.upper()}) - public listings only"]
    for app in apps:
        details = " | ".join(x for x in (app["name"], app["developer"], app["price"]) if x)
        lines.extend((details, f"  {app['url']}"))
    if not apps:
        lines.append("No matching apps.")
    emit(args, {"country": args.country, "apps": apps}, "\n".join(lines))


def cmd_boot(args):
    print(start_vm(args.vm, unlock=not args.no_unlock, window=not args.no_window))


def cmd_shutdown(args):
    print(stop_vm(args.vm, dry_run=args.dry_run))


def cmd_unlock(args):
    result = unlock(resolve(args), args.timeout)
    emit(args, result, f"unlocked: {json.dumps(result)}")


def ipa_app(ipa):
    """(bundle id, display name) from the .ipa's Payload/NAME.app/Info.plist."""
    with zipfile.ZipFile(ipa) as z:
        name = next((n for n in z.namelist() if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n)), None)
        if name is None:
            raise ValueError(f"{ipa}: no Payload/*.app/Info.plist; not an iOS app archive")
        info = plistlib.loads(z.read(name))
    bundle_id = info["CFBundleIdentifier"]
    return bundle_id, info.get("CFBundleDisplayName") or info.get("CFBundleName") or bundle_id


def wait_for_installed_app(t, bundle_id, timeout=60):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            info = t.rpc("apps.info", timeout=min(4, remaining), bundle_id=bundle_id)
            if info.get("bundle_id") == bundle_id and info.get("bundle_path"):
                return info.get("encrypted") is True
        except FAILURES:
            pass  # The install can finish before iOS publishes it to Launch Services.
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    raise TimeoutError("iOS has not listed the installed app yet")


def cmd_install(args):
    t = resolve(args)
    bundle_id, name = ipa_app(args.ipa) if args.launch else (None, None)
    print(install(t, args.ipa))
    if args.launch:
        if wait_for_installed_app(t, bundle_id):
            print(f"protected {bundle_id}")
            raise RuntimeError("Installed, but protected by App Store FairPlay; not opened.")
        print(f"registered {bundle_id}")
        launch(t, bundle_id)
        print(f"launched {name} ({bundle_id})")


def cmd_launch(args):
    result = launch(resolve(args), args.bundle_id, args.url, args.wait_for_foreground, args.timeout)
    warning = f" (warning: {result['warning']})" if result.get("warning") else ""
    emit(args, result, f"{args.bundle_id}: {result['pid']}{warning}")


def cmd_terminate(args):
    result = resolve(args).rpc("apps.terminate", timeout=60, bundle_id=args.bundle_id)
    pids = ", ".join(map(str, result.get("pids") or [])) or "-"
    emit(args, result, f"{args.bundle_id}: {'already stopped' if result.get('already_stopped') else 'terminated'} (pids {pids})")


def cmd_uninstall(args):
    result = resolve(args).rpc("apps.uninstall", timeout=120, bundle_id=args.bundle_id, force=True)
    emit(args, result, f"uninstalled {result.get('uninstalled', args.bundle_id)}")


def cmd_listapps(args):
    apps = list_apps(resolve(args), args.filter)
    if args.json:
        print(json.dumps(apps, indent=2))
        return
    for app in apps:
        flag = " running" if app.get("running") else ""
        print(f"{app.get('bundle_id', '?'):48} {app.get('name', '')!s:28} {app.get('version', '')!s:12} "
              f"{app.get('type', '')}{flag}")


def cmd_container(args):
    path = container(resolve(args), args.bundle_id, args.kind)
    emit(args, {"bundle_id": args.bundle_id, "kind": args.kind, "path": path}, path)


def powershell_capture(out, *convert):
    if sys.platform != "win32":
        raise RuntimeError("PNG conversion and desktop capture use Windows PowerShell; save the guest image as .jpg")
    done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                           TOOLS / "windows-screen-capture.ps1", "-Out", out, *convert],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise RuntimeError(done.stderr.strip() or "windows-screen-capture.ps1 failed")
    return json.loads(done.stdout)


def cmd_screenshot(args):
    t = resolve(args)
    data, frame = screenshot(t, args.max_dimension, args.quality)
    if args.file == "-":
        if args.type == "png":
            raise ValueError("stdout gets the guest's JPEG; write PNG to a file")
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        return
    out = Path(args.file).resolve()
    kind = args.type or ("jpeg" if out.suffix.lower() in (".jpg", ".jpeg") else "png")
    out.parent.mkdir(parents=True, exist_ok=True)
    if frame["mime_type"] == f"image/{kind}":
        out.write_bytes(data)
    elif kind == "png":
        with tempfile.TemporaryDirectory(dir=out.parent, prefix=".warwin-sim-") as scratch:
            source = Path(scratch) / "guest.jpg"
            source.write_bytes(data)
            powershell_capture(out, "-Convert", source)
    else:
        raise ValueError(f"vphoned returned {frame['mime_type']}, not image/{kind}")
    result = {"path": str(out), "type": kind, "width": frame["width"], "height": frame["height"],
              "points": [frame.get("point_width"), frame.get("point_height")], "bytes": out.stat().st_size}
    text = f"Wrote screenshot to: {out} ({frame['width']}x{frame['height']})"
    if args.desktop:
        desktop = Path(out.with_name(out.stem + "-desktop.png") if args.desktop is True else args.desktop).resolve()
        result["desktop"] = {"path": str(desktop), **powershell_capture(desktop)}
        text += f"\nWrote Windows desktop to: {desktop} ({result['desktop']['width']}x{result['desktop']['height']})"
    emit(args, result, text)


def cmd_record(args):
    t = resolve(args)
    print(f"recording {'until interrupted' if args.seconds is None else f'{args.seconds:g} s'} at up to "
          f"{args.fps:g} frames/s ...", file=sys.stderr)
    interrupted = []

    def stop():
        return bool(interrupted)

    try:
        import signal
        signal.signal(signal.SIGINT, lambda *_: interrupted.append(True))
    except (ValueError, OSError):
        pass
    result = record_video(t, args.file, args.fps, args.seconds, args.max_dimension, stop,
                          lambda n, at: print(f"\rframe {n} at {at:.1f} s", end="", file=sys.stderr, flush=True))
    print(file=sys.stderr)
    emit(args, result, json.dumps(result, indent=2))


def cmd_openurl(args):
    result = resolve(args).rpc("apps.open_url", timeout=60, url=args.url)
    emit(args, result, f"opened {result.get('url', args.url)}{' in ' + result['bundle_id'] if result.get('bundle_id') else ''}")


def cmd_location(args):
    t = resolve(args)
    if args.action == "set":
        result = t.rpc("location.set", timeout=30, latitude=args.latitude, longitude=args.longitude)
    elif args.action == "clear":
        result = t.rpc("location.clear", timeout=30)
    elif args.action == "get":
        result = t.rpc("location.current", timeout=40, timeout_ms=30000)
    else:  # location.set refuses while the guest's Location Services are off
        state = {} if args.state is None else {"enabled": args.state == "on"}
        result = t.rpc("location.services", timeout=30, **state)
    emit(args, result, json.dumps(result))


def cmd_pbcopy(args):
    text = args.text if args.text is not None else sys.stdin.read()
    result = resolve(args).rpc("clipboard.set", text=text)
    emit(args, result, f"copied {len(text)} characters (change {result.get('change_count')})")


def cmd_pbpaste(args):
    result = resolve(args).rpc("clipboard.get")
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        sys.stdout.write(result.get("text") or "")


def cmd_ui(args):
    t = resolve(args)
    if args.action == "describe":
        described = describe_ui(t, args.clickable_only, args.max_elements)
        print(json.dumps(described, indent=2, ensure_ascii=False) if args.json else describe_text(described))
        return
    if args.action == "tap":
        result = t.rpc("input.tap", timeout=60, x=args.x, y=args.y)
    elif args.action == "double-tap":
        result = t.rpc("input.double_tap", timeout=60, x=args.x, y=args.y)
    elif args.action == "long-press":
        result = t.rpc("input.long_press", timeout=60 + args.seconds, x=args.x, y=args.y, seconds=args.seconds)
    elif args.action == "tap-element":
        result = tap_element(t, args.text, args.identifier, args.role, args.match, args.index)
    elif args.action == "wait":
        result = wait_element(t, args.text, args.identifier, args.gone, args.timeout, args.role, args.match)
    elif args.action == "element-at":
        result = t.rpc("ui.element_at", timeout=60, x=args.x, y=args.y)
    elif args.action == "swipe":
        result = swipe(t, args.x1, args.y1, args.x2, args.y2, args.seconds)
    elif args.action == "type":
        result = type_text(t, args.text, args.delay_ms, args.paste)
    elif args.action == "key":
        result = t.rpc("input.key", timeout=30, name=args.name)
    elif args.action == "liquid-glass":
        if args.state == "status":
            result = {"liquid_glass": liquid_glass(t)}
        else:
            result = set_liquid_glass(t, args.state, not args.no_respring)
        text = f"Liquid Glass {result['liquid_glass']}"
        if "changed" in result:
            text += "" if result["changed"] else " (unchanged)"
            text += " (SpringBoard restarted)" if "respring" in result else ""
        emit(args, result, text)
        return
    elif args.action == "reduce-motion":
        result = ({"reduce_motion": reduce_motion(t)} if args.state == "status"
                  else set_reduce_motion(t, args.state))
        text = f"Reduce Motion {result['reduce_motion']}"
        if result.get("changed") is False:
            text += " (unchanged)"
        emit(args, result, text)
        return
    else:
        result = press_button(t, args.name)
    emit(args, result, json.dumps(result, ensure_ascii=False))


def cmd_logs(args):
    t = resolve(args)
    process = args.process or (executable_of(t, args.bundle) if args.bundle else None)
    remaining = None if args.follow else args.seconds
    what = f"{process}'s log" if process else "the log"
    print(f"collecting {what} {'until interrupted' if args.follow else f'for {args.seconds:g} s'} ...", file=sys.stderr)
    # logs.syslog captures at most 60 s per call; --follow chains captures, with a short gap between them.
    while remaining is None or remaining > 0:
        window = min(60.0, args.seconds if remaining is None else remaining)
        result = logs_capture(t, window, process, None, args.subsystem, args.level, args.contains)
        for e in result.get("entries") or []:
            print(json.dumps(e) if args.json else log_line(e, not process))
        sys.stdout.flush()
        if result.get("truncated"):
            print("(truncated at 5000 lines: shorten --seconds or narrow the filters)", file=sys.stderr)
        if remaining is not None:
            remaining -= window


def cmd_crashes(args):
    t = resolve(args)
    if args.show:
        report = t.rpc("logs.crash", timeout=60, path=args.show)
        if args.out:
            Path(args.out).write_text(report.get("content") or "", encoding="utf-8")
        emit(args, report, crash_summary(report.get("content") or ""))
        return
    reports = crash_reports(t, args.bundle_id, args.limit)
    emit(args, reports, "\n".join(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r.get('mtime', 0)))} "
                                  f"{r.get('process', ''):24} {r['path']}" for r in reports) or "no crash reports")


def cmd_file(args):
    t = resolve(args)
    if args.action == "push":
        result = push_file(t, args.local, args.remote, args.app, args.mode)
        text = f"{args.local} -> {result['path']} ({result['bytes']} bytes)"
    elif args.action == "pull":
        result = pull_file(t, args.remote, args.local, args.app)
        text = f"{result['path']} -> {result['local']} ({result['bytes']} bytes)"
    elif args.action == "rm":
        path = guest_path(t, args.remote, args.app)
        result = t.rpc("files.remove", timeout=60, path=path, recursive=args.recursive)
        text = f"removed {path}"
    else:
        result = list_files(t, args.remote, args.app)
        text = "\n".join(f"{e.get('type', '?')[:1]} {e.get('size', ''):>10} {e.get('name', e)}"
                         for e in result["entries"]) or "(empty)"
    emit(args, result, text)


def cmd_push(args):
    sys.exit(f"push is not supported: vphoned has no APNs or remote-notification simulation, so {args.payload} "
             f"was not delivered to {args.bundle_id}. (notify.post sends a Darwin notification, which an app's "
             "push handlers do not receive.)")


def user_netdev(t, wanted):
    names = re.findall(r"([\w.-]+): index=\d+,type=user\b", t.hmp("info network"))
    if wanted:
        if wanted not in names:
            raise RuntimeError(f"no user-mode (slirp) netdev {wanted!r}; found {names or 'none'}")
        return wanted
    if not names:
        raise RuntimeError("this VM has no QEMU user-mode (slirp) netdev, so QEMU cannot forward host ports to it")
    if len(names) > 1:
        raise RuntimeError(f"several user-mode netdevs ({', '.join(names)}); pass --netdev")
    return names[0]


def forward_spec(value):
    match = re.fullmatch(r"(?:(tcp|udp):)?(\d+)(?::(\d+))?", value)
    if not match or not all(0 < int(p) < 65536 for p in match.groups()[1:] if p):
        raise argparse.ArgumentTypeError("expected [tcp:|udp:]HOSTPORT[:GUESTPORT]")
    proto, host, guest = match.groups()
    return proto or "tcp", int(host), int(guest or host)


def cmd_forward(args):
    t = resolve(args)
    netdev = user_netdev(t, args.netdev)
    if args.action == "list":
        table = t.hmp("info usernet")
        rules = [line.strip() for line in table.splitlines() if "HOST_FORWARD" in line]
        emit(args, {"netdev": netdev, "forwards": rules}, "\n".join(rules) or "no host forwards")
        return
    proto, host_port, guest_port = args.spec
    rule = f"{proto}:{args.host}:{host_port}"
    if args.action == "add":
        reply = t.hmp(f"hostfwd_add {netdev} {rule}-:{guest_port}").strip()
        if reply:
            raise RuntimeError(reply)
        text = f"forwarding {proto} {args.host}:{host_port} -> guest port {guest_port} ({netdev}, until the VM stops)"
    else:
        reply = t.hmp(f"hostfwd_remove {netdev} {rule}").strip()
        if "removed" not in reply:
            raise RuntimeError(reply or "QEMU did not confirm the removal")
        text = reply
    emit(args, {"netdev": netdev, "rule": rule, "guest_port": guest_port, "qemu": reply}, text)


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--vm", default=argparse.SUPPRESS, help="VM name in the library, bundle path or run directory")
    common.add_argument("--vsock", default=argparse.SUPPRESS, metavar="TARGET",
                        help="vphoned's vsock Unix socket (RUN/v.sock) or tcp:HOST:PORT")
    common.add_argument("--cid", type=int, default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print raw results as JSON")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     parents=[common])
    commands = parser.add_subparsers(dest="command", required=True)

    def command(group, name, handler, help):
        sub = group.add_parser(name, parents=[common], help=help)
        sub.set_defaults(handler=handler)
        return sub

    command(commands, "list", cmd_list, "VMs in the library and their state")
    command(commands, "status", cmd_status, "vphoned health, iOS version, lock state, screen and foreground app")
    command(commands, "app-store-status", cmd_app_store_status,
            "check Store service overrides and guest DNS/TCP reachability; no sign-in")
    search = command(commands, "app-store-search", cmd_app_store_search,
                     "search Apple's public iOS app catalog from the host; no VM or account needed")
    search.add_argument("term", help="app name or search text")
    search.add_argument("--country", default="us", type=str.lower, help="two-letter storefront code (default US)")
    search.add_argument("--limit", type=int, default=10, metavar="1-25", help="maximum results (default 10)")
    boot = command(commands, "boot", cmd_boot, "start the VM (setup/warwin.py) and unlock it")
    boot.add_argument("--no-unlock", action="store_true")
    boot.add_argument("--no-window", action="store_true", help="keep the GPU attached without a window")
    command(commands, "shutdown", cmd_shutdown, "shut the guest down (warwin.py --stop)").add_argument(
        "--dry-run", action="store_true", help="print what would run")
    command(commands, "unlock", cmd_unlock, "light the screen and dismiss the Lock Screen").add_argument(
        "--timeout", type=float, default=300)
    install_ = command(commands, "install", cmd_install, "install an .ipa (tools/install-ipa.py)")
    install_.add_argument("ipa", type=Path)
    install_.add_argument("--launch", action="store_true", help="open the app once it is installed")
    launch_ = command(commands, "launch", cmd_launch, "launch an app")
    launch_.add_argument("bundle_id")
    launch_.add_argument("--url", help="open this URL in the app instead of a plain launch")
    launch_.add_argument("--wait-for-foreground", action="store_true", help="wait until vphoned verifies it frontmost")
    launch_.add_argument("--timeout", type=float, default=45, help="seconds for --wait-for-foreground (default 45)")
    command(commands, "terminate", cmd_terminate, "stop an app's processes").add_argument("bundle_id")
    command(commands, "uninstall", cmd_uninstall, "uninstall an app and its data").add_argument("bundle_id")
    command(commands, "listapps", cmd_listapps, "list installed apps").add_argument(
        "--filter", choices=("all", "running", "user", "system"), default="all")
    get_container = command(commands, "get_app_container", cmd_container, "print an app's bundle or data container path")
    get_container.add_argument("bundle_id")
    get_container.add_argument("kind", nargs="?", choices=("app", "data"), default="data")

    io = command(commands, "io", None, "screen capture").add_subparsers(dest="action", required=True)
    shot = command(io, "screenshot", cmd_screenshot, "save the guest screen as PNG or JPEG (- for JPEG on stdout)")
    shot.add_argument("file")
    shot.add_argument("--type", choices=("png", "jpeg"), help="image type (default: from the file name, else png)")
    shot.add_argument("--max-dimension", type=int, help="scale down so the longer side is at most this many pixels")
    shot.add_argument("--quality", type=float, help="JPEG quality 0.1-1 (default 0.8)")
    shot.add_argument("--desktop", nargs="?", const=True, metavar="PNG",
                      help="also capture the whole Windows desktop (default FILE-desktop.png)")
    record = command(io, "recordVideo", cmd_record, "record the screen to an mp4 (ffmpeg) or a frame folder")
    record.add_argument("file", help="output .mp4; frames go to FILE-frames/ meanwhile, and stay without ffmpeg")
    record.add_argument("--fps", type=float, default=4, help="frames per second to aim for (default 4)")
    record.add_argument("--seconds", type=float, help="stop after this long (default: until Ctrl-C)")
    record.add_argument("--max-dimension", type=int, default=960, help="frame size (longer side, default 960)")

    command(commands, "openurl", cmd_openurl, "open a URL in the guest").add_argument("url")
    location = command(commands, "location", None, "simulate the device location").add_subparsers(
        dest="action", required=True)
    set_location = command(location, "set", cmd_location, "simulate a coordinate until cleared")
    set_location.add_argument("latitude", type=float)
    set_location.add_argument("longitude", type=float)
    command(location, "clear", cmd_location, "stop simulating the location")
    command(location, "get", cmd_location, "read the current fix, simulated or real")
    command(location, "services", cmd_location, "read, or turn on/off, the guest's Location Services").add_argument(
        "state", nargs="?", choices=("on", "off"))
    command(commands, "pbcopy", cmd_pbcopy, "set the guest clipboard (TEXT, else stdin)").add_argument("text", nargs="?")
    command(commands, "pbpaste", cmd_pbpaste, "print the guest clipboard text")

    ui = command(commands, "ui", None, "accessibility, touch, typing and hardware buttons").add_subparsers(
        dest="action", required=True)
    describe = command(ui, "describe", cmd_ui, "the frontmost app's visible elements with frames (points)")
    describe.add_argument("--clickable-only", action="store_true")
    describe.add_argument("--max-elements", type=int, default=500)
    for name, help in (("tap", "tap at screen points"), ("double-tap", "tap twice at screen points"),
                       ("element-at", "the accessibility element at screen points")):
        sub = command(ui, name, cmd_ui, help)
        sub.add_argument("x", type=float)
        sub.add_argument("y", type=float)
    long_press = command(ui, "long-press", cmd_ui, "press and hold at screen points")
    long_press.add_argument("x", type=float)
    long_press.add_argument("y", type=float)
    long_press.add_argument("--seconds", type=float, default=1)
    for name, help in (("tap-element", "tap the element whose label, identifier or value matches"),
                       ("wait", "wait for an element to appear (or, with --gone, to go)")):
        sub = command(ui, name, cmd_ui, help)
        sub.add_argument("text", nargs="?", help="text in the label, identifier or value")
        sub.add_argument("--id", dest="identifier", help="accessibility identifier (or label) instead of text")
        sub.add_argument("--role", help="control, element, or an exact role such as button")
        sub.add_argument("--match", choices=("contains", "exact"), default="contains")
        if name == "tap-element":
            sub.add_argument("--index", type=int, default=0, help="which match, from 0")
        else:
            sub.add_argument("--gone", action="store_true")
            sub.add_argument("--timeout", type=float, default=10)
    swipe_ = command(ui, "swipe", cmd_ui, "swipe between screen points")
    for name in ("x1", "y1", "x2", "y2"):
        swipe_.add_argument(name, type=float)
    swipe_.add_argument("--seconds", type=float, default=0.3)
    type_ = command(ui, "type", cmd_ui, "type text into the focused field")
    type_.add_argument("text")
    type_.add_argument("--delay-ms", type=int, default=30)
    type_.add_argument("--paste", action="store_true", help="send it as one input event instead of key by key")
    command(ui, "key", cmd_ui, "press a key: return, tab, escape, space, up, a-z, cmd+a ...").add_argument("name")
    command(ui, "button", cmd_ui, "press a hardware button, or the app switcher gesture").add_argument(
        "name", choices=(*BUTTONS, "app-switcher"))
    glass = command(ui, "liquid-glass", cmd_ui, "turn iOS 26's Liquid Glass on or off (off = Reduce Transparency), "
                    "or print its state; persists across reboots")
    glass.add_argument("state", choices=("on", "off", "toggle", "status"))
    glass.add_argument("--no-respring", action="store_true",
                       help="apply live only; Control Center may keep a half-restyled look until SpringBoard restarts")
    motion = command(ui, "reduce-motion", cmd_ui, "set or print iOS's Reduce Motion accessibility setting")
    motion.add_argument("state", choices=("on", "off", "status"))

    logs = command(commands, "logs", cmd_logs, "print the guest unified-log lines written from now on (logs.syslog)")
    logs.add_argument("process", nargs="?", help="executable name, e.g. VPhoneMarker; all processes when omitted")
    logs.add_argument("--bundle", help="an app's bundle id, for its executable's lines")
    logs.add_argument("--seconds", type=float, default=10,
                      help="how long to collect (default 10); with --follow, the length of each capture (max 60)")
    logs.add_argument("--follow", action="store_true", help="keep collecting until interrupted")
    logs.add_argument("--subsystem")
    logs.add_argument("--level", choices=("all", "debug", "info", "default", "notice", "error", "fault"))
    logs.add_argument("--contains", help="only messages containing this text")
    crashes = command(commands, "crashes", cmd_crashes, "list crash reports, or summarize one (--show PATH)")
    crashes.add_argument("bundle_id", nargs="?", help="only this app's (bundle id or executable name)")
    crashes.add_argument("--limit", type=int, default=20)
    crashes.add_argument("--show", metavar="PATH", help="summarize this report: termination, crashed thread")
    crashes.add_argument("--out", metavar="FILE", help="with --show, also save the whole .ips here")

    files = command(commands, "file", None, "guest files; --app BUNDLE makes paths relative to its data container"
                    ).add_subparsers(dest="action", required=True)
    for name, help in (("push", "copy a host file into the guest"), ("pull", "copy a guest file to the host"),
                       ("ls", "list a guest directory"), ("rm", "remove a guest file or directory")):
        sub = command(files, name, cmd_file, help)
        if name == "push":
            sub.add_argument("local", type=Path)
        sub.add_argument("remote", help="guest path; relative with --app")
        if name == "pull":
            sub.add_argument("local", type=Path)
        sub.add_argument("--app", metavar="BUNDLE_ID")
        if name == "push":
            sub.add_argument("--mode", default="644", help="octal file mode (default 644)")
        if name == "rm":
            sub.add_argument("--recursive", action="store_true")

    push = command(commands, "push", cmd_push, "unsupported: vphoned cannot simulate remote notifications")
    push.add_argument("bundle_id")
    push.add_argument("payload")

    forward = command(commands, "forward", None, "QEMU user-mode host port forwards (Windows run)").add_subparsers(
        dest="action", required=True)
    for action, help in (("add", "forward a host port to a guest port"), ("remove", "remove a host forward")):
        sub = command(forward, action, cmd_forward, help)
        sub.add_argument("spec", type=forward_spec, metavar="[tcp:|udp:]HOSTPORT[:GUESTPORT]")
        sub.add_argument("--host", default="127.0.0.1", help="host address to listen on (default 127.0.0.1)")
        sub.add_argument("--netdev", help="QEMU netdev id (default: the only user-mode netdev)")
    command(forward, "list", cmd_forward, "list host forwards").add_argument("--netdev")

    args = parser.parse_args()
    for key, value in (("vm", None), ("vsock", None), ("cid", None), ("json", False)):
        if not hasattr(args, key):
            setattr(args, key, value)
    if args.command == "app-store-search":
        if not args.term.strip():
            parser.error("app-store-search requires non-blank search text")
        if not re.fullmatch(r"[a-z]{2}", args.country) or not 1 <= args.limit <= 25:
            parser.error("app-store-search requires a two-letter --country and --limit from 1 to 25")
    if args.command == "logs" and (args.seconds <= 0 or (args.follow and args.seconds > 60)):
        parser.error("--seconds must be above 0, and at most 60 with --follow")
    if args.command == "ui" and args.action in ("tap-element", "wait") and not (args.text or args.identifier):
        parser.error("pass TEXT or --id")
    try:
        return args.handler(args) or 0
    except FAILURES as exc:
        parser.exit(1, f"error: {exc}\n")
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
