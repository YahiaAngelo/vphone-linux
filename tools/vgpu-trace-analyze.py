#!/usr/bin/env python3
"""vgpu-trace-analyze.py TRACE: where a guest frame's time goes, from a REIMS_VGPU_TRACE timeline.

    python -B tools/vgpu-trace-analyze.py TRACE [--bench BENCH.json] [--from S] [--to S]
        [--gap-ms 100] [--frames 10] [--top 15] [--json OUT]

The trace (reims-vgpu-core/src/trace.rs) is one event per line, `<ns> <thread> <kind> <values...>`,
on metal2vulkan's host clock (`rt::host_time`; on Windows `Instant`, i.e. QPC, since first use);
`<ns> <n> thread <n> <name>` names a thread at its first event. Kinds and their values, from the
emitting sites:

  mmio <reg> <value>          guest doorbell on a vCPU thread: reg 2 FifoWritten (root FIFO),
                              8 WakeFifo (value = child FIFO), 0x88 DisplayDoorbell (device/mmio.rs)
  poke <fifo>                 fifo-control queue woke child FIFO <fifo> (device/fifos.rs)
  cmd <idx> <op> <sval> <nbar> <slot> <bval>
                              FIFO thread read a command (stamp index, opcode, stamp value, barrier
                              count, first barrier's slot and value) (fifo/thread.rs)
  bar <idx> <sval>            its barriers were met;  ran <idx> <op> <sval>: its handler returned
  stamp <slot> <value>        stamp value written for the guest;  irq: guest interrupt raised
  present <inflight>          guest present entered present_frame; presented: window frames in
                              flight were waited for (display/frame.rs)
  cbcommit <cb> <n> <queue>   command buffer commit begins (reims-vgpu-vulkan gpu/timing.rs);
  committed <cb>              commit returned
  cbdone <cb> <n> <commit> <kstart> <kend> <gstart> <gend>
                              at its completed handler; <n> pairs it with its cbcommit (the <cb>
                              addresses differ). By default reims-vgpu sets gpu_times_from_host:
                              gstart = kernel end (or the queue's previous end), gend = when the
                              runtime SAW completion, so "gpu*" spans include the waiter's latency.
                              With REIMS_VGPU_GPU_TIMESTAMPS=1 (uncalibrated on Windows) gend is
                              still completion-seen but gend - gstart is the GPU's own duration
  wc <16 counters>            metal2vulkan work counts (at most every 100 ms)
  sfdb <wr>                   IOSurface device ring doorbell on a vCPU thread (iosurface/regs.rs)
  sfcmd <cmd> <id> <status> <began>
                              an IOSurface ring command (1 Map, 2 Unmap, 3 Test) done and its
                              interrupt raised; <began> = its ring read (iosurface/ring.rs). Only
                              reims-vgpu builds from agent-GpuPath on emit these two.
  evset/evsig/evsched/evwait, tbuf, tobj, imp, impfree, deg: counted only

Reports, for the whole range or each warwin-bench window (--bench, aligned by wall clock):
frame cadence in 60 Hz vsync units; latency distributions along the chain (doorbell -> FIFO
pickup -> handler -> commit -> submit -> completion seen -> handler -> stamp -> irq -> next guest
doorbell); host-busy vs host-idle time per second and per frame (host-busy = some FIFO command,
doorbell pickup, command buffer or IOSurface ring command outstanding; host-idle = the guest owes
the next move: guest CPU,
guest scheduling or interrupt delivery); every gap over --gap-ms with what was outstanding in it;
time by kind.
"""
import argparse
import bisect
import collections
import json
import math
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True

SURFACE_CMDS = {1: "Map", 2: "Unmap", 3: "Test"}

OPCODES = {0: "Debug", 1: "DisplaySetSharedStatePage", 2: "DisplayAck", 4: "DisplayCursorGlyph",
           5: "DisplayCursorShow", 6: "DisplayTransaction2", 7: "DisplayTransaction3",
           8: "DisplaySwapMapping", 9: "DisplaySleepState", 10: "DisplaySetProperties",
           11: "DisplayCompositorParameters", 12: "DisplaySetGuestIccProfile", 30: "Nop",
           32: "DeleteTask", 34: "UnmapMemory", 37: "DeleteResource", 40: "DeleteObject",
           48: "DefineChildFifo", 49: "DeleteChildFifo", 51: "SetObjectList",
           52: "InvalidateResources", 53: "SynchronizeResources", 54: "DeleteIoSurfaceBacking2",
           55: "ExecIndirect2", 56: "DefineTask2", 57: "MapMemory2", 58: "GetDeviceInfo",
           59: "GetComputeInfo", 60: "ReplacePhysical", 61: "Delay",
           62: "SynchronizeAndDiscardResources", 63: "DiscardResources",
           64: "HeapTextureSizeAndAlign", 65: "DeleteSharedTextureBacking",
           66: "ResetRasterizationRateMap", 67: "ExecIndirect3", 68: "SetObjectAndPlacementList",
           69: "InfoIndirect"}
