#!/usr/bin/env python3
"""window-controls-test.py TAG SCENARIO...: run window-control scenarios against the running VM (posted
messages only, see input-latency.py) and write <dir>/<TAG>-<scenario>-<i>.json plus a summary.

Scenarios:
  settings      launch Settings and scroll it to the top (setup)
  drag          5 slow drags (300 ms at 125 Hz, held 250 ms before the lift): latency + tracking
  fling         3 quick drags (120 ms) released moving
  wheel         wheel notches (3 down, 3 up), list displacement from the accessibility tree
  touchpad      high-resolution deltas (30 of 120 every 10 ms), both directions
"""
import importlib.util
import json
import os
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("il", HERE / "input-latency.py")
il = importlib.util.module_from_spec(spec)
spec.loader.exec_module(il)
sim = il.sim

OUT = (il.DEV or il.APP) / "logs/controls"


def run_gesture(w, trace, fn, settle=1.5):
    time.sleep(0.4)
    w.posts.clear()
    start = il.now_ns()
    fn()
    time.sleep(settle)
    tr = il.read_trace(trace, start - 400_000_000)
    pre = sum(1 for x in tr if x[0] < start and x[1] == "frame")
    tr = [x for x in tr if x[0] >= start]
    r = il.analyze(tr, [p for p in w.posts if p[0] >= start], w.guest)
    r["frames_400ms_before"] = pre
    return r, tr


def rows(t):
    """Settings' visible cells: label -> y (points); vphoned's AX query fails now and then."""
    for _ in range(5):
        try:
            d = sim.describe_ui(t)
            return {e["label"]: e["frame"][1] for e in d["elements"] if e.get("label") and e.get("frame")}
        except ValueError:
            time.sleep(1)
    return {}


def displacement(before, after):
    common = [k for k in before if k in after]
    moves = [after[k] - before[k] for k in common]
    return round(statistics.median(moves), 1) if moves else None


def main():
    tag, scenarios = sys.argv[1], sys.argv[2:]
    trace = Path(os.environ["VPHONE_INPUT_TRACE"])
    t, w = il.open_window("final-1")
    results = {}

    def save(name, r, tr=None):
        (OUT / f"{tag}-{name}.json").write_text(json.dumps(r, indent=1), encoding="utf-8")
        if tr is not None:
            (OUT / f"{tag}-{name}.trace").write_text(
                "\n".join(f"{x[0]} {x[1]} {' '.join(x[2])}" for x in tr) + "\n", encoding="utf-8")
        results[name] = r
        print(name, json.dumps({k: v for k, v in r.items() if k != "keys"}), flush=True)

    for sc in scenarios:
        if sc == "settings":
            sim.launch(t, "com.apple.Preferences", wait=True)
            time.sleep(2)
            for _ in range(3):
                il.do_drag(w, (0.5, 0.3, 0.5, 0.9), 200, 125, 0)
                time.sleep(1.0)
            time.sleep(2)
        elif sc == "drag":
            for i in range(5):
                a = (0.5, 0.75, 0.5, 0.45) if i % 2 == 0 else (0.5, 0.45, 0.5, 0.75)
                r, tr = run_gesture(w, trace, lambda: il.do_drag(w, a, 300, 125, 250), 1.5)
                save(f"drag-{i}", r, tr)
        elif sc == "fling":
            for i in range(3):
                a = (0.5, 0.8, 0.5, 0.5) if i % 2 == 0 else (0.5, 0.5, 0.5, 0.8)
                r, tr = run_gesture(w, trace, lambda: il.do_drag(w, a, 120, 125, 0), 2.5)
                save(f"fling-{i}", r, tr)
        elif sc == "wheel":
            for i, notches in enumerate((-3, 3, -1, 1)):
                b = rows(t)
                r, tr = run_gesture(w, trace, lambda: il.do_wheel(w, w.at(0.5, 0.5), notches, 120, 40,
                                                                  False, False, False), 2.0)
                a = rows(t)
                r["notches"] = notches
                r["rows_moved_points"] = displacement(b, a)
                save(f"wheel-{i}", r, tr)
        elif sc == "touchpad":
            for i, sign in enumerate((-1, 1)):
                b = rows(t)
                r, tr = run_gesture(w, trace, lambda: il.do_wheel(w, w.at(0.5, 0.5), sign * 20, 30, 10,
                                                                  False, False, False), 2.5)
                a = rows(t)
                r["rows_moved_points"] = displacement(b, a)
                save(f"touchpad-{i}", r, tr)
        elif sc == "keys":
            # Settings' search field, typed into with posted keys (fast: 12 ms apart, Shift for
            # the capitals), its value read back from the accessibility tree.
            text = "Hello World 123"
            try:
                sim.tap_element(t, text="Search")
            except ValueError as exc:
                print("search field:", exc)
            time.sleep(1.5)
            r, tr = run_gesture(w, trace, lambda: il.do_keys(w, text, 12), 2.0)
            values = []
            for _ in range(8):
                try:
                    values = [e.get("value") for e in sim.describe_ui(t)["elements"] if e.get("value")]
                    break
                except ValueError:
                    time.sleep(1)
            r["typed"] = text
            r["values"] = values
            r["ok"] = any(text in str(v) for v in values)
            il.screenshot(t, OUT / f"{tag}-keys.jpg")
            save("keys", r, tr)
        elif sc == "cmdh":
            # Ctrl+H: Command+H where Ctrl is the guest's Command (Home), Ctrl+H (delete back) else.
            before = t.rpc("apps.foreground", timeout=60)
            w.key("ctrl", True)
            w.key("h", True, (0x48, 0x23, 0))
            w.key("h", False, (0x48, 0x23, 0))
            w.key("ctrl", False)
            time.sleep(3)
            after = t.rpc("apps.foreground", timeout=60)
            il.screenshot(t, OUT / f"{tag}-ctrl-h.jpg")
            save("ctrl-h", {"before": before, "after": after})
        else:
            raise SystemExit(f"unknown scenario {sc}")
    (OUT / f"{tag}-summary.json").write_text(json.dumps(results, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
