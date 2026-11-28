#!/usr/bin/env python3
"""Measure posted Windows input to the first changed desktop presentation in the phone's image.

Boot with VPHONE_INPUT_TRACE=<absolute path> and REIMS_VGPU_SIM_TEST_FOCUS=1. Keep the
phone window restored, unobscured, and on a single non-rotated monitor. Build the native
DXGI helper (see window-present-capture.c) and pass its path with --capture. This uses
PostMessage only. The display timestamp is DXGI's QPC LastPresentTime, not an optical
scan-out measurement. Raw desktop hashes contain no pixel data and the ROI is configurable.
"""
import argparse
from collections import deque
import ctypes
import importlib
import json
import math
from pathlib import Path
import queue
import statistics
import subprocess
import sys
import threading
import time
from ctypes import wintypes

sys.path.insert(0, str(Path(__file__).resolve().parent))
il = importlib.import_module("input-latency")
bench = importlib.import_module("warwin-bench")
QUIET_NS = 250_000_000


def distribution(ns):
    if not ns:
        return None
    values = sorted(ns)
    return {"n": len(values), "median": il.ms(statistics.median(values)),
            "p95": il.ms(values[math.ceil(len(values) * .95) - 1]), "max": il.ms(values[-1])}


def bounds(window, roi):
    u32 = il.u32
    u32.WindowFromPoint.argtypes = [wintypes.POINT]
    u32.WindowFromPoint.restype = wintypes.HWND
    u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    u32.GetAncestor.restype = wintypes.HWND
    left, top, right, bottom = roi
    a = wintypes.POINT(*window.at(left, top))
    b = wintypes.POINT(*window.at(right, bottom))
    if not all(u32.ClientToScreen(window.h, ctypes.byref(p)) for p in (a, b)):
        raise RuntimeError("cannot map the phone window to desktop pixels")
    # Catch hidden, minimized and covered windows without moving or focusing them.
    for x in (a.x, (a.x + b.x) // 2, b.x - 1):
        for y in (a.y, (a.y + b.y) // 2, b.y - 1):
            hit = u32.WindowFromPoint(wintypes.POINT(x, y))
            if hit != window.h and u32.GetAncestor(hit, 2) != window.h:
                raise RuntimeError("keep the phone's capture region unobscured")
    return (a.x, a.y, b.x, b.y)


class DesktopCapture:
    def __init__(self, proc):
        self.proc = proc
        self.lines = queue.SimpleQueue()
        self.frequency = None
        self.frames = []
        self.latest_change = None
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def _parse(self, line):
        if line is None:
            raise RuntimeError("DXGI desktop capture ended; see its stderr")
        first, *fields = line.split()
        if first == "ready":
            self.frequency = int(fields[0])
        else:
            stamp = int(first) * 1_000_000_000 // self.frequency
            frames = self.frames
            if not frames or frames[-1][2] != fields[1]:
                self.latest_change = stamp
            frames.append((stamp, int(fields[0]), fields[1]))

    def wait_baseline(self):
        while not self.frames:
            try:
                self._parse(self.lines.get(timeout=8))
            except queue.Empty:
                raise RuntimeError("DXGI gave no baseline desktop image") from None

    def collect(self):
        while True:
            try:
                self._parse(self.lines.get_nowait())
            except queue.Empty:
                return

    def wait_quiet(self, timeout=4.0):
        """Wait for inertia or animation from the preceding gesture, without posting inputs."""
        deadline = il.now_ns() + int(timeout * 1e9)
        quiet_ns = QUIET_NS + 50_000_000
        while True:
            self.collect()
            now = il.now_ns()
            if now >= deadline or now - self.latest_change >= quiet_ns:
                return
            time.sleep(.05)


def trace_window(stream, start, end):
    events = []
    while True:
        offset = stream.tell()
        line = stream.readline()
        if not line.endswith("\n"):
            stream.seek(offset)
            break
        stamp, name, *args = line.split()
        t = int(stamp)
        if start <= t <= end:
            events.append((t, name, args))
    # Different QEMU threads stamp before taking the trace file's write lock.
    return sorted(events, key=lambda e: e[0])


def input_stages(trace, workload, down, trigger, guest_mode):
    if workload == "keys":
        # The workload types lowercase 'x' once: USB HID usage 0x1b.
        for t, k, args in trace:
            if t >= trigger and k == "key-cb" and args == ["1b", "1"]:
                rep = next((r for r, name, a in trace if r >= t and name == "kbd-rep"
                            and "1b" in a[1:3]), None)
                return t, t, None, rep
        return None, None, None, None
    callbacks = [(t, il.window_fingers(a, guest_mode)) for t, k, a in trace if k == "touch-cb" and t >= down]
    initial = next((state for _, state in callbacks if state[0] & 1), None)
    motions = [(t, f) for t, f in callbacks if f[0] & 1 and t >= trigger and
               (workload in ("wheel", "touchpad") or f != initial)]
    if not motions:
        return None, None, None, None
    callback = motions[0][0]
    syncs = {}
    for t, k, a in trace:
        if t < callback:
            continue
        if k == "touch-sync":
            syncs[il.fingers(a)] = t
            continue
        if k != "touch-rep":
            continue
        state = il.fingers(a)
        matching = next((c for c, f in motions if c <= t and f == state), None)
        if matching is not None:
            sync = syncs.get(state)
            return callback, matching, sync if sync is not None and matching <= sync <= t else None, t
    return callback, None, None, None


def trial_result(trace, frames, workload, down, trigger, end, guest_mode, last_post=None):
    first_cb, cb, sync, report = input_stages(trace, workload, down, trigger, guest_mode)
    release = None
    if workload == "keys" and report is not None:
        release = next((t for t, k, a in trace if t > report and k == "kbd-rep"
                        and "1b" not in a[1:3]), None)
    touch_reports = [(t, int(a[0], 16)) for t, k, a in trace if k == "touch-rep"]
    touch_down = next((t for t, mask in touch_reports if mask), None)
    touch_lift = None
    if touch_down is not None and not touch_reports[-1][1]:
        touch_lift = touch_reports[-1][0]
    guest = [t for t, k, _ in trace if k == "frame" and trigger <= t <= end]
    # Include the last baseline; skip desktop compositor presents that didn't change this ROI.
    changed = [b[0] for a, b in zip(frames, frames[1:]) if a[2] != b[2]]
    response = [t for t in changed if trigger <= t <= end]
    first = next(iter(response), None)
    baseline = any(t < trigger - QUIET_NS for t, _, _ in frames)
    quiet = not any(down - QUIET_NS <= t < trigger for t in changed)
    missed = any(trigger - QUIET_NS <= t <= (first or end) and n > 1 for t, n, _ in frames)
    status = ("missing_baseline" if not baseline else "unstable_baseline" if not quiet else
              "accumulated_desktop_frames" if missed else "missing_hid_report" if report is None else
              "no_visible_change" if first is None else "change_before_hid" if first < report else "ok")
    last_change = response[-1] if response else None
    # Do not declare a settled gesture if the ROI is still changing at the trial cutoff, or
    # if Desktop Duplication says it skipped presentations after our first observed change.
    accumulated = sum(n > 1 for t, n, _ in frames if trigger <= t <= end)
    tail_valid = status == "ok" and not accumulated
    settled = tail_valid and end - last_change >= QUIET_NS
    active = il.frame_cadence(response, touch_down, touch_lift) if tail_valid and touch_lift is not None else None
    candidates = [t for t in guest if report is not None and t >= report and (first is None or t <= first)]
    return {"status": status, "trigger_ns": trigger, "first_change_ns": first, "callback_ns": cb,
            "first_callback_ns": first_cb,
            "sync_ns": sync, "report_ns": report, "key_release_report_ns": release,
            "last_post_ns": last_post, "touch_lift_ns": touch_lift,
            "last_change_ns": last_change, "settled_at_cutoff": settled if tail_valid else None,
            "changed_frames_after_touch_lift": (sum(t > touch_lift for t in response)
                                                 if settled and touch_lift is not None else None),
            "changed_desktop_during_touch": active,
            "guest_frames_before_first_change_ns": candidates,
            "first_guest_frame_after_hid_ns": next((t for t in guest if report is not None and t >= report), None),
            "changed_desktop_gap_ns": [b - a for a, b in zip(response, response[1:])],
            "touch_callbacks": sum(k == "touch-cb" for _, k, _ in trace),
            "touch_reports": sum(k == "touch-rep" for _, k, _ in trace),
            "max_touch_queue": max((int(a[4]) for _, k, a in trace if k == "touch-sync"), default=None),
            "guest_frame_gap_ns": [b - a for a, b in zip(guest, guest[1:])],
            "accumulated_desktop_updates": accumulated}


def aggregate(trials):
    ok = [trial for trial in trials if trial["status"] == "ok"]

    def between(a, b, rows):
        return distribution([r[b] - r[a] for r in rows if r[a] is not None and r[b] is not None])
    settled = [r for r in ok if r["settled_at_cutoff"]]

    return {"post_to_first_changed_desktop_ms": between("trigger_ns", "first_change_ns", ok),
            "post_to_first_callback_ms": between("trigger_ns", "first_callback_ns", trials),
            "post_to_matched_callback_ms": between("trigger_ns", "callback_ns", trials),
            "callback_to_hid_enqueue_ms": between("callback_ns", "sync_ns", trials),
            "hid_enqueue_to_report_ms": between("sync_ns", "report_ns", trials),
            "callback_to_report_ms": between("callback_ns", "report_ns", trials),
            "key_press_report_to_release_report_ms": between("report_ns", "key_release_report_ns", trials),
            "last_post_to_touch_lift_ms": between("last_post_ns", "touch_lift_ns", trials),
            "last_post_to_last_changed_desktop_ms": between("last_post_ns", "last_change_ns", settled),
            "touch_lift_to_last_changed_desktop_ms": distribution([
                max(0, r["last_change_ns"] - r["touch_lift_ns"])
                for r in settled if r["touch_lift_ns"] is not None]),
            "hid_to_first_guest_frame_notification_ms": between("report_ns", "first_guest_frame_after_hid_ns", ok),
            "hid_to_first_changed_desktop_ms": between("report_ns", "first_change_ns", ok),
            "first_guest_frame_before_desktop_delta_ms": distribution([
                r["first_change_ns"] - r["guest_frames_before_first_change_ns"][0] for r in ok
                if r["guest_frames_before_first_change_ns"]]),
            "nearest_guest_frame_before_desktop_delta_ms": distribution([
                r["first_change_ns"] - r["guest_frames_before_first_change_ns"][-1] for r in ok
                if r["guest_frames_before_first_change_ns"]]),
            "per_trial_max_changed_desktop_gap_ms": distribution([
                max(r["changed_desktop_gap_ns"]) for r in ok
                if r["changed_desktop_gap_ns"] and not r["accumulated_desktop_updates"]]),
            "per_trial_max_guest_frame_gap_ms": distribution([
                max(r["guest_frame_gap_ns"]) for r in ok if r["guest_frame_gap_ns"]])}


def gesture(w, workload, i, drag_hz):
    sign = -1 if i % 2 == 0 else 1
    if workload in ("drag", "fling"):
        a, b = (0.75, 0.45) if sign < 0 else (0.45, 0.75)
        duration, hold = (120, 0) if workload == "fling" else (300, 250)
        il.do_drag(w, (0.5, a, 0.5, b), duration, drag_hz, hold)
        down, _, (_, origin) = next(p for p in w.posts if p[1] == il.WM_LBUTTONDOWN)
        trigger = next(t for t, m, (_, p) in w.posts if m == il.WM_MOUSEMOVE and t > down and p != origin)
    elif workload in ("wheel", "touchpad"):
        count, delta, gap = (1, 120, 16) if workload == "wheel" else (20, 30, 10)
        il.do_wheel(w, w.at(0.5, 0.5), sign * count, delta, gap, False, False, False)
        down = trigger = next(t for t, m, _ in w.posts if m == il.WM_MOUSEWHEEL)
    else:
        # Post a physical X down/up; independent of the host's current keyboard layout.
        w.key("x", True, (0x58, 0x2D, 0))
        w.key("x", False, (0x58, 0x2D, 0))
        down = trigger = next(t for t, m, _ in w.posts if m == il.WM_KEYDOWN)
    return down, trigger


def key_burst_stats(trace):
    """Match ordinary key-downs in FIFO order; modifier traffic can delay those reports."""
    pending = deque()
    delays = []
    previously_down = set()
    for t, kind, args in trace:
        if kind == "key-cb" and args[1] == "1" and int(args[0], 16) < 0xe0:
            pending.append((t, args[0]))
        elif kind == "kbd-rep":
            down = set(args[1:3]) - {"0"}
            pressed = down - previously_down
            while pending and pending[0][1] in pressed:
                posted, key = pending.popleft()
                pressed.remove(key)
                delays.append(t - posted)
            previously_down = down
    return {"press_callback_to_report_ms": distribution(delays), "matched": len(delays),
            "unmatched": len(pending)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--vm", default="final-1")
    p.add_argument("--capture", type=Path, required=True)
    p.add_argument("--trace", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--workload", choices=("drag", "fling", "wheel", "touchpad", "keys"), default="drag")
    p.add_argument("--drag-hz", type=int, default=125, help="posted position updates per second")
    p.add_argument("--samples", type=int, default=20)
    p.add_argument("--roi", type=float, nargs=4, default=(.18, .22, .82, .86),
                   metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"))
    p.add_argument("--prepare-settings", action="store_true", help="launch and pre-scroll Settings")
    a = p.parse_args()
    left, top, right, bottom = a.roi
    if a.samples < 1 or a.drag_hz < 1 or not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        p.error("need a positive sample count and drag rate, and an ordered ROI in [0, 1]")
    if not a.capture.is_file() or not a.trace.is_file():
        p.error("both the DXGI capture executable and QEMU trace must exist")
    if a.prepare_settings and a.workload == "keys":
        p.error("focus an empty guest text field yourself for the keys workload")
    # Match Desktop Duplication's physical desktop coordinates, even on scaled displays.
    il.u32.SetProcessDpiAwarenessContext.argtypes = [wintypes.HANDLE]
    il.u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    target, window = il.open_window(a.vm)
    region = bounds(window, a.roi)
    if a.prepare_settings:
        il.sim.launch(target, "com.apple.Preferences", wait=True)
        time.sleep(2)
        for _ in range(3):
            il.do_drag(window, (.5, .3, .5, .85), 300, 125, 150)
            time.sleep(.8)
        # Start just inside the list so neither direction repeatedly hits the top boundary.
        il.do_drag(window, (.5, .8, .5, .38), 320, 125, 250)
        time.sleep(1.5)

    pid = target.state["pids"]["qemu"]
    a.out.parent.mkdir(parents=True, exist_ok=True)
    trials = []
    burst = None
    with a.trace.open(encoding="ascii") as input_trace, subprocess.Popen(
            [str(a.capture.resolve()), *map(str, region)], stdout=subprocess.PIPE,
            text=True, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
        capture = DesktopCapture(proc)
        try:
            capture.wait_baseline()
            input_trace.seek(0, 2)  # disregard boot and warm-up activity
            for i in range(a.samples):
                time.sleep(.55)
                capture.wait_quiet()
                if bounds(window, a.roi) != region:
                    raise RuntimeError("phone moved or resized during capture")
                window.posts.clear()
                host_before, qemu_before = bench.host_busy_seconds(), bench.process_times(pid)[1]
                start = il.now_ns()
                down, trigger = gesture(window, a.workload, i, a.drag_hz)
                time.sleep(1.6 if a.workload in ("touchpad", "fling") else 1.0)
                end = il.now_ns()
                qemu_after, host_after = bench.process_times(pid)[1], bench.host_busy_seconds()
                # Drain frames delivered late by the OS but already timestamped before the cutoff.
                time.sleep(.08)
                capture.collect()
                if bounds(window, a.roi) != region:
                    raise RuntimeError("phone moved or resized during capture")
                trace = trace_window(input_trace, down, end)
                trial = trial_result(trace, capture.frames, a.workload, down, trigger, end,
                                     window.guest, last_post=window.posts[-1][0])
                wall = (end - start) / 1e9
                qemu_cores = (qemu_after - qemu_before) / wall
                trial.update(posts=window.posts[:], trace=trace, qemu_cores=round(qemu_cores, 2),
                             host_other_cores=round((host_after - host_before) / wall - qemu_cores, 2))
                trials.append(trial)
                print(f"{i + 1}/{a.samples}: {trial['status']}", flush=True)
            if a.workload == "keys":
                window.posts.clear()
                text, gap_ms = "Hello World 123", 12
                start = il.now_ns()
                il.do_keys(window, text, gap_ms)
                time.sleep(1)
                trace = trace_window(input_trace, start, il.now_ns())
                burst = dict(key_burst_stats(trace), text=text, gap_ms=gap_ms,
                             posts=window.posts[:], trace=trace)
        finally:
            proc.terminate()
            capture.reader.join()
    result = {"workload": a.workload, "drag_hz": a.drag_hz, "vm": a.vm, "run": str(target.run),
              "trace": str(a.trace.resolve()), "region": region, "roi": a.roi,
              "guest": window.guest, "client": window.client(), "qpc_frequency": capture.frequency,
              "summary": aggregate(trials), "desktop_frames": capture.frames, "trials": trials}
    if burst is not None:
        try:
            values = (e.get("value") for e in il.sim.describe_ui(target)["elements"])
            burst["guest_value_matches"] = any(burst["text"] in str(value) for value in values if value)
        except (KeyError, OSError, ValueError, RuntimeError) as exc:
            # Preserve the timed results even if guest accessibility is unavailable.
            burst["guest_value_error"] = str(exc)
        result["key_burst"] = burst
    a.out.write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(json.dumps(result["summary"], indent=1))
    if not any(r["status"] == "ok" for r in trials):
        raise SystemExit("no valid latency samples; see trial status in the result")


if __name__ == "__main__":
    main()
