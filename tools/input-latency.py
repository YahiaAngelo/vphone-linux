#!/usr/bin/env python3
"""input-latency.py: drive the Warwin VM window with posted messages and measure how fast the
guest follows (Windows).

Needs a QEMU built with the input trace and a run started with
  VPHONE_INPUT_TRACE=<file>  REIMS_VGPU_SIM_TEST_FOCUS=1
The window is driven only by PostMessage to its HWND: no SendInput, no SetCursorPos, no focus
change. Each posted message's time is taken on QueryPerformanceCounter, the clock QEMU's trace
lines carry, so the two line up:

  post        this tool posted the message
  touch-cb    the window handed QEMU the fingers (reims-vgpu's UI thread)
  touch-sync  usb-touchscreen queued them as a report
  touch-rep   the guest took the report (its USB interrupt transfer completed)
  frame       the guest presented a frame

Commands (all take --vm, --trace, --out NAME for a JSON summary under --dir):
  drag  FX0 FY0 FX1 FY1 [--ms 300] [--hz 125] [--hold-ms 0]   left drag, fractions of the screen
  wheel FX FY [--notches 5] [--delta 120] [--gap-ms 16] [--horizontal] [--shift] [--ctrl]
  tap   FX FY
  keys  TEXT [--gap-ms 30]                                       type ASCII text as posted keys
"""
import argparse
import base64
import ctypes
import importlib
import json
import statistics
import sys
import time
from collections import Counter, defaultdict, deque
from ctypes import wintypes
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
from warwin_paths import WORKSPACE as DEV, APP
sim = importlib.import_module("warwin-sim")

u32 = ctypes.WinDLL("user32", use_last_error=True)
u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
u32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
u32.VkKeyScanW.argtypes = [wintypes.WCHAR]
u32.VkKeyScanW.restype = ctypes.c_short
EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP, WM_CHAR = 0x100, 0x101, 0x104, 0x105, 0x102
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x200, 0x201, 0x202
WM_RBUTTONDOWN, WM_RBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP = 0x204, 0x205, 0x207, 0x208
WM_MOUSEWHEEL, WM_MOUSEHWHEEL = 0x20A, 0x20E
MK_LBUTTON, MK_RBUTTON, MK_SHIFT, MK_CONTROL, MK_MBUTTON = 1, 2, 4, 8, 0x10

# name: (vk, scancode, extended)
KEYS = {"ctrl": (0x11, 0x1D, 0), "shift": (0x10, 0x2A, 0), "alt": (0x12, 0x38, 0),
        "enter": (0x0D, 0x1C, 0), "backspace": (0x08, 0x0E, 0), "tab": (0x09, 0x0F, 0),
        "up": (0x26, 0x48, 1), "down": (0x28, 0x50, 1), "left": (0x25, 0x4B, 1), "right": (0x27, 0x4D, 1),
        "escape": (0x1B, 0x01, 0)}


def now_ns():
    return time.perf_counter_ns()


def sleep_until(t_ns):
    while True:
        left = t_ns - now_ns()
        if left <= 0:
            return
        if left > 2_000_000:
            time.sleep((left - 1_500_000) / 1e9)


def target(vm):
    return sim.resolve(argparse.Namespace(vm=vm, vsock=None, cid=None))


def hwnd_of(pid):
    found = []

    def cb(h, _):
        p = wintypes.DWORD()
        u32.GetWindowThreadProcessId(h, ctypes.byref(p))
        if p.value == pid and u32.IsWindowVisible(h):
            buf = ctypes.create_unicode_buffer(512)
            u32.GetWindowTextW(h, buf, 512)
            cls = ctypes.create_unicode_buffer(256)
            u32.GetClassNameW(h, cls, 256)
            found.append((h, buf.value, cls.value))
        return True

    u32.EnumWindows(EnumProc(cb), 0)
    return found


