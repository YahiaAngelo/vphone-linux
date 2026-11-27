#!/usr/bin/env python3
"""warwin-bench.py [--vm NAME] [--out FILE]: measure a running Windows VM's UI smoothness, hands off.

    python -B tools/warwin-bench.py [--vm final-1] [--input auto|swipe|touch|qmp] [--scrolls 4] [--pages 3]

Drives the guest only through vphoned RPCs or QMP (never the host mouse or keyboard): wakes and
unlocks it when it can, measures an idle window on the Home Screen, brings Settings to the front and
scrolls it down and up, then pages the Home Screen right and back. For each window it reads the
reims-vgpu stats lines (REIMS_VGPU_STATS=1) the run's qemu.log gained meanwhile, each stamped with
the time it appeared, and keeps the lines that appeared after the window's first second and by
its end (each line covers the second before it): guest frames/s (mean, median), the per-second
max frame gap (p95, max), window frames/s and window GPU ms. It also reports QEMU's CPU use
(GetProcessTimes, and GetThreadTimes per thread) and the HMP 'info jit' counters' change (TB
flushes). The TCG vCPU threads are those named 'CPU n/TCG' when QEMU names threads, else the
cpuCount + 1 threads (the APs and the SEP core: -smp N,maxcpus=N+1) with the most CPU time since
QEMU started. Writes a JSON file (default: the run directory's warwin-bench-<time>.json) and
prints a table; minutes since boot are QEMU's process age.

Input: --input auto tries vphoned's input.swipe (screen points), then input.touch_sequence with
normalized 0..1 coordinates, then QMP input-send-event abs/btn events on the usb-touchscreen
(0..0x7fff each axis). input.swipe (and tap, device.screen) refuse with 'Active point geometry is
unavailable' when display.layout's fresh FrontBoard layout monitor sees no initial layout within
its 1.2 s limit (observation.state initial_layout_deadline), which a slow TCG guest hits; normalized
touches are not bound to that geometry. The JSON names the backend used and why others failed.
"""
import argparse
import base64
import ctypes
import importlib
import json
import os
from pathlib import Path
import plistlib
import re
import socket
import statistics
import sys
import threading
import time

sys.dont_write_bytecode = True
TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))  # the embedded Python leaves the script directory off sys.path

SETTINGS = "com.apple.Preferences"
STATS = re.compile(rb"reims-vgpu stats: port (\d+): guest ([\d.]+)/s, max gap (?:-|([\d.]+) ms); "
                   rb"window ([\d.]+)/s, max gap (?:-|([\d.]+) ms); "
                   rb"window GPU (?:-|([\d.]+) ms avg, ([\d.]+) ms max)")

# ---------------------------------------------------------------- Windows process and thread times

if sys.platform == "win32":
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_QUERY_LIMITED_INFORMATION, THREAD_QUERY_LIMITED_INFORMATION = 0x1000, 0x0800
    TH32CS_SNAPTHREAD = 0x4

    class THREADENTRY32(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
                    ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG), ("dwFlags", wintypes.DWORD)]

    for name, restype, argtypes in (
            ("OpenProcess", wintypes.HANDLE, (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)),
            ("OpenThread", wintypes.HANDLE, (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)),
            ("CloseHandle", wintypes.BOOL, (wintypes.HANDLE,)),
            ("GetProcessTimes", wintypes.BOOL, (wintypes.HANDLE,) + (ctypes.POINTER(ctypes.c_uint64),) * 4),
            ("GetThreadTimes", wintypes.BOOL, (wintypes.HANDLE,) + (ctypes.POINTER(ctypes.c_uint64),) * 4),
            ("CreateToolhelp32Snapshot", wintypes.HANDLE, (wintypes.DWORD, wintypes.DWORD)),
            ("Thread32First", wintypes.BOOL, (wintypes.HANDLE, ctypes.POINTER(THREADENTRY32))),
            ("Thread32Next", wintypes.BOOL, (wintypes.HANDLE, ctypes.POINTER(THREADENTRY32))),
            ("GetThreadDescription", ctypes.HRESULT, (wintypes.HANDLE, ctypes.POINTER(wintypes.LPWSTR))),
            ("LocalFree", wintypes.HLOCAL, (wintypes.HLOCAL,)),
            ("GetSystemTimes", wintypes.BOOL, (ctypes.POINTER(ctypes.c_uint64),) * 3)):
        getattr(k32, name).restype, getattr(k32, name).argtypes = restype, argtypes