REGISTERS = {2: "FifoWritten", 8: "WakeFifo", 0x88: "DisplayDoorbell"}
WC_NAMES = ("timeline_waits", "command_pools_made", "live_tables_uploaded", "pipelines_pooled",
            "variant_pipelines_made", "host_step_sampler_sets_made", "ahead_render_passes_made",
            "storage_forms_taken", "addressable_buffers_made", "dispatch_pipelines_pooled",
            "creation_pipelines_made", "kept_backings_made", "gpu_pool_blocks_made",
            "gpu_pool_blocks_released", "gpu_pool_leases_peak", "draws")
WC_PEAK = {"gpu_pool_leases_peak"}
VSYNC_MS = 1000 / 60
MS = 1e6


# ------------------------------------------------------------------------------------- parsing

class Trace:
    """The events of interest, each list sorted by time (ns on the trace clock)."""

    def __init__(self):
        self.threads = {}
        self.counts = collections.Counter()
        self.first = None
        self.last = None
        self.mmio, self.poke, self.cmd, self.bar, self.ran = [], [], [], [], []
        self.stamp, self.irq, self.present, self.presented = [], [], [], []
        self.cbcommit, self.committed, self.cbdone, self.wc = [], [], [], []
        self.sfdb, self.sfcmd = [], []  # IOSurface ring doorbells and commands
        self.minor = []  # (t, kind) of counted-only kinds, for per-window counts

    def thread(self, n):
        return self.threads.get(n, f"#{n}")


def parse(path, lo=None, hi=None, margin=2.0):
    """Reads `path`, keeping events with lo - margin <= t - first <= hi + margin (seconds)."""
    tr = Trace()
    keep_lo = keep_hi = None
    with open(path, "rb") as f:
        for raw in f:
            parts = raw.split()
            if len(parts) < 3:
                continue
            try:
                t = int(parts[0])
                th = int(parts[1])
            except ValueError:
                continue
            kind = parts[2].decode("ascii", "replace")
            if kind == "thread":
                if len(parts) >= 5:
                    tr.threads[th] = parts[4].decode("utf-8", "replace")
                continue
            if tr.first is None:
                tr.first = t
                keep_lo = None if lo is None else t + int((lo - margin) * 1e9)
                keep_hi = None if hi is None else t + int((hi + margin) * 1e9)
            tr.last = t if tr.last is None or t > tr.last else tr.last
            tr.counts[kind] += 1
            if (keep_lo is not None and t < keep_lo) or (keep_hi is not None and t > keep_hi):
                continue
            try:
                if kind == "cbcommit":
                    tr.cbcommit.append((t, th, int(parts[3]), int(parts[4]),
                                        parts[5].decode("utf-8", "replace") if len(parts) > 5 else ""))
                    continue
                v = [int(x) for x in parts[3:]] if kind != "deg" else []
            except (ValueError, IndexError):
                continue
            if kind == "cmd" and len(v) >= 6:
                tr.cmd.append((t, th, *v[:6]))
            elif kind == "ran" and len(v) >= 3:
                tr.ran.append((t, th, *v[:3]))
            elif kind == "bar" and len(v) >= 2:
                tr.bar.append((t, th, *v[:2]))
            elif kind == "mmio" and len(v) >= 2:
                tr.mmio.append((t, th, v[0], v[1]))
            elif kind == "poke" and v:
                tr.poke.append((t, th, v[0]))
            elif kind == "stamp" and len(v) >= 2:
                tr.stamp.append((t, th, v[0], v[1]))
            elif kind == "irq":
                tr.irq.append((t, th))
            elif kind == "present":
                tr.present.append((t, th, v[0] if v else 0))
            elif kind == "presented":
                tr.presented.append((t, th))
            elif kind == "committed" and v:
                tr.committed.append((t, th, v[0]))
            elif kind == "cbdone" and len(v) >= 7:
                tr.cbdone.append((t, th, *v[:7]))
            elif kind == "wc" and len(v) >= len(WC_NAMES):
                tr.wc.append((t, tuple(v[:len(WC_NAMES)])))
            elif kind == "sfdb" and v:
                tr.sfdb.append((t, th, v[0]))
            elif kind == "sfcmd" and len(v) >= 4:
                tr.sfcmd.append((t, th, *v[:4]))
            else:
                tr.minor.append((t, kind))
    for name in ("mmio", "poke", "cmd", "bar", "ran", "stamp", "irq", "present", "presented",
                 "cbcommit", "committed", "cbdone", "wc", "minor", "sfdb", "sfcmd"):
        getattr(tr, name).sort(key=lambda e: e[0])
    return tr


# ------------------------------------------------------------------------------------- helpers

def pct(values, p):
    if not values:
        return float("nan")
    s = sorted(values)
    k = (len(s) - 1) * p / 100
    f = math.floor(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)


def dist(values):
    """Distribution of `values` (ns) in ms."""
    ms = [v / MS for v in values]
    if not ms:
        return {"n": 0}
    return {"n": len(ms), "mean": round(sum(ms) / len(ms), 3), "p50": round(pct(ms, 50), 3),
            "p90": round(pct(ms, 90), 3), "p99": round(pct(ms, 99), 3), "max": round(max(ms), 3),
            "sum_ms": round(sum(ms), 1)}