class Window:
    """The VM window: its HWND and the guest's mode, whose image fills the client area kept to
    its aspect ratio."""

    def __init__(self, hwnd, guest):
        self.h = hwnd
        self.guest = guest
        self.posts = []

    def client(self):
        r = wintypes.RECT()
        u32.GetClientRect(self.h, ctypes.byref(r))
        return r.right, r.bottom

    def image(self):
        cw, ch = self.client()
        gw, gh = self.guest
        s = min(cw / gw, ch / gh)
        w, h = gw * s, gh * s
        return (cw - w) / 2, (ch - h) / 2, w, h

    def at(self, fx, fy):
        """The client point at fraction (fx, fy) of the image."""
        x, y, w, h = self.image()
        return round(x + fx * w), round(y + fy * h)

    def guest_px(self, p):
        x, y, w, h = self.image()
        return ((p[0] - x) / w * self.guest[0], (p[1] - y) / h * self.guest[1])

    def post(self, msg, wp, lp, note=None):
        t = now_ns()
        if not u32.PostMessageW(self.h, msg, wp, lp):
            raise OSError(ctypes.get_last_error(), "PostMessageW")
        self.posts.append((t, msg, note))
        return t

    @staticmethod
    def lp(x, y):
        return (y & 0xFFFF) << 16 | (x & 0xFFFF)

    def key(self, name, down, vk_sc=None):
        vk, sc, ext = vk_sc or KEYS[name]
        sys_ = name == "alt"
        lp = 1 | sc << 16 | ext << 24
        if sys_:
            lp |= 1 << 29
        if not down:
            lp |= 1 << 30 | 1 << 31
        msg = (WM_SYSKEYDOWN if down else WM_SYSKEYUP) if sys_ else (WM_KEYDOWN if down else WM_KEYUP)
        return self.post(msg, vk, lp, (name, down))

    def char_key(self, ch, down):
        """The key that types ASCII `ch`, with Shift where it needs it: [(name, down, vk_sc)]."""
        scan = u32.VkKeyScanW(ch)
        vk, shift = scan & 0xFF, bool(scan & 0x100)
        sc = u32.MapVirtualKeyW(vk, 0)
        return vk, sc, shift

    def move(self, p, mk=0, note=None):
        return self.post(WM_MOUSEMOVE, mk, self.lp(*p), note or ("move", p))

    def wheel_event(self, p, delta, horizontal=False, mk=0):
        sp = wintypes.POINT(*p)
        u32.ClientToScreen(self.h, ctypes.byref(sp))
        return self.post(WM_MOUSEHWHEEL if horizontal else WM_MOUSEWHEEL,
                         (delta & 0xFFFF) << 16 | mk, self.lp(sp.x, sp.y), ("wheel", delta))


def open_window(vm):
    t = target(vm)
    pid = t.state["pids"]["qemu"]
    wins = [w for w in hwnd_of(pid) if w[2].startswith("SDL")]
    if len(wins) != 1:
        raise SystemExit(f"want one SDL window of QEMU {pid}, found {hwnd_of(pid)}")
    # The launcher supplies this exact mode to apple-gfx; UIKit points can be narrower
    # than the scanout (e.g. the 448x932 aligned 1x mode has 430x932 logical points).
    width, height = (t.vm / "gfx-res").read_text(encoding="ascii").strip().split("x")
    guest = int(width), int(height)
    return t, Window(wins[0][0], guest)


# ---- the trace ----

def read_trace(path, since):
    out = []
    with open(path, encoding="ascii", errors="replace") as f:
        for line in f:
            parts = line.split()
            if len(parts) < 2 or not parts[0].isdigit():
                continue
            t = int(parts[0])
            if t >= since:
                out.append((t, parts[1], parts[2:]))
    return sorted(out, key=lambda event: event[0])


def ms(ns):
    return round(ns / 1e6, 2)