def _times(getter, handle):
    """(creation in Unix seconds, CPU seconds) of a process or thread handle."""
    t = [ctypes.c_uint64() for _ in range(4)]
    if not getter(handle, *map(ctypes.byref, t)):
        raise ctypes.WinError(ctypes.get_last_error())
    return t[0].value / 1e7 - 11644473600, (t[2].value + t[3].value) / 1e7


def process_times(pid):
    """(start time in Unix seconds, CPU seconds) of a process."""
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return _times(k32.GetProcessTimes, h)
    finally:
        k32.CloseHandle(h)


def minutes_since_start(pid):
    """Minutes since the process (QEMU: the VM's boot) started."""
    return (time.time() - process_times(pid)[0]) / 60


def host_busy_seconds():
    """CPU seconds the whole host has been busy (all cores; kernel time includes idle)."""
    idle, kernel, user = (ctypes.c_uint64() for _ in range(3))
    if not k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise ctypes.WinError(ctypes.get_last_error())
    return (kernel.value + user.value - idle.value) / 1e7


def thread_times(pid):
    """{tid: (name, CPU seconds)} for every thread of a process."""
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if snap == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    out = {}
    try:
        e = THREADENTRY32(dwSize=ctypes.sizeof(THREADENTRY32))
        ok = k32.Thread32First(snap, ctypes.byref(e))
        while ok:
            if e.th32OwnerProcessID == pid:
                h = k32.OpenThread(THREAD_QUERY_LIMITED_INFORMATION, False, e.th32ThreadID)
                if h:
                    try:
                        name = wintypes.LPWSTR()
                        label = ""
                        if k32.GetThreadDescription(h, ctypes.byref(name)) >= 0 and name.value is not None:
                            label = name.value
                            k32.LocalFree(ctypes.cast(name, wintypes.HLOCAL))
                        out[e.th32ThreadID] = (label, _times(k32.GetThreadTimes, h)[1])
                    except OSError:
                        pass
                    finally:
                        k32.CloseHandle(h)
            ok = k32.Thread32Next(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return out


# ---------------------------------------------------------------- QMP

class QMP:
    """One QMP connection kept open for the whole benchmark (touch events, 'info jit')."""

    def __init__(self, port, name):
        self.sock = socket.create_connection(("127.0.0.1", port), 10)
        self.stream = self.sock.makefile("rb")
        if "QMP" not in json.loads(self.stream.readline() or b"{}"):
            raise ConnectionError("no QMP greeting")
        self.n = 0
        self.call("qmp_capabilities")
        if self.call("query-name").get("name") != name:
            raise RuntimeError("the QMP listener is not this VM's")

    def call(self, command, **arguments):
        self.n += 1
        self.sock.sendall(json.dumps({"execute": command, "arguments": arguments, "id": self.n}).encode() + b"\n")
        while line := self.stream.readline():
            message = json.loads(line)
            if message.get("id") == self.n:
                if "return" not in message:
                    raise RuntimeError(f"QMP {command}: {message.get('error', message)}")
                return message["return"]
        raise ConnectionError("QMP closed the connection")

    def jit(self):
        """'info jit' counters as {name: int}."""
        text = self.call("human-monitor-command", **{"command-line": "info jit"})
        return {m.group(1).strip(): int(m.group(2))
                for m in re.finditer(r"^\s*([A-Za-z][A-Za-z ]*?)\s+(\d+)\b", text, re.M)}

    def close(self):
        self.stream.close()
        self.sock.close()


# ---------------------------------------------------------------- input

class Input:
    """Swipes in normalized 0..1 screen coordinates through the first backend that works."""

    ORDER = ("swipe", "touch", "qmp")

    def __init__(self, t, qmp, mode):
        self.t, self.qmp = t, qmp
        self.order = list(self.ORDER) if mode == "auto" else [mode]
        self.used, self.refused = None, {}
        self.points = None

    def _size(self):
        if not self.points:
            s = self.t.rpc("device.screen", timeout=30)
            w = s.get("width") or s.get("point_width")
            h = s.get("height") or s.get("point_height")
            if not (w and h):
                raise RuntimeError(f"device.screen has no point size: {s}")
            self.points = (float(w), float(h))
        return self.points

    def prepare(self):
        """Drop input.swipe up front, outside any measured window, when device.screen (which
        needs the same point geometry) refuses."""
        if "swipe" in self.order and len(self.order) > 1:
            try:
                self._size()
            except (OSError, ValueError, RuntimeError) as exc:
                self.refused["swipe"] = str(exc)
                self.order.remove("swipe")

    def _swipe(self, how, x1, y1, x2, y2, seconds, steps):
        if how == "swipe":
            w, h = self._size()
            self.t.rpc("input.swipe", timeout=seconds + 30, seconds=seconds, steps=steps,
                       **{"from": [x1 * w, y1 * h], "to": [x2 * w, y2 * h]})
        elif how == "touch":
            dt = round(seconds * 1000 / steps)
            events = [{"phase": "down", "x": x1, "y": y1, "delay_ms": 0}]
            events += [{"phase": "move", "x": x1 + (x2 - x1) * i / steps, "y": y1 + (y2 - y1) * i / steps,
                        "delay_ms": dt} for i in range(1, steps + 1)]
            events.append({"phase": "up", "x": x2, "y": y2, "delay_ms": 0})
            self.t.rpc("input.touch_sequence", timeout=seconds + 30, events=events, normalized=True)
        else:
            def at(x, y):
                return [{"type": "abs", "data": {"axis": "x", "value": round(x * 0x7fff)}},
                        {"type": "abs", "data": {"axis": "y", "value": round(y * 0x7fff)}}]
            self.qmp.call("input-send-event", events=at(x1, y1) + [
                {"type": "btn", "data": {"down": True, "button": "left"}}])
            t0 = time.monotonic()
            for i in range(1, steps + 1):
                time.sleep(max(0.0, t0 + seconds * i / steps - time.monotonic()))
                self.qmp.call("input-send-event",
                              events=at(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps))
            self.qmp.call("input-send-event", events=[{"type": "btn", "data": {"down": False, "button": "left"}}])

    def swipe(self, x1, y1, x2, y2, seconds=0.3, steps=20):
        for how in ([self.used] if self.used else self.order):
            try:
                self._swipe(how, x1, y1, x2, y2, seconds, steps)
                self.used = how
                return
            except (OSError, ValueError, RuntimeError) as exc:
                self.refused[how] = str(exc)
        raise RuntimeError(f"no input backend worked: {self.refused}")


# ---------------------------------------------------------------- qemu.log stats

class LogWatch:
    """Samples qemu.log's size every 50 ms, so each stats line gets the time it appeared."""

    def __init__(self, path):
        self.path, self.samples, self.stop = path, [], threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop.is_set():
            self.samples.append((time.monotonic(), os.path.getsize(self.path)))
            self.stop.wait(0.05)

    def size(self):
        return os.path.getsize(self.path)

    def lines(self, start, end, port):
        """Stats lines of `port` that appeared in (start + 1 s - 50 ms, end + 50 ms]: the ones
        covering only seconds inside the window (start, end), timestamps monotonic."""
        first = next((s for t, s in self.samples if t >= start), self.size())
        with open(self.path, "rb") as f:
            f.seek(max(0, first - 4096))   # a line may have been mid-write at the window's start
            data = f.read()
        base = max(0, first - 4096)
        out = []
        for m in STATS.finditer(data):
            pos = base + m.end()
            seen = next((t for t, s in self.samples if s >= pos), None)
            if seen is None or int(m.group(1)) != port or not (start + 0.95 < seen <= end + 0.05):
                continue
            num = lambda g: float(m.group(g)) if m.group(g) else None
            out.append({"t": round(seen - start, 2), "guest_fps": num(2), "guest_max_gap_ms": num(3),
                        "window_fps": num(4), "window_max_gap_ms": num(5),
                        "gpu_avg_ms": num(6), "gpu_max_ms": num(7)})
        return out

    def close(self):
        self.stop.set()
        self.thread.join()


def p95(values):
    v = sorted(values)
    return v[max(0, -(-95 * len(v) // 100) - 1)] if v else None


def summarize(lines):
    fps = [l["guest_fps"] for l in lines]
    gaps = [l["guest_max_gap_ms"] for l in lines if l["guest_max_gap_ms"] is not None]
    gpu = [l for l in lines if l["gpu_avg_ms"] is not None]
    r = lambda x, n=1: None if x is None else round(x, n)
    return {"seconds": len(lines), "guest_frames": r(sum(fps), 0),
            "guest_fps_mean": r(statistics.fmean(fps)) if fps else None,
            "guest_fps_median": r(statistics.median(fps)) if fps else None,
            "guest_gap_p95_ms": r(p95(gaps)), "guest_gap_max_ms": r(max(gaps) if gaps else None),
            "window_fps_mean": r(statistics.fmean(l["window_fps"] for l in lines)) if lines else None,
            "gpu_ms_mean": r(statistics.fmean(l["gpu_avg_ms"] for l in gpu), 2) if gpu else None,
            "gpu_ms_max": r(max(l["gpu_max_ms"] for l in gpu), 2) if gpu else None}


# ---------------------------------------------------------------- benchmark

class Bench:
    def __init__(self, a, t):
        self.a, self.t = a, t
        self.pid = t.state["pids"]["qemu"]
        self.qmp = QMP(t.state["ports"]["qmp"], t.launch["name"])
        self.log = LogWatch(t.run / "qemu.log")
        self.input = Input(t, self.qmp, a.input)
        config = plistlib.loads((t.vm / "config.plist").read_bytes())
        self.cpus = int(config.get("cpuCount", 0)) or None
        self.vcpus = None
        self.windows, self.notes = {}, []

    def rpc(self, method, timeout=30, **params):
        return self.t.rpc(method, timeout=timeout, **params)

    def pick_vcpus(self, threads):
        named = [tid for tid, (name, _) in threads.items() if re.search(r"CPU \d+/TCG", name)]
        if named:
            return named, "named 'CPU n/TCG'"
        # cpuCount application cores plus the SEP core (the launcher's maxcpus=cpuCount+1)
        busiest = sorted(threads, key=lambda tid: threads[tid][1], reverse=True)[:(self.cpus or 0) + 1]
        return busiest, (f"the {len(busiest)} threads (cpuCount + SEP) with the most CPU time "
                         "since QEMU started")

    def window(self, name, action, tail):
        """Run action(), then wait `tail` s for its frames to land, measuring that whole window."""
        g0 = self.guest_cpu()
        jit0 = self.qmp.jit()
        th0, cpu0, host0 = thread_times(self.pid), process_times(self.pid)[1], host_busy_seconds()
        if self.vcpus is None:
            self.vcpus, self.vcpu_rule = self.pick_vcpus(th0)
        start, start_unix = time.monotonic(), time.time()
        detail = action() or {}
        time.sleep(tail)
        end = time.monotonic()
        th1, cpu1, host1 = thread_times(self.pid), process_times(self.pid)[1], host_busy_seconds()
        jit1 = self.qmp.jit()
        g1 = self.guest_cpu()
        wall = end - start
        guest = None
        if g0 and g1:
            # guest processes' CPU between the two processes.list calls (they bracket the window;
            # a process that started meanwhile counts from zero, one that ended is not seen)
            used = {pid: (name, cpu - g0[1].get(pid, ("", 0.0))[1]) for pid, (name, cpu) in g1[1].items()}
            span = g1[0] - g0[0]
            guest = {"guest_busy_cores": round(sum(c for _, c in used.values()) / span, 2),
                     "guest_top": {f"{name}[{pid}]": round(c / span, 2) for pid, (name, c) in
                                   sorted(used.items(), key=lambda kv: -kv[1][1])[:6] if c > 0}}
        per = {tid: (th1[tid][1] - th0.get(tid, ("", th1[tid][1]))[1]) / wall for tid in th1}
        vcpu = [round(per.get(tid, 0) * 100, 1) for tid in self.vcpus]
        lines = self.log.lines(start, end, self.a.port)
        # start_unix/end_unix: wall-clock bounds, for lining the window up with a REIMS_VGPU_TRACE
        # timeline (tools/vgpu-trace-analyze.py --bench)
        result = {"wall_s": round(wall, 2), "start_unix": round(start_unix, 3),
                  "end_unix": round(start_unix + wall, 3), **summarize(lines),
                  "qemu_cores": round((cpu1 - cpu0) / wall, 2),
                  # every other host process together: builds beside the VM contaminate a run
                  "host_other_cores": round((host1 - host0 - (cpu1 - cpu0)) / wall, 2),
                  "vcpu_cores": round(sum(vcpu) / 100, 2), "vcpu_percent": vcpu,
                  "other_threads_percent": {str(tid): round(p * 100, 1) for tid, p in
                                            sorted(per.items(), key=lambda kv: -kv[1])
                                            if tid not in self.vcpus and p >= 0.05},
                  "jit_delta": {k: jit1[k] - jit0[k] for k in jit1 if k in jit0 and jit1[k] != jit0[k]},
                  "tb_flushes": jit1.get("TB flush count", 0) - jit0.get("TB flush count", 0),
                  "stats_lines": lines, **(guest or {}), **detail}
        self.windows[name] = result
        print(f"  {name}: {result['guest_fps_mean']} frames/s over {len(lines)} s", flush=True)
        return result

    def guest_cpu(self):
        """(host monotonic time, {pid: (name, CPU seconds)}) of the guest's processes, or None."""
        try:
            procs = self.rpc("processes.list", timeout=60)["processes"]
            return time.monotonic(), {p["pid"]: (p.get("name", ""), p.get("cpu_seconds", 0.0)) for p in procs}
        except (OSError, ValueError, KeyError) as exc:
            self.notes.append(f"processes.list: {exc}")
            return None

    def screen(self):
        """Lock state from device.info's lock (device.screen refuses while the point geometry
        is unavailable; the lock metadata does not depend on it), with the guest's uptime."""
        try:
            info = self.rpc("device.info", timeout=45)
            return {**info.get("lock", {}), "guest_uptime_s": info.get("uptime_seconds")}
        except (OSError, ValueError) as exc:
            return {"error": str(exc)}

    def unlock(self):
        before = self.screen()
        log = {"before": before}
        if before.get("locked") is False and before.get("screen_off") is False:
            return log
        try:
            log["screen.unlock"] = self.rpc("screen.unlock", timeout=25, timeout_ms=15000)
        except (OSError, ValueError) as exc:
            log["screen.unlock"] = {"error": str(exc)}
        s = self.screen()
        if s.get("locked") or s.get("screen_off"):
            # The Windows fallback: wake, then swipe up from near the bottom (not the bottom 1%,
            # which usb-touchscreen turns into Cmd+H) to well above the middle, twice.
            try:
                self.rpc("input.button", name="wake")
            except (OSError, ValueError) as exc:
                log["wake"] = {"error": str(exc)}
            time.sleep(1)
            for _ in range(2):
                self.input.swipe(0.5, 0.97, 0.5, 0.38, seconds=0.35)
                time.sleep(1.5)
            s = self.screen()
        log["after"] = s
        return log

    def crashes(self):
        """Names of the guest's newest crash reports, or None."""
        try:
            return [c["name"] for c in self.rpc("logs.crashes", timeout=60, limit=50).get("crashes", [])]
        except (OSError, ValueError, KeyError) as exc:
            self.notes.append(f"logs.crashes: {exc}")
            return None

    def run(self):
        a = self.a
        self.windows, self.notes = {}, []
        out = {"tool": "warwin-bench", "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "vm": str(self.t.vm), "run": self.t.run.name, "qemu_pid": self.pid,
               "minutes_since_boot": round(minutes_since_start(self.pid), 1),
               "vphoned_up_s": round(vphoned_uptime(self.t))}
        print(f"{out['run']} qemu pid {self.pid}, {out['minutes_since_boot']} min since boot", flush=True)
        crashes0 = self.crashes()
        self.input.prepare()
        out["unlock"] = self.unlock()
        try:
            self.rpc("input.button", name="home")
        except (OSError, ValueError) as exc:
            self.notes.append(f"home: {exc}")
        time.sleep(2)
        self.window("idle", lambda: None, a.idle)

        # Settings: brought to the front as it is (each run's scroll ends where it started); --cold
        # relaunches it, which on a busy TCG guest can exceed FrontBoard's ~16 s scene-create
        # watchdog (0x8BADF00D) and get it killed.
        if a.cold:
            try:
                self.rpc("apps.terminate", bundle_id=SETTINGS)
            except (OSError, ValueError) as exc:
                self.notes.append(f"terminate Settings: {exc}")
        t0 = time.monotonic()
        launch = self.rpc("apps.launch", timeout=120, bundle_id=SETTINGS)
        fg = None
        if not launch.get("frontmost_verified"):
            while time.monotonic() - t0 < 120:
                try:
                    fg = self.rpc("apps.foreground", timeout=45)
                except (OSError, ValueError) as exc:
                    fg = {"error": str(exc)}
                if fg.get("bundle_id") == SETTINGS:
                    break
                time.sleep(0.5)
        out["settings_launch_s"] = round(time.monotonic() - t0, 2)
        out["settings_launch"] = launch
        out["settings_foreground"] = fg
        time.sleep(a.settle)

        def scroll():
            for i in range(2 * a.scrolls):
                down = i < a.scrolls
                self.input.swipe(0.5, 0.78 if down else 0.28, 0.5, 0.28 if down else 0.78, seconds=a.swipe_s)
                time.sleep(a.gap)
        self.window("settings_scroll", scroll, a.tail)
        w = self.windows["settings_scroll"]
        # Settings in front (apps.launch verified it, or apps.foreground named it), and the guest
        # drew: a window without a frame did not scroll anything
        w["settings_frontmost"] = bool(launch.get("frontmost_verified")) or (fg or {}).get("bundle_id") == SETTINGS
        w["valid"] = w["settings_frontmost"] and bool(w["guest_frames"])

        self.rpc("input.button", name="home")
        time.sleep(a.settle)

        def pages():
            for i in range(2 * a.pages):
                right = i % 2 == 0
                self.input.swipe(0.85 if right else 0.15, 0.45, 0.15 if right else 0.85, 0.45, seconds=a.swipe_s)
                time.sleep(a.gap)
        self.window("home_pages", pages, a.tail)
        w = self.windows["home_pages"]
        w["valid"] = bool(w["guest_frames"])
        # crash reports written during this run: a Settings killed by FrontBoard's scene-create
        # watchdog (0x8BADF00D) leaves Preferences-*.ips and invalidates the scroll samples
        new = sorted(set(self.crashes() or ()) - set(crashes0 or ()))
        out["crashes"] = new if crashes0 is not None else None
        if any(n.startswith("Preferences") for n in new):
            self.windows["settings_scroll"]["valid"] = False
        out.update(input=self.input.used, input_refused=self.input.refused, vcpu_threads=self.vcpus,
                   vcpu_rule=self.vcpu_rule, windows=self.windows, notes=self.notes)
        return out

    def close(self):
        self.log.close()
        self.qmp.close()


def table(runs, summary):
    cols = ("guest_fps_mean", "guest_fps_median", "guest_gap_p95_ms", "guest_gap_max_ms",
            "gpu_ms_mean", "vcpu_cores", "qemu_cores", "host_other_cores", "guest_busy_cores",
            "tb_flushes", "seconds", "valid")
    heads = ("fps", "med", "gap95", "gapmax", "gpu_ms", "vcpu", "qemu", "hostoth", "gbusy", "flush", "s", "ok")
    rows = [("run", "window") + heads]
    for label, windows in [(str(i + 1), r["windows"]) for i, r in enumerate(runs)] + [("median", summary)]:
        rows += [(label, name) + tuple("-" if w.get(c) is None else str(w[c]) for c in cols)
                 for name, w in windows.items()]
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.rjust(widths[i]) if i > 1 else c.ljust(widths[i]) for i, c in enumerate(r))
                     for r in rows)


def median_windows(runs):
    """Each window's median of each numeric metric over the runs."""
    out = {}
    for name in runs[0]["windows"]:
        # a window that did not do its work (Settings not in front, a screen that never moved)
        # stays in its run but not in the medians
        ws = [r["windows"][name] for r in runs
              if name in r["windows"] and r["windows"][name].get("valid", True)] or [{}]
        out[name] = {k: round(statistics.median(vals), 2) for k in ws[0] if not k.endswith("_unix")
                     if (vals := [w[k] for w in ws if isinstance(w.get(k), (int, float))
                                  and not isinstance(w.get(k), bool)])}
        out[name]["runs_used"] = len([w for w in ws if w])
    return out


def vphoned_uptime(t):
    """Seconds since the guest's vphoned started, on the guest's clock (device.info's boot_time
    and uptime_seconds, processes.list's start_time of device.info's agent pid)."""
    info = t.rpc("device.info", timeout=45)
    procs = t.rpc("processes.list", timeout=60)["processes"]
    start = next(p["start_time"] for p in procs if p["pid"] == info["agent"]["pid"])
    return info["boot_time"] + info["uptime_seconds"] - start


def guestbench(t, runs):
    """tools/guestbench/run.py's per-run lines and medians (build it with build.py first)."""
    import subprocess
    r = subprocess.run([sys.executable, "-B", str(TOOLS / "guestbench" / "run.py"), "--vm", str(t.run),
                        "--runs", str(runs)], capture_output=True, text=True)
    lines = r.stdout.splitlines()
    parse = lambda line: {k: float(v) for k, _, v in (kv.partition("=") for kv in line.split()[1:])}
    return {"exit": r.returncode, "stderr": r.stderr[-2000:], "lines": lines,
            "median": next((parse(l) for l in lines if l.startswith("median ")), None)}


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--vm", help="VM name, bundle or run directory (default: the running one)")
    ap.add_argument("--out", type=Path, help="JSON file (default: <run>/warwin-bench-<time>.json)")
    ap.add_argument("--runs", type=int, default=3, help="benchmark runs, one after another")
    ap.add_argument("--ready-after", type=float, default=720, metavar="T",
                    help="start once the guest's vphoned has been up T seconds (default 720: the first "
                         "boot after a service-profile change is busy for ~10 min)")
    ap.add_argument("--guestbench", type=int, default=0, metavar="N",
                    help="then also run tools/guestbench/run.py N times")
    ap.add_argument("--input", choices=("auto",) + Input.ORDER, default="auto")
    ap.add_argument("--scrolls", type=int, default=4, help="Settings swipes down, then as many up")
    ap.add_argument("--pages", type=int, default=3, help="Home Screen page-right/page-left pairs")
    ap.add_argument("--swipe-s", type=float, default=0.3, help="seconds per swipe")
    ap.add_argument("--gap", type=float, default=0.8, help="seconds after each swipe")
    ap.add_argument("--tail", type=float, default=1.5, help="seconds measured after the last swipe")
    ap.add_argument("--idle", type=float, default=5, help="idle window on the Home Screen, seconds")
    ap.add_argument("--cold", action="store_true", help="terminate Settings first (a cold launch each run)")
    ap.add_argument("--settle", type=float, default=3, help="seconds after a launch or Home before measuring")
    ap.add_argument("--port", type=int, default=0, help="reims-vgpu display port to read")
    ap.add_argument("--wait", type=float, default=600, help="seconds to wait for vphoned to answer")
    a = ap.parse_args()
    if sys.platform != "win32":
        sys.exit("warwin-bench.py measures a Windows supervisor run (qemu.log, QMP, Win32 thread times)")
    sim = importlib.import_module("warwin-sim")
    t = sim.resolve(argparse.Namespace(vm=a.vm, vsock=None, cid=None))
    deadline = time.monotonic() + a.wait
    while True:
        try:
            t.health(10)
            up = vphoned_uptime(t)
            break
        except (OSError, ValueError, KeyError, StopIteration) as exc:
            if time.monotonic() > deadline:
                sys.exit(f"vphoned did not answer in {a.wait:g} s: {exc}")
            time.sleep(5)
    if up < a.ready_after:
        print(f"vphoned up {up:.0f} s; waiting {a.ready_after - up:.0f} s more (--ready-after)", flush=True)
        time.sleep(a.ready_after - up)
        up = vphoned_uptime(t)
    path = a.out or t.run / f"warwin-bench-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out = {"tool": "warwin-bench", "args": {k: str(v) for k, v in vars(a).items()},
           "vphoned_up_s_at_start": round(up), "runs": []}
    bench = Bench(a, t)
    try:
        for i in range(a.runs):
            print(f"run {i + 1}/{a.runs}", flush=True)
            out["runs"].append(bench.run())
            out["summary"] = median_windows(out["runs"])
            path.write_text(json.dumps(out, indent=1), encoding="utf-8")
    finally:
        bench.close()
    if a.guestbench:
        print(f"guestbench x{a.guestbench}", flush=True)
        out["guestbench"] = guestbench(t, a.guestbench)
        path.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(table(out["runs"], out["summary"]))
    last = out["runs"][-1]
    print(f"input {last['input']}; vCPUs: {last['vcpu_rule']}")
    if a.guestbench:
        print("\n".join(out["guestbench"]["lines"]) or out["guestbench"]["stderr"])
    print(path)


if __name__ == "__main__":
    main()