def fmt_dist(d):
    if not d.get("n"):
        return "n=0"
    return (f"n={d['n']:<6} mean {d['mean']:8.3f}  p50 {d['p50']:8.3f}  p90 {d['p90']:8.3f}  "
            f"p99 {d['p99']:8.3f}  max {d['max']:9.3f} ms")


def union(intervals):
    """Merged, sorted (start, end) intervals."""
    out = []
    for s, e in sorted(i for i in intervals if i[1] > i[0]):
        if out and s <= out[-1][1]:
            if e > out[-1][1]:
                out[-1][1] = e
        else:
            out.append([s, e])
    return out


class Coverage:
    """Merged intervals with fast covered-length queries over [a, b]."""

    def __init__(self, intervals):
        self.iv = union(intervals)
        self.starts = [s for s, _ in self.iv]
        self.cum = [0]
        for s, e in self.iv:
            self.cum.append(self.cum[-1] + e - s)

    def covered(self, a, b):
        if b <= a or not self.iv:
            return 0
        i = max(bisect.bisect_right(self.starts, a) - 1, 0)
        total = 0
        while i < len(self.iv) and self.iv[i][0] < b:
            s, e = self.iv[i]
            total += max(0, min(e, b) - max(s, a))
            i += 1
        return total

    def longest_gap(self, a, b):
        """Longest stretch of [a, b] not covered."""
        if b <= a:
            return 0
        i = max(bisect.bisect_right(self.starts, a) - 1, 0)
        cur, best = a, 0
        while i < len(self.iv) and self.iv[i][0] < b:
            s, e = self.iv[i]
            if e > cur:
                best = max(best, min(s, b) - cur)
                cur = max(cur, e)
            i += 1
        return max(best, b - cur)


def between(events, a, b):
    """The events with a <= t < b (events sorted by t)."""
    lo = bisect.bisect_left(events, (a,))
    hi = bisect.bisect_left(events, (b,))
    return events[lo:hi]


# ------------------------------------------------------------------------------------- model