def summary(values):
    if not values:
        return None
    v = sorted(values)
    return {"n": len(v), "min": ms(v[0]), "median": ms(statistics.median(v)),
            "p90": ms(v[min(len(v) - 1, int(len(v) * 0.9))]),
            "p95": ms(v[(95 * len(v) + 99) // 100 - 1]), "max": ms(v[-1])}


def fingers(args):
    """The down mask and slot 0 as logged (guest pixels in touch-cb, HID axes otherwise)."""
    return int(args[0], 16), int(args[1]), int(args[2])


def window_fingers(args, guest_mode):
    """Apply apple_gfx_input_touch's conversion from guest pixels to 15-bit HID axes."""
    width, height = guest_mode
    mask, x, y = fingers(args)
    return mask, min(x, width - 1) * 0x7fff // width, min(y, height - 1) * 0x7fff // height


def contact_state(args, guest_mode=None):
    """The two traced HID slots, including their last coordinates on lift."""
    if guest_mode is None:
        return (*fingers(args), int(args[3]), int(args[4]))
    _, x1, y1 = window_fingers((args[0], args[3], args[4]), guest_mode)
    return (*window_fingers(args, guest_mode), x1, y1)


def match_touch_reports(callbacks, reports):
    """One-to-one, causal matches in callback order. Count extras separately from intentional coalescing."""
    pending = defaultdict(deque)
    index, consumed = 0, -1
    matched, duplicates = [], 0
    last_report = None
    for t, state in reports:
        while index < len(callbacks) and callbacks[index][0] <= t:
            pending[callbacks[index][1]].append(index)
            index += 1
        candidates = pending[state]
        while candidates and candidates[0] <= consumed:
            candidates.popleft()
        if candidates:
            consumed = candidates.popleft()
            matched.append(t - callbacks[consumed][0])
        elif state == last_report:
            duplicates += 1
        last_report = state
    return matched, duplicates


def frame_cadence(frames, begin, end):
    span = [f for f in frames if begin <= f <= end]
    return {"n": len(span), "window_ms": ms(end - begin),
            "fps": round((len(span) - 1) * 1e9 / (span[-1] - span[0]), 1)
            if len(span) > 1 and span[-1] > span[0] else None,
            "interval_ms": summary([b - a for a, b in zip(span, span[1:])])}


def analyze(trace, posts, guest_mode):
    """Latency of each stage, and the guest's frames, for the posts of one gesture."""
    cbs = [(t, contact_state(a, guest_mode)) for t, k, a in trace if k == "touch-cb"]
    syncs = [a for _, k, a in trace if k == "touch-sync"]
    reps = [(t, contact_state(a)) for t, k, a in trace if k == "touch-rep"]
    frames = [t for t, k, a in trace if k == "frame"]
    keys = [(t, k, a) for t, k, a in trace if k.startswith("key") or k.startswith("kbd")]
    r = {"posts": len(posts), "touch_cb": len(cbs), "touch_rep": len(reps), "frames": len(frames)}
    start = posts[0][0] if posts else 0
    # post -> cb: each post's first callback at or after it (in order).
    post_cb = []
    j = 0
    for t, _, _ in posts:
        while j < len(cbs) and cbs[j][0] < t:
            j += 1
        if j < len(cbs):
            post_cb.append(cbs[j][0] - t)
    r["post_to_touch_cb_ms"] = summary(post_cb)
    cb_rep, duplicates = match_touch_reports(cbs, reps)
    r["touch_cb_to_rep_ms"] = summary(cb_rep)
    r["touch_cb_not_reported"] = len(cbs) - len(cb_rep)
    r["touch_rep_unmatched"] = len(reps) - len(cb_rep)
    r["touch_rep_duplicate"] = duplicates
    dispositions = Counter(a[5] for a in syncs if len(a) > 5)
    r["touch_sync_dispositions"] = dict(dispositions) if dispositions else None
    r["contact_transitions"] = []
    mask = 0
    for t, state in reps:
        if state[0] != mask:
            mask = state[0]
            r["contact_transitions"].append({"ms": ms(t - start), "mask": mask, "axes": state[1:]})
    if reps:
        r["touch_home_fallback"] = sum(1 for _, k, _ in trace if k == "touch-home")
    if reps:
        gaps = [b[0] - a[0] for a, b in zip(reps, reps[1:])]
        r["rep_interval_ms"] = summary(gaps)
    # Touch down and first movement.
    downs = [x for x in reps if x[1][0]]
    if downs:
        r["post_to_down_rep_ms"] = ms(downs[0][0] - start)
        first = downs[0][1]
        moved = [x for x in downs if x[1][0] == first[0] and x[1][1:] != first[1:]]
        if moved:
            t_move = moved[0][0]
            # The first post that moved the pointer.
            move_posts = [p for p in posts if p[2] and p[2][0] == "move" and p[0] > start]
            after = [f for f in frames if f > t_move]
            r["first_move_rep_after_start_ms"] = ms(t_move - start)
            if after:
                r["first_move_rep_to_frame_ms"] = ms(after[0] - t_move)
                r["start_to_first_moved_frame_ms"] = ms(after[0] - start)
                if move_posts:
                    r["first_move_post_to_frame_ms"] = ms(after[0] - move_posts[0][0])
        ups = [x for x in reps if not x[1][0] and x[0] > downs[0][0]]
        if ups:
            if posts:
                r["lift_rep_after_last_post_ms"] = ms(ups[-1][0] - posts[-1][0])
            r["frames_touch_active"] = frame_cadence(frames, downs[0][0], ups[-1][0])
            r["frames_during"] = frame_cadence(frames, downs[0][0], ups[-1][0] + 300_000_000)
    pre = [f for f in frames if f < start]
    r["frames_before_start"] = len(pre)
    after_all = [f for f in frames if f >= start]
    if after_all:
        r["last_frame_after_start_ms"] = ms(after_all[-1] - start)
    if keys:
        r["keys"] = [(ms(t - start), k, a) for t, k, a in keys]
    return r


# ---- gestures ----

def do_drag(w, a, ms_, hz, hold_ms, release=True, mk_extra=0):
    p0, p1 = w.at(*a[:2]), w.at(*a[2:])
    period = int(1e9 / hz)
    steps = max(1, round(ms_ * 1e6 / period))
    t0 = now_ns()
    w.move(p0, mk_extra)
    w.post(WM_LBUTTONDOWN, MK_LBUTTON | mk_extra, w.lp(*p0), ("down", p0))
    t = t0 + period
    for i in range(1, steps + 1):
        sleep_until(t)
        p = (round(p0[0] + (p1[0] - p0[0]) * i / steps), round(p0[1] + (p1[1] - p0[1]) * i / steps))
        w.move(p, MK_LBUTTON | mk_extra)
        t += period
    if hold_ms:
        sleep_until(t + hold_ms * 1_000_000)
    if release:
        w.post(WM_LBUTTONUP, mk_extra, w.lp(*p1), ("up", p1))


def do_wheel(w, p, notches, delta, gap_ms, horizontal, shift, ctrl):
    mk = (MK_SHIFT if shift else 0) | (MK_CONTROL if ctrl else 0)
    w.move(p, mk)
    t = now_ns()
    sign = 1 if notches > 0 else -1
    for _ in range(abs(notches)):
        sleep_until(t)
        if shift:
            w.key("shift", True)
        if ctrl:
            w.key("ctrl", True)
        w.wheel_event(p, sign * delta, horizontal, mk)
        t += int(gap_ms * 1e6)
    time.sleep(0.05)
    if shift:
        w.key("shift", False)
    if ctrl:
        w.key("ctrl", False)


def do_keys(w, text, gap_ms):
    t = now_ns()
    for ch in text:
        vk, sc, shift = w.char_key(ch, True)
        sleep_until(t)
        if shift:
            w.key("shift", True)
        w.key(ch, True, (vk, sc, 0))
        w.key(ch, False, (vk, sc, 0))
        if shift:
            w.key("shift", False)
        t += int(gap_ms * 1e6)


def screenshot(t, path, max_dimension=600):
    data, _ = sim.screenshot(t, max_dimension=max_dimension)
    Path(path).write_bytes(data)
    return str(path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vm", default="final-1")
    ap.add_argument("--trace", required=True, help="the run's VPHONE_INPUT_TRACE file")
    ap.add_argument("--dir", default=str((DEV or APP) / "logs/controls"))
    ap.add_argument("--out", help="summary name (JSON under --dir)")
    ap.add_argument("--settle", type=float, default=1.5, help="seconds to wait after the gesture")
    ap.add_argument("--shots", action="store_true", help="vphoned screenshots before and after")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("drag")
    d.add_argument("frac", type=float, nargs=4)
    d.add_argument("--ms", type=float, default=300)
    d.add_argument("--hz", type=float, default=125)
    d.add_argument("--hold-ms", type=float, default=0)
    d.add_argument("--alt", action="store_true")
    wh = sub.add_parser("wheel")
    wh.add_argument("frac", type=float, nargs=2)
    wh.add_argument("--notches", type=int, default=5)
    wh.add_argument("--delta", type=int, default=120)
    wh.add_argument("--gap-ms", type=float, default=16)
    wh.add_argument("--horizontal", action="store_true")
    wh.add_argument("--shift", action="store_true")
    wh.add_argument("--ctrl", action="store_true")
    tp = sub.add_parser("tap")
    tp.add_argument("frac", type=float, nargs=2)
    kp = sub.add_parser("keys")
    kp.add_argument("text")
    kp.add_argument("--gap-ms", type=float, default=30)
    a = ap.parse_args()

    t, w = open_window(a.vm)
    out = Path(a.dir)
    out.mkdir(parents=True, exist_ok=True)
    if a.shots and a.out:
        screenshot(t, out / f"{a.out}-before.jpg")
    time.sleep(0.3)
    start = now_ns()
    if a.cmd == "drag":
        if a.alt:
            w.key("alt", True)
        do_drag(w, a.frac, a.ms, a.hz, a.hold_ms)
        if a.alt:
            w.key("alt", False)
    elif a.cmd == "wheel":
        do_wheel(w, w.at(*a.frac), a.notches, a.delta, a.gap_ms, a.horizontal, a.shift, a.ctrl)
    elif a.cmd == "tap":
        p = w.at(*a.frac)
        w.move(p)
        w.post(WM_LBUTTONDOWN, MK_LBUTTON, w.lp(*p), ("down", p))
        time.sleep(0.05)
        w.post(WM_LBUTTONUP, 0, w.lp(*p), ("up", p))
    elif a.cmd == "keys":
        do_keys(w, a.text, a.gap_ms)
    time.sleep(a.settle)
    trace = read_trace(a.trace, start - 400_000_000)
    pre = [x for x in trace if x[0] < start]
    trace = [x for x in trace if x[0] >= start]
    posts = [p for p in w.posts if p[0] >= start]
    r = analyze(trace, posts, w.guest)
    r["frames_400ms_before"] = sum(1 for x in pre if x[1] == "frame")
    r.update(cmd=a.cmd, args={k: v for k, v in vars(a).items() if k not in ("trace", "dir")},
             guest=w.guest, client=w.client())
    if a.shots and a.out:
        r["shot_after"] = screenshot(t, out / f"{a.out}-after.jpg")
    text = json.dumps(r, indent=1)
    print(text)
    if a.out:
        (out / f"{a.out}.json").write_text(text, encoding="utf-8")
        (out / f"{a.out}.trace").write_text(
            "\n".join(f"{x[0]} {x[1]} {' '.join(x[2])}" for x in trace) + "\n"
            + "\n".join(f"{p[0]} post {p[1]:#x} {p[2]}" for p in posts) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
