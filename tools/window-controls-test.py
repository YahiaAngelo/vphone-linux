#!/usr/bin/env python3
"""window-controls-test.py TAG SCENARIO...: run window-control scenarios against the running VM (posted
messages only, see input-latency.py) and write <dir>/<TAG>-<scenario>-<i>.json plus a summary.

Scenarios:
  settings      launch Settings and scroll it to the top (setup)
  drag          5 slow drags (300 ms at 125 Hz, held 250 ms before the lift): latency + tracking
  fling         3 quick drags (120 ms) released moving
  wheel         wheel notches (3 down, 3 up), list displacement from the accessibility tree
  touchpad      high-resolution deltas (30 of 120 every 10 ms), both directions
  drag1000      the same slow drag at 1000 Hz; HID coalescing and last-position tracking
  pinch        Alt+drag; two stable contact slots, including a false-Home guard test
  home         bottom edge to Home from Settings
  control-center  upper-right edge to Control Center
  back         left edge to back out of Settings > General
  longpress    right-click Settings on Home; inspect its quick action menu
"""
import argparse
import importlib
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
bench = importlib.import_module("warwin-bench")

OUT = (il.DEV or il.APP) / "logs/controls"


def run_gesture(w, trace, fn, pid, settle=1.5):
    time.sleep(0.4)
    w.posts.clear()
    host, qemu = bench.host_busy_seconds(), bench.process_times(pid)[1]
    start = il.now_ns()
    fn()
    time.sleep(settle)
    elapsed = (il.now_ns() - start) / 1e9
    other = (bench.host_busy_seconds() - host - (bench.process_times(pid)[1] - qemu)) / elapsed
    tr = il.read_trace(trace, start - 400_000_000)
    pre = sum(1 for x in tr if x[0] < start and x[1] == "frame")
    tr = [x for x in tr if x[0] >= start]
    r = il.analyze(tr, [p for p in w.posts if p[0] >= start], w.guest)
    r["frames_400ms_before"] = pre
    r["other_host_cores"] = round(other, 2)
    return r, tr


def rows(t):
    """Settings' visible cells: label -> y (points); vphoned's AX query fails now and then."""
    for _ in range(2):
        try:
            return {e["label"]: e["frame"][1] for e in ax(t) if e.get("label") and e.get("frame")}
        except sim.FAILURES:
            time.sleep(.4)
    return {}


def displacement(before, after):
    common = [k for k in before if k in after]
    moves = [after[k] - before[k] for k in common]
    return round(statistics.median(moves), 1) if moves else None


def ax(t):
    # Short deadline for screenshots/AX probes to leave the gesture data usable on a busy guest.
    tree = t.rpc("ui.tree", timeout=6, visible_only=True, max_elements=500)
    return [sim.compact(e) for e in tree.get("elements") or []]


def labels(t):
    return [e["label"] for e in ax(t) if e.get("label")]