class Model:
    """Derived spans over the parsed trace."""

    def __init__(self, tr):
        self.tr = tr
        # cbcommit's <cb> is the committed object's address and cbdone's the handler argument's,
        # which differ: the commit number <n> (a process-wide count) pairs them. An unlabelled
        # queue is named by its committing thread.
        self.labels = {}
        for t, th, cb, n, label in tr.cbcommit:
            self.labels[n] = (label or f"[{tr.thread(th)}]", t, th)
        self.cbs = []  # (commit, kstart, kend, gstart, gend, handler, label, commit_thread, done_thread)
        for t, th, cb, n, commit, ks, ke, gs, ge in tr.cbdone:
            label, ct, cth = self.labels.get(n, ("?", commit or t, None))
            commit = commit or ct
            self.cbs.append((commit, ks, ke, gs, ge, t, label, cth, th))
        self.cbs.sort()
        self.fifo_cmds = self._pair_fifo()
        self.fifo_of_poke, self.pickups = self._pickups()
        self.present_waits = self._pair_present()
        # The IOSurface device's ring (sfdb, sfcmd): each command (began, done, command), and the
        # spans the guest waits on it: from a doorbell to the first command read after it, and
        # each command's read to its interrupt.
        self.surface_cmds = [(began or t, t, cmd) for t, th, cmd, mid, status, began in tr.sfcmd]
        self.surface_spans = [(b, d) for b, d, _ in self.surface_cmds]
        starts = sorted(b for b, _, _ in self.surface_cmds)
        for t, th, value in tr.sfdb:
            i = bisect.bisect_left(starts, t)
            if i < len(starts) and starts[i] - t < 1e9:
                self.surface_spans.append((t, starts[i]))

    def _pair_fifo(self):
        """Each FIFO command: (cmd_t, bar_t or None, ran_t, idx, op, sval, nbar, slot, bval, thread)."""
        by_thread = collections.defaultdict(list)
        for e in self.tr.cmd:
            by_thread[e[1]].append(("c", e))
        for e in self.tr.bar:
            by_thread[e[1]].append(("b", e))
        for e in self.tr.ran:
            by_thread[e[1]].append(("r", e))
        out = []
        for th, evs in by_thread.items():
            evs.sort(key=lambda x: x[1][0])
            open_cmd = bar_t = None
            for k, e in evs:
                if k == "c":
                    open_cmd, bar_t = e, None
                elif k == "b" and open_cmd and e[3] == open_cmd[4]:
                    bar_t = e[0]
                elif k == "r" and open_cmd and e[4] == open_cmd[4]:
                    t, _, idx, op, sval, nbar, slot, bval = open_cmd
                    out.append((t, bar_t, e[0], idx, op, sval, nbar, slot, bval, th))
                    open_cmd = bar_t = None
        out.sort()
        return out

    def _pickups(self):
        """Doorbell -> first command read on the FIFO it rang: learns poke fifo -> stamp index
        and root FIFO's stamp index from which index's command follows first, most often."""
        cmds = self.tr.cmd
        follow = collections.defaultdict(collections.Counter)
        for t, _, fifo in self.tr.poke:
            i = bisect.bisect_left(cmds, (t,))
            if i < len(cmds):
                follow[("poke", fifo)][cmds[i][2]] += 1
        for t, _, reg, _ in self.tr.mmio:
            if reg == 2:
                i = bisect.bisect_left(cmds, (t,))
                if i < len(cmds):
                    follow[("root", 0)][cmds[i][2]] += 1
        mapping = {k: c.most_common(1)[0][0] for k, c in follow.items() if c}
        by_idx = collections.defaultdict(list)
        for e in cmds:
            by_idx[e[2]].append(e)
        # each kind: (doorbell time, pickup time). A poke to a FIFO thread that is still running a
        # command (often waiting on its barrier) is picked up when that command ends: only a poke
        # to an idle FIFO measures the thread's wake.
        pickups = {"wake->poke": [], "poke->cmd idle": [], "poke->cmd busy": [],
                   "root-doorbell->cmd": []}
        running = collections.defaultdict(list)
        for t, bar_t, ran_t, idx, *_ in self.fifo_cmds:
            running[idx].append((t, ran_t))
        starts = {idx: [s for s, _ in v] for idx, v in running.items()}
        pokes = self.tr.poke
        for t, _, reg, val in self.tr.mmio:
            if reg == 8:
                i = bisect.bisect_left(pokes, (t,))
                while i < len(pokes) and pokes[i][2] != val and pokes[i][0] - t < 50 * MS:
                    i += 1
                if i < len(pokes) and pokes[i][2] == val and pokes[i][0] - t < 50 * MS:
                    pickups["wake->poke"].append((t, pokes[i][0]))
            elif reg == 2 and ("root", 0) in mapping:
                lst = by_idx[mapping[("root", 0)]]
                i = bisect.bisect_left(lst, (t,))
                if i < len(lst) and lst[i][0] - t < 200 * MS:
                    pickups["root-doorbell->cmd"].append((t, lst[i][0]))
        for t, _, fifo in pokes:
            idx = mapping.get(("poke", fifo))
            if idx is None:
                continue
            lst = by_idx[idx]
            i = bisect.bisect_left(lst, (t,))
            if i < len(lst) and lst[i][0] - t < 200 * MS:
                j = bisect.bisect_right(starts.get(idx, []), t) - 1
                busy = j >= 0 and running[idx][j][1] > t
                pickups["poke->cmd busy" if busy else "poke->cmd idle"].append((t, lst[i][0]))
        self.pickup_spans = [s for v in pickups.values() for s in v]
        return mapping, pickups

    def _pair_present(self):
        out = []
        pd = self.tr.presented
        for t, th, inflight in self.tr.present:
            i = bisect.bisect_left(pd, (t,))
            while i < len(pd) and pd[i][1] != th:
                i += 1
            if i < len(pd):
                out.append((t, pd[i][0], inflight))
        return out

    def barrier_on_guest(self):
        """{(cmd time, thread): whether the command's first barrier waited for a command the guest
        had not yet written when the wait began}: the latest command pushing that (index, value)
        before the barrier was met was read after the wait began. Cached."""
        if getattr(self, "_guest_waits", None) is not None:
            return self._guest_waits
        by_key = collections.defaultdict(list)
        for e in self.tr.cmd:
            by_key[(e[2], e[4])].append(e[0])
        out = {}
        for c in self.fifo_cmds:
            t, bar_t, ran_t, idx, op, sval, nbar, slot, bval, th = c
            if not nbar or bar_t is None:
                continue
            times = by_key.get((slot, bval), [])
            i = bisect.bisect_right(times, bar_t) - 1
            out[(t, th)] = i >= 0 and times[i] > t
        self._guest_waits = out
        return out

    def host_busy(self):
        """Coverage of time with host work outstanding. Cached."""
        if getattr(self, "_busy", None) is None:
            guest_waits = self.barrier_on_guest()
            iv = list(self.pickup_spans)
            for t, bar_t, ran_t, idx, op, sval, nbar, slot, bval, th in self.fifo_cmds:
                if bar_t is not None and guest_waits.get((t, th)):
                    iv.append((bar_t, ran_t))
                else:
                    iv.append((t, ran_t))
            for commit, ks, ke, gs, ge, h, label, cth, dth in self.cbs:
                iv.append((commit, h))
            # the IOSurface device's ring: doorbell -> pickup -> each command's interrupt
            iv.extend(self.surface_spans)
            self._busy = Coverage(iv)
        return self._busy

    def gpu_busy(self):
        """Coverage of submit-end -> completion-seen spans. Cached."""
        if getattr(self, "_gpu", None) is None:
            self._gpu = Coverage([(ke or gs, ge) for _, _, ke, gs, ge, *_ in self.cbs if ge])
        return self._gpu

    def cbs_committed(self, a, b):
        """Command buffers committed in [a, b)."""
        if getattr(self, "_commits", None) is None:
            self._commits = [c[0] for c in self.cbs]
        return self.cbs[bisect.bisect_left(self._commits, a):bisect.bisect_left(self._commits, b)]

    def cbs_done(self, a, b):
        """Command buffers whose handler ran in [a, b)."""
        if getattr(self, "_done", None) is None:
            self._done = sorted(self.cbs, key=lambda c: c[5])
            self._done_t = [c[5] for c in self._done]
        return self._done[bisect.bisect_left(self._done_t, a):bisect.bisect_left(self._done_t, b)]


