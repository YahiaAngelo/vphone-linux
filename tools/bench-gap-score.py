#!/usr/bin/env python3
"""bench-gap-score.py: frame-gap scores of warwin-bench runs that leave out the idle edges.

    python -B tools/bench-gap-score.py [LABEL=]BENCH.json ... [--windows settings_scroll,home_pages]
        [--json OUT]

Why: warwin-bench's `guest_gap_p95_ms` is the p95 of the window's per-second maximum gaps (one
REIMS_VGPU_STATS line per second, ~11 in a Settings window), and the p95 of 11 values is their
maximum. That maximum usually falls on an edge of the window, where nothing is wrong:
- the last line covers the tail after the final swipe, where the scroll has come to rest and iOS
  drops its refresh to about 1 Hz (gaps of 700-980 ms, nothing to draw);
- the first line's gap reaches back to the last frame before the window, seconds earlier when the
  screen was still (gaps of 4-5.7 s).
Over 111 archived Settings windows the maximum was the last line in 62 and the first in most of the
warm rest; the median gap95 was 914 ms, 389 ms without the last line.

Each window here keeps only its "active" lines: the first line dropped, and every line whose second
ended later than the input's end plus 0.5 s of momentum (`t > wall_s - tail + 0.5`, warwin-bench's
`--tail`, default 1.5 s, which includes the last swipe's `--gap`), so a stall while content moves
counts and an idle screen does not. Per
window: active max gap, the median of the active per-second maxima, frames per second over the
active lines, and warwin-bench's own fps and gap95 for reference. Run 1 of a bench (the first sweep
after the boot's --ready-after, when Settings first scrolls and guest daemons are still busy) is
reported apart from runs 2+ (warm): they measure different things and must not be pooled.

Each BENCH.json may carry a label (`A=path`); without one the file's stem names the arm. Several
files of one label (A=run1.json A=run2.json) are pooled per run index. Exit 0; a window without
stats lines is reported as missing.
"""
import argparse
import json
from pathlib import Path
import statistics
import sys

sys.dont_write_bytecode = True

MOMENTUM_S = 0.5


def active_lines(window, tail):
    lines = window.get("stats_lines") or []
    wall = window.get("wall_s")
    if not lines or wall is None:
        return []
    cut = wall - tail + MOMENTUM_S
    return [l for l in lines[1:] if l.get("guest_max_gap_ms") is not None and l["t"] <= cut + 1e-9]


def score(window, tail):
    act = active_lines(window, tail)
    gaps = [l["guest_max_gap_ms"] for l in act]
    fps = [l["guest_fps"] for l in act if l.get("guest_fps") is not None]
    r = lambda x, n=1: None if x is None else round(x, n)
    return {"active_s": len(act),
            "active_gap_max_ms": r(max(gaps)) if gaps else None,
            "active_gap_med_ms": r(statistics.median(gaps)) if gaps else None,
            "active_fps": r(statistics.fmean(fps)) if fps else None,
            "bench_fps": window.get("guest_fps_mean"), "bench_gap95_ms": window.get("guest_gap_p95_ms"),
            "valid": window.get("valid", True), "host_other_cores": window.get("host_other_cores")}


def load(spec):
    label, sep, path = spec.partition("=")
    if not sep or not Path(path).suffix:
        label, path = Path(spec).stem, spec
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    tail = float((data.get("args") or {}).get("tail", 1.5))
    return label, path, tail, data.get("runs", [])


def med(values):
    v = [x for x in values if x is not None]
    return round(statistics.median(v), 1) if v else None


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("bench", nargs="+", help="[LABEL=]warwin-bench JSON")
    ap.add_argument("--windows", default="settings_scroll,home_pages")
    ap.add_argument("--json", type=Path, help="write every per-run score here")
    a = ap.parse_args()
    names = [n for n in a.windows.split(",") if n]
    per = []  # (label, file, run index, window, score)
    for spec in a.bench:
        label, path, tail, runs = load(spec)
        for i, run in enumerate(runs):
            for name in names:
                w = (run.get("windows") or {}).get(name)
                if w is not None:
                    per.append((label, path, i, name, score(w, tail)))
    cols = ("active_fps", "active_gap_max_ms", "active_gap_med_ms", "bench_fps", "bench_gap95_ms",
            "active_s", "host_other_cores", "valid")
    heads = ("act_fps", "act_gapmax", "act_gapmed", "fps", "gap95", "act_s", "hostoth", "ok")
    rows = [("arm", "run", "window") + heads]
    for label, path, i, name, s in per:
        rows.append((label, str(i + 1), name) + tuple("-" if s[c] is None else str(s[c]) for c in cols))
    summary = {}
    for label in dict.fromkeys(p[0] for p in per):
        for name in names:
            for phase, pick in (("run1", lambda i: i == 0), ("warm", lambda i: i > 0)):
                ss = [s for l, _, i, n, s in per if l == label and n == name and pick(i) and s["valid"]]
                if not ss:
                    continue
                m = {c: med(s[c] for s in ss) for c in cols[:5]}
                m["n"] = len(ss)
                summary.setdefault(label, {}).setdefault(name, {})[phase] = m
                rows.append((label, f"med {phase} n={len(ss)}", name)
                            + tuple("-" if m[c] is None else str(m[c]) for c in cols[:5]) + ("", "", ""))
    widths = [max(len(r[k]) for r in rows) for k in range(len(rows[0]))]
    print("\n".join("  ".join(c.rjust(widths[k]) if k > 2 else c.ljust(widths[k]) for k, c in enumerate(r))
                    for r in rows))
    if a.json:
        a.json.write_text(json.dumps({"per_run": [{"arm": l, "file": f, "run": i + 1, "window": n, **s}
                                                  for l, f, i, n, s in per], "summary": summary}, indent=1),
                          encoding="utf-8")


if __name__ == "__main__":
    main()