def scroll_result(r, before, after, expected_sign):
    moved = displacement(before, after)
    r.update(rows_moved_points=moved, expected_scroll_sign=expected_sign,
             action_ok=None if moved is None else moved * expected_sign > 0)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("tag")
    p.add_argument("scenarios", nargs="+")
    p.add_argument("--vm", default="final-1")
    p.add_argument("--dir", type=Path, default=OUT)
    p.add_argument("--screens", action="store_true", help="save one pair of guest screenshots per scenario")
    p.add_argument("--general-point", type=float, nargs=2, metavar=("X", "Y"),
                   help="verified General row position as guest image fractions when AX is unavailable")
    p.add_argument("--longpress-point", type=float, nargs=2, metavar=("X", "Y"),
                   help="verified Settings icon position as guest image fractions when AX is unavailable")
    a = p.parse_args()
    tag, scenarios, out = a.tag, a.scenarios, a.dir
    out.mkdir(parents=True, exist_ok=True)
    trace = Path(os.environ["VPHONE_INPUT_TRACE"])
    t, w = il.open_window(a.vm)
    pid = t.state["pids"]["qemu"]
    results = {}

    def gesture(fn, settle=1.5):
        return run_gesture(w, trace, fn, pid, settle)

    def shot(name):
        if a.screens:
            try:
                data = t.rpc("screen.screenshot", timeout=8, max_dimension=600)
                (out / f"{tag}-{name}.jpg").write_bytes(il.base64.b64decode(data["data"], validate=True))
                return data
            except sim.FAILURES as exc:
                print(f"{name}: screenshot: {exc}", flush=True)
        return None

    def settings():
        sim.launch(t, "com.apple.Preferences", wait=True, timeout=30)
        time.sleep(2)
        for _ in range(3):
            il.do_drag(w, (0.5, 0.3, 0.5, 0.9), 200, 125, 0)
            time.sleep(1.0)
        time.sleep(1)

    def save(name, r, tr=None):
        (out / f"{tag}-{name}.json").write_text(json.dumps(r, indent=1), encoding="utf-8")
        if tr is not None:
            (out / f"{tag}-{name}.trace").write_text(
                "\n".join(f"{x[0]} {x[1]} {' '.join(x[2])}" for x in tr) + "\n"
                + "\n".join(f"{t} post {msg:#x} {note}" for t, msg, note in w.posts) + "\n", encoding="utf-8")
        results[name] = r
        print(name, json.dumps({k: v for k, v in r.items() if k != "keys"}), flush=True)

    for sc in scenarios:
        if sc == "settings":
            settings()
        elif sc in ("drag", "drag1000", "fling"):
            shot(f"{sc}-before")
            hz = 1000 if sc == "drag1000" else 125
            duration, hold = (120, 0) if sc == "fling" else (300, 250)
            for i in range(3 if sc in ("fling", "drag1000") else 5):
                sign = -1 if i % 2 == 0 else 1
                start, end = (0.75, 0.45) if sign < 0 else (0.45, 0.75)
                b = rows(t)
                r, tr = gesture(lambda: il.do_drag(w, (0.5, start, 0.5, end), duration, hz, hold),
                                2.0 if sc == "fling" else 1.5)
                scroll_result(r, b, rows(t), sign)
                save(f"{sc}-{i}", r, tr)
            shot(f"{sc}-after")
        elif sc == "wheel":
            shot(f"{sc}-before")
            for i, notches in enumerate((-3, 3, -1, 1)):
                b = rows(t)
                r, tr = gesture(lambda: il.do_wheel(w, w.at(0.5, 0.5), notches, 120, 40,
                                                   False, False, False), 2.0)
                r["notches"] = notches
                scroll_result(r, b, rows(t), -1 if notches < 0 else 1)
                save(f"wheel-{i}", r, tr)
            shot(f"{sc}-after")
        elif sc == "touchpad":
            shot(f"{sc}-before")
            for i, sign in enumerate((-1, 1)):
                b = rows(t)
                r, tr = gesture(lambda: il.do_wheel(w, w.at(0.5, 0.5), sign * 20, 30, 10,
                                                   False, False, False), 2.0)
                scroll_result(r, b, rows(t), sign)
                save(f"touchpad-{i}", r, tr)
            shot(f"{sc}-after")
        elif sc == "pinch":
            def pinch(drag):
                w.key("alt", True)
                try:
                    il.do_drag(w, drag, 300, 125, 120)
                finally:
                    w.key("alt", False)

            shot("pinch-before")
            r, tr = gesture(lambda: pinch((.35, .45, .15, .35)))
            masks = [x["mask"] for x in r["contact_transitions"]]
            r.update(report_shape_ok=masks == [3, 0], action_ok=None)
            save(sc, r, tr)
            shot("pinch-after")
            try:
                settings()
                shot("pinch-edge-before")
                before = t.rpc("apps.foreground", timeout=6)
                r, tr = gesture(lambda: pinch((.5, .998, .5, .55)), 2.0)
                shot("pinch-edge-after")
                masks = [x["mask"] for x in r["contact_transitions"]]
                r.update(before=before, report_shape_ok=masks == [3, 0], action_ok=None)
                try:
                    after = t.rpc("apps.foreground", timeout=6)
                    r["after"] = after
                    if r["report_shape_ok"] and before.get("bundle_id") == "com.apple.Preferences":
                        r["action_ok"] = (after.get("bundle_id") == "com.apple.Preferences" and
                                          r.get("touch_home_fallback") == 0)
                except sim.FAILURES as exc:
                    r["observation_error"] = str(exc)
                save("pinch-edge", r, tr)
            except sim.FAILURES as exc:
                save("pinch-edge", {"action_ok": None, "setup_error": str(exc)})
            try:
                sim.launch(t, "com.apple.Preferences", wait=True, timeout=15)
            except sim.FAILURES as exc:
                print(f"pinch-edge cleanup: {exc}", flush=True)
        elif sc in ("home", "control-center", "back", "longpress"):
            try:
                if sc == "longpress":
                    sim.press_button(t, "home")
                    time.sleep(1.0)
                    frame = shot(f"{sc}-before")
                    if a.longpress_point:
                        p0 = w.at(*a.longpress_point)
                    else:
                        if frame is None:
                            frame = t.rpc("screen.screenshot", timeout=8, max_dimension=1)
                        icon = next(e["frame"] for e in ax(t) if e.get("label") == "Settings" and e.get("frame"))
                        x, y, width, height = icon
                        p0 = w.at((x + width / 2) / frame["point_width"],
                                  (y + height / 2) / frame["point_height"])

                    def perform():
                        w.move(p0)
                        w.post(il.WM_RBUTTONDOWN, il.MK_RBUTTON, w.lp(*p0), ("down", p0))
                        time.sleep(.05)
                        w.post(il.WM_RBUTTONUP, 0, w.lp(*p0), ("up", p0))
                else:
                    settings()
                    if sc == "back":
                        shot("back-setup")
                        if a.general_point:
                            p0 = w.at(*a.general_point)
                            w.move(p0)
                            w.post(il.WM_LBUTTONDOWN, il.MK_LBUTTON, w.lp(*p0), ("down", p0))
                            time.sleep(.05)
                            w.post(il.WM_LBUTTONUP, 0, w.lp(*p0), ("up", p0))
                        else:
                            t.rpc("ui.tap_element", timeout=10, text="General", match="exact", index=0)
                        # FrontBoard can acknowledge the tap before General is drawn.
                        time.sleep(3)
                    shot(f"{sc}-before")
                    drag = {"home": (.5, .998, .5, .55),
                            "control-center": (.94, .002, .94, .35),
                            "back": (.002, .55, .66, .55)}[sc]

                    def perform():
                        il.do_drag(w, drag, 220, 125, 0)

                try:
                    before = t.rpc("apps.foreground", timeout=6) if sc == "home" else labels(t)
                except sim.FAILURES as exc:
                    before = None
                    print(f"{sc}: pre-gesture observation: {exc}", flush=True)
                r, tr = gesture(perform, 2.0)
                shot(f"{sc}-after")
                r["before"] = before
                try:
                    after = t.rpc("apps.foreground", timeout=6) if sc == "home" else labels(t)
                    ok = None
                    if sc == "home" and before is not None:
                        ok = (before.get("bundle_id") == "com.apple.Preferences"
                              and after.get("bundle_id") == "com.apple.springboard")
                    elif sc == "control-center":
                        # vphoned can return the underlying app's tree rather than SpringBoard's
                        # overlay. A missing match does not disprove the screenshot.
                        if all(any(name in label.casefold() for label in after) for name in ("brightness", "volume")):
                            ok = True
                    elif sc == "back" and before is not None and "About" in before:
                        ok = "About" not in after and "General" in after
                    elif sc == "longpress":
                        ok = any("edit home screen" in label.casefold() for label in after)
                    r.update(before=before, after=after, action_ok=ok)
                except sim.FAILURES as exc:
                    r.update(action_ok=None, observation_error=str(exc))
                save(sc, r, tr)
                if sc == "control-center":
                    try:
                        sim.press_button(t, "home")
                    except sim.FAILURES as exc:
                        print(f"{sc}: dismissing overlay: {exc}", flush=True)
            except (*sim.FAILURES, StopIteration) as exc:
                save(sc, {"action_ok": None, "setup_error": str(exc) or type(exc).__name__})
        elif sc == "keys":
            # Settings' search field, typed into with posted keys (fast: 12 ms apart, Shift for
            # the capitals), its value read back from the accessibility tree.
            text = "Hello World 123"
            try:
                sim.tap_element(t, text="Search")
            except ValueError as exc:
                print("search field:", exc)
            r, tr = gesture(lambda: il.do_keys(w, text, 12), 2.0)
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
            il.screenshot(t, out / f"{tag}-keys.jpg")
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
            il.screenshot(t, out / f"{tag}-ctrl-h.jpg")
            save("ctrl-h", {"before": before, "after": after})
        else:
            raise SystemExit(f"unknown scenario {sc}")
    (out / f"{tag}-summary.json").write_text(json.dumps(results, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