# ------------------------------------------------------------------------------------- reports

def cb_latencies(cbs):
    rows = collections.defaultdict(list)
    for commit, ks, ke, gs, ge, h, label, cth, dth in cbs:
        if ks and commit:
            rows["commit->kernel start (scheduler pickup)"].append(ks - commit)
        if ke and ks:
            rows["kernel start->end (submission)"].append(ke - ks)
        if gs and ke:
            rows["kernel end->gpu start (queue behind previous)"].append(max(gs - ke, 0))
        if ge and gs:
            rows["gpu start->end* (GPU + waiter saw it)"].append(ge - gs)
        if h and ge:
            rows["gpu end*->handler (handler wake)"].append(max(h - ge, 0))
        if h and commit:
            rows["commit->handler (total)"].append(h - commit)
    return {k: dist(v) for k, v in rows.items()}


def chain(model, a, b):
    """Latency distributions along the chain inside [a, b)."""
    tr = model.tr
    out = {}
    inside = lambda t: a <= t < b
    names = {"wake->poke": "mmio WakeFifo->poke (fifo-control queue hop)",
             "poke->cmd idle": "poke->cmd read, FIFO idle (FIFO thread wake)",
             "poke->cmd busy": "poke->cmd read, FIFO still running a command",
             "root-doorbell->cmd": "mmio FifoWritten->cmd read (root FIFO)"}
    for k, label in names.items():
        out[label] = dist([e - s for s, e in model.pickups[k] if inside(s)])
    # FIFO commands
    guest_waits = model.barrier_on_guest()
    bw_host, bw_guest, handler = [], [], collections.defaultdict(list)
    for t, bar_t, ran_t, idx, op, sval, nbar, slot, bval, th in model.fifo_cmds:
        if not inside(t):
            continue
        if bar_t is not None:
            (bw_guest if guest_waits.get((t, th)) else bw_host).append(bar_t - t)
        handler[OPCODES.get(op, str(op))].append(ran_t - (bar_t or t))
    out["cmd->bar: barrier wait on host work"] = dist(bw_host)
    out["cmd->bar: barrier wait on a later guest command"] = dist(bw_guest)
    out["present->presented (window frames in flight)"] = dist(
        [p2 - p1 for p1, p2, _ in model.present_waits if inside(p1)])
    # command buffers
    cbs = model.cbs_committed(a, b)
    out.update(cb_latencies(cbs))
    # stamps and irqs
    by_thread_done = collections.defaultdict(list)
    for c in model.cbs:
        by_thread_done[c[8]].append(c[5])
    for v in by_thread_done.values():
        v.sort()
    h2s = []
    for t, th, slot, val in tr.stamp:
        if not inside(t):
            continue
        lst = by_thread_done.get(th)
        if lst:
            i = bisect.bisect_right(lst, t) - 1
            if i >= 0 and t - lst[i] < 20 * MS:
                h2s.append(t - lst[i])
    out["handler->stamp (same thread, <20 ms)"] = dist(h2s)
    guest_mmio = tr.mmio
    react = []
    for t, th in tr.irq:
        if not inside(t):
            continue
        i = bisect.bisect_right(guest_mmio, (t, float("inf")))
        if i < len(guest_mmio) and guest_mmio[i][0] - t < 1000 * MS:
            react.append(guest_mmio[i][0] - t)
    out["irq->next guest doorbell (QEMU delivery + guest work, loose)"] = dist(react)
    return out, handler


def frames_report(model, busy, gpu, a, b, gap_ms):
    """Present intervals in [a, b): cadence, per-frame host-busy split, gaps."""
    pres = [p for p in model.tr.present if a <= p[0] < b]
    frames = []
    for (t0, th0, _), (t1, th1, inflight) in zip(pres, pres[1:]):
        dt = t1 - t0
        cbs = model.cbs_committed(t0, t1)
        frames.append({"t": t1, "dt_ms": dt / MS, "busy_ms": busy.covered(t0, t1) / MS,
                       "gpu_ms": gpu.covered(t0, t1) / MS,
                       "idle_longest_ms": busy.longest_gap(t0, t1) / MS, "cbs": len(cbs)})
    vs = collections.Counter()
    for f in frames:
        vs[min(int(round(f["dt_ms"] / VSYNC_MS)), 6)] += 1
    return frames, vs


def per_second(model, busy, gpu, a, b):
    rows = []
    tr = model.tr
    s = a
    while s < b:
        e = min(s + int(1e9), b)
        pres = between(tr.present, s, e)
        gaps = [p2[0] - p1[0] for p1, p2 in zip(pres, pres[1:])]
        cbs = model.cbs_done(s, e)
        rows.append({"t_s": round((s - tr.first) / 1e9, 1), "frames": len(pres),
                     "max_gap_ms": round(max(gaps) / MS, 1) if gaps else None,
                     "cbs_done": len(cbs),
                     "commit_done_ms_mean": round(sum(c[5] - c[0] for c in cbs) / len(cbs) / MS, 2) if cbs else None,
                     "host_busy_ms": round(busy.covered(s, e) / MS), "gpu_busy_ms": round(gpu.covered(s, e) / MS),
                     "irq": len(between(tr.irq, s, e)), "mmio": len(between(tr.mmio, s, e)),
                     "cmds": len(between(tr.cmd, s, e))})
        s = e
    return rows


def gap_detail(model, a, b, guest_waits):
    """What host work was outstanding in [a, b): by queue, by opcode, barrier waits, wc deltas."""
    tr = model.tr
    byq = collections.Counter()
    for commit, ks, ke, gs, ge, h, label, cth, dth in model.cbs:
        o = max(0, min(h, b) - max(commit, a))
        if o:
            byq[label] += o
    byop = collections.Counter()
    for t, bar_t, ran_t, idx, op, sval, nbar, slot, bval, th in model.fifo_cmds:
        name = OPCODES.get(op, str(op))
        if bar_t is not None:
            w = max(0, min(bar_t, b) - max(t, a))
            if w:
                byop[f"barrier wait ({'guest' if guest_waits.get((t, th)) else 'host'}) {name}"] += w
        h0 = bar_t or t
        w = max(0, min(ran_t, b) - max(h0, a))
        if w:
            byop[f"handler {name}"] += w
    for began, done, cmd in model.surface_cmds:
        w = max(0, min(done, b) - max(began, a))
        if w:
            byop[f"iosurface ring {SURFACE_CMDS.get(cmd, cmd)}"] += w
    wc0 = bisect.bisect_left(tr.wc, (a,)) - 1
    wc1 = bisect.bisect_left(tr.wc, (b,))
    deltas = {}
    if 0 <= wc0 and wc1 < len(tr.wc):
        v0, v1 = tr.wc[wc0][1], tr.wc[wc1][1]
        deltas = {n: v1[i] - v0[i] for i, n in enumerate(WC_NAMES) if n not in WC_PEAK and v1[i] != v0[i]}
    return byq, byop, deltas


def time_by_kind(model, a, b, guest_waits):
    byq = collections.Counter()
    nq = collections.Counter()
    for began, done, cmd in model.surface_cmds:
        if a <= began < b:
            k = f"iosurface ring {SURFACE_CMDS.get(cmd, cmd)}"
            byq[k] += done - began
            nq[k] += 1
    for commit, ks, ke, gs, ge, h, label, cth, dth in model.cbs:
        if a <= commit < b:
            byq[f"cb {label} commit->handler"] += h - commit
            nq[f"cb {label} commit->handler"] += 1
            if ge and gs:
                byq[f"cb {label} gpu*"] += ge - gs
                nq[f"cb {label} gpu*"] += 1
    for t, bar_t, ran_t, idx, op, sval, nbar, slot, bval, th in model.fifo_cmds:
        if not (a <= t < b):
            continue
        name = OPCODES.get(op, str(op))
        if bar_t is not None:
            k = f"fifo barrier wait ({'guest' if guest_waits.get((t, th)) else 'host'}) {name}"
            byq[k] += bar_t - t
            nq[k] += 1
        k = f"fifo handler {name}"
        byq[k] += ran_t - (bar_t or t)
        nq[k] += 1
    for p1, p2, _ in model.present_waits:
        if a <= p1 < b:
            byq["present wait for window frames"] += p2 - p1
            nq["present wait for window frames"] += 1
    return byq, nq


# ------------------------------------------------------------------------------------- bench

def bench_windows(path, tr, trace_path):
    """[(name, a_ns, b_ns, stats_lines)] from a warwin-bench JSON, on the trace clock."""
    j = json.loads(Path(path).read_text())
    st = os.stat(trace_path)
    birth = getattr(st, "st_birthtime", None) or st.st_ctime
    wins = []
    for r_i, run in enumerate(j.get("runs", [])):
        for name, w in run.get("windows", {}).items():
            if "start_unix" in w:
                wins.append((f"run{r_i + 1}.{name}", w["start_unix"], w["end_unix"], w.get("stats_lines", [])))
    if not wins:
        sys.exit(f"{path}: no window has start_unix/end_unix (warwin-bench before 2026-11-26)")
    # first-event anchor: the file is created at the first event
    anchor = birth

    def score(off):
        err = n = 0
        for _, s, e, lines in wins:
            for ln in lines:
                w_end = s + ln["t"] + off
                c = len(between(tr.present, tr.first + int((w_end - 1 - anchor) * 1e9),
                                tr.first + int((w_end - anchor) * 1e9)))
                err += abs(c - (ln.get("guest_fps") or 0))
                n += 1
        return err / max(n, 1)

    best = min((score(o / 20), o / 20) for o in range(-200, 201))
    off = best[1]
    out = [(name, tr.first + int((s + off - anchor) * 1e9), tr.first + int((e + off - anchor) * 1e9), lines)
           for name, s, e, lines in wins]
    return out, {"birth_unix": round(birth, 3), "offset_s": off, "mean_abs_fps_error": round(best[0], 2)}


# ------------------------------------------------------------------------------------- main

def analyze(model, name, a, b, args, out):
    tr = model.tr
    busy = model.host_busy()
    gpu = model.gpu_busy()
    guest_waits = model.barrier_on_guest()
    span = (b - a) / 1e9
    print(f"\n=== {name}: {round((a - tr.first) / 1e9, 2)}..{round((b - tr.first) / 1e9, 2)} s "
          f"({span:.2f} s) ===")
    frames, vs = frames_report(model, busy, gpu, a, b, args.gap_ms)
    npres = len(between(tr.present, a, b))
    ncb = len(model.cbs_committed(a, b))
    hb = busy.covered(a, b) / MS
    gb = gpu.covered(a, b) / MS
    print(f"presents {npres} ({npres / span:.1f}/s); command buffers {ncb} "
          f"({ncb / max(npres, 1):.1f} per present); host busy {hb:.0f} ms ({100 * hb / (span * 1000):.0f}%), "
          f"host idle {span * 1000 - hb:.0f} ms; gpu* busy {gb:.0f} ms")
    if frames:
        dts = [f["dt_ms"] for f in frames]
        print(f"present interval ms: p50 {pct(dts, 50):.1f}  p90 {pct(dts, 90):.1f}  max {max(dts):.1f}; "
              f"in 60 Hz vsyncs: " + "  ".join(f"{k if k < 6 else '6+'}:{vs[k]}" for k in sorted(vs)))
        fb = sum(f["busy_ms"] for f in frames)
        ft = sum(dts)
        print(f"per frame: host busy {fb / len(frames):.1f} ms of {ft / len(frames):.1f} ms "
              f"({100 * fb / ft:.0f}%), longest host-idle stretch p50 "
              f"{pct([f['idle_longest_ms'] for f in frames], 50):.1f} ms, gpu* {sum(f['gpu_ms'] for f in frames) / len(frames):.1f} ms")
    lat, handler = chain(model, a, b)
    print("latency chain:")
    for k, d in lat.items():
        print(f"  {k:<62} {fmt_dist(d)}")
    print("FIFO handler time by opcode (after barriers):")
    for k, v in sorted(handler.items(), key=lambda kv: -sum(kv[1]))[:args.top]:
        print(f"  {k:<62} {fmt_dist(dist(v))}")
    byq, nq = time_by_kind(model, a, b, guest_waits)
    print("time by kind (sum, overlapping):")
    for k, v in byq.most_common(args.top):
        print(f"  {k:<62} {v / MS:10.1f} ms  n={nq[k]}")
    secs = per_second(model, busy, gpu, a, b)
    print("per second: t_s frames max_gap_ms cbs_done commit->done_ms host_busy_ms gpu*_ms irq mmio cmds")
    for r in secs[:args.max_rows]:
        print(f"  {r['t_s']:7.1f} {r['frames']:4} {r['max_gap_ms'] if r['max_gap_ms'] is not None else '-':>8} "
              f"{r['cbs_done']:5} {r['commit_done_ms_mean'] if r['commit_done_ms_mean'] is not None else '-':>7} "
              f"{r['host_busy_ms']:6} {r['gpu_busy_ms']:6} {r['irq']:5} {r['mmio']:5} {r['cmds']:5}")
    gaps = [f for f in frames if f["dt_ms"] >= args.gap_ms]
    gaps.sort(key=lambda f: -f["dt_ms"])
    gap_rows = []
    if gaps:
        print(f"gaps >= {args.gap_ms} ms between presents ({len(gaps)}; longest first):")
    for f in gaps[:args.frames]:
        t1 = f["t"]
        t0 = t1 - int(f["dt_ms"] * MS)
        byq, byop, deltas = gap_detail(model, t0, t1, guest_waits)
        print(f"  at {(t0 - tr.first) / 1e9:9.3f} s: {f['dt_ms']:7.1f} ms, host busy {f['busy_ms']:.1f} ms, "
              f"idle {f['dt_ms'] - f['busy_ms']:.1f} ms (longest {f['idle_longest_ms']:.1f}), "
              f"cbs committed {f['cbs']}")
        for k, v in (byq + byop).most_common(5):
            print(f"      {v / MS:8.1f} ms  {k}")
        if deltas:
            print("      work counts: " + ", ".join(f"{k} +{v}" for k, v in deltas.items()))
        gap_rows.append({**f, "outstanding": {k: round(v / MS, 1) for k, v in (byq + byop).most_common(8)},
                         "work_counts": deltas})
    out[name] = {"start_s": round((a - tr.first) / 1e9, 3), "seconds": round(span, 3), "presents": npres,
                 "command_buffers": ncb, "host_busy_ms": round(hb), "gpu_busy_ms": round(gb),
                 "vsync_buckets": dict(vs), "latency": lat,
                 "fifo_handler": {k: dist(v) for k, v in handler.items()},
                 "time_by_kind_ms": {k: round(v / MS, 1) for k, v in byq.most_common()},
                 "per_second": secs, "gaps": gap_rows}


def selftest():
    """A synthetic trace through every path: one FIFO, frames every 33 ms."""
    import tempfile
    lines = ["0 1 thread 1 reims-vgpu.fifo", "0 2 thread 2 metal2vulkan-queue-wait-0",
             "0 3 thread 3 unnamed", "0 4 thread 4 reims-vgpu.fifo-control"]
    t = 1_000_000
    for i in range(60):
        f = t + i * 33_000_000
        lines += [f"{f} 3 mmio 8 1", f"{f + 200_000} 4 poke 1",
                  f"{f + 400_000} 1 cmd 1 67 {i + 1} 0 0 0",
                  f"{f + 500_000} 1 cbcommit {1000 + i} {i + 1} reims-vgpu.exec",
                  f"{f + 600_000} 1 committed {1000 + i}",
                  f"{f + 700_000} 1 ran 1 67 {i + 1}",
                  f"{f + 5_000_000} 2 cbdone {1000 + i} {i + 1} {f + 500_000} {f + 900_000} {f + 1_200_000} "
                  f"{f + 1_200_000} {f + 4_500_000}",
                  f"{f + 5_100_000} 2 stamp 1 {i + 1}", f"{f + 5_100_000} 2 irq",
                  f"{f + 9_000_000} 1 cmd 1 7 {1000 + i} 1 1 {i + 1}",
                  f"{f + 9_100_000} 1 bar 1 {1000 + i}", f"{f + 9_200_000} 1 present 1",
                  f"{f + 10_000_000} 1 presented", f"{f + 10_100_000} 1 ran 1 7 {1000 + i}"]
        if i % 3 == 0:
            lines.append(f"{f + 5_000_000} 2 wc " + " ".join(str(i * k) for k in range(16)))
    with tempfile.NamedTemporaryFile("w", suffix=".trace", delete=False) as fh:
        fh.write("\n".join(lines) + "\n")
        p = fh.name
    try:
        tr = parse(p)
        m = Model(tr)
        assert len(m.cbs) == 60 and len(m.fifo_cmds) == 120, (len(m.cbs), len(m.fifo_cmds))
        assert m.fifo_of_poke[("poke", 1)] == 1
        args = argparse.Namespace(gap_ms=30, frames=3, top=5, max_rows=5)
        out = {}
        analyze(m, "selftest", tr.first, tr.last + 1, args, out)
        lat = out["selftest"]["latency"]
        assert abs(lat["poke->cmd read, FIFO idle (FIFO thread wake)"]["p50"] - 0.2) < 1e-6
        assert abs(lat["commit->kernel start (scheduler pickup)"]["p50"] - 0.4) < 1e-6
        assert abs(lat["present->presented (window frames in flight)"]["p50"] - 0.8) < 1e-6
        print("\nselftest ok")
    finally:
        os.unlink(p)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("trace", nargs="?", type=Path)
    ap.add_argument("--bench", type=Path, help="warwin-bench JSON: analyze each window it measured")
    ap.add_argument("--from", dest="lo", type=float, help="seconds after the trace's first event")
    ap.add_argument("--to", dest="hi", type=float)
    ap.add_argument("--gap-ms", type=float, default=100, help="present gaps to detail (default 100)")
    ap.add_argument("--frames", type=int, default=10, help="gaps to detail per window")
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--max-rows", type=int, default=120, help="per-second rows per window")
    ap.add_argument("--json", type=Path, help="write the full results here")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.trace:
        ap.error("TRACE is required")
    lo, hi = a.lo, a.hi
    tr = parse(a.trace, lo, hi) if (lo is not None or hi is not None) else parse(a.trace)
    if tr.first is None:
        sys.exit(f"{a.trace}: no events")
    print(f"{a.trace}: {(tr.last - tr.first) / 1e9:.1f} s of events, {sum(tr.counts.values())} lines")
    print("kinds: " + ", ".join(f"{k} {v}" for k, v in tr.counts.most_common()))
    names = collections.Counter()
    for n, nm in tr.threads.items():
        names[nm.split("-")[0] if nm.startswith("metal2vulkan-queue-wait") else nm] += 1
    print("threads: " + ", ".join(f"{k} x{v}" for k, v in names.most_common()))
    model = Model(tr)
    print("FIFO pickup mapping (doorbell -> stamp index): "
          + ", ".join(f"{k[0]} {k[1]}->{v}" for k, v in sorted(model.fifo_of_poke.items())))
    out = {"trace": str(a.trace), "kinds": dict(tr.counts), "threads": tr.threads}
    if a.bench:
        wins, align = bench_windows(a.bench, tr, a.trace)
        print(f"bench alignment: {align}")
        out["alignment"] = align
        for name, s, e, _ in wins:
            analyze(model, name, s, e, a, out)
    else:
        s = tr.first + int((lo or 0) * 1e9)
        e = tr.first + int(hi * 1e9) if hi is not None else tr.last + 1
        analyze(model, "range", s, e, a, out)
    if a.json:
        a.json.write_text(json.dumps(out, indent=1, default=str))
        print(f"\nwrote {a.json}")


if __name__ == "__main__":
    main()
