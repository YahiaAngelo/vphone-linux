"""vphone save, resume and saves: a running phone's whole state on disk, and back.

A saved state is VM/saves/NAME: 'state.zst' (QEMU's: memory, CPUs, devices), instant copies of the
disks as they were at that moment, and 'how.json', the command line and environment that made it.
QEMU gives the graphics back to the phone's memory first (qemu hw/display/apple-gfx-mmio.c), so the
state does not depend on the GPU's.
"""
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time

import vphone_dev as dev
from vphone_debug import Monitor
from vphone_guest import Guest, GuestError, running_vms

RUN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run-vphone.sh")
# What run-vphone.sh and QEMU read from the environment; the rest of it is this session's own.
ENV = re.compile(r"(VPHONE_|VSOCK|GFX|REIMS_VGPU_CENSUS|QEMU|VK_|LP_|SO_VM_)|^(SMP|MEM|CID|ACCEL|TB_SIZE|WINDOW|TOOLBAR)$")
STATE = "state.zst"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def read_proc(pid, what):
    with open(f"/proc/{pid}/{what}", "rb") as f:
        return [x for x in f.read().decode(errors="surrogateescape").split("\0") if x]


def comparable(argv):
    """ARGV without what differs between two starts of the same machine."""
    out, skip = [], False
    for a in argv[1:]:
        if skip or a in ("-qmp", "-incoming"):
            skip = not skip
            continue
        out.append(a)
    return out


def saves_dir(vm, name=None):
    if name is not None and not NAME.fullmatch(name):
        raise GuestError("a name is letters, digits, '.', '_' and '-'")
    return os.path.join(vm, "saves", name) if name else os.path.join(vm, "saves")


def pick(name):
    vms = running_vms()
    if name:
        want = dev.vm_path(name)
        vms = [v for v in vms if os.path.realpath(v["vm"]) == want]
    if len(vms) != 1:
        raise GuestError("no running VM" if not vms else "several VMs run: pass --vm NAME")
    return vms[0]


def wait_state(monitor, seconds):
    end = time.time() + seconds
    while time.time() < end:
        r = monitor.call("query-migrate")
        if r.get("status") == "completed":
            return r
        if r.get("status") in ("failed", "cancelled"):
            raise GuestError(f"QEMU: {r.get('error-desc', r['status'])}")
        time.sleep(0.2)
    raise GuestError(f"QEMU did not finish in {seconds} s")


def room_in_memory(size):
    """A new directory in memory with SIZE bytes to spare, or None."""
    try:
        free = os.statvfs("/dev/shm")
        if free.f_bavail * free.f_frsize < size or available_memory() < size + (2 << 30):
            return None
        return tempfile.mkdtemp(prefix="vphone-save-", dir="/dev/shm")
    except OSError:
        return None


def available_memory():
    with open("/proc/meminfo") as f:
        return next(int(line.split()[1]) << 10 for line in f if line.startswith("MemAvailable:"))


def memory_of(argv):
    """The bytes of memory of the machine ARGV starts."""
    m = re.fullmatch(r"(\d+)([MG]?)", argv[argv.index("-m") + 1].split(",")[0])
    if not m:
        raise GuestError("cannot tell how much memory this VM has")
    return int(m[1]) << {"G": 30, "M": 20, "": 20}[m[2]]


@contextlib.contextmanager
def stop_signals_raise():
    """SIGTERM and SIGHUP end this command as Ctrl-C does, so the phone never stays paused."""
    def handler(number, frame):
        raise KeyboardInterrupt
    old = [(n, signal.signal(n, handler)) for n in (signal.SIGTERM, signal.SIGHUP)]
    try:
        yield
    finally:
        for n, h in old:
            signal.signal(n, h)


def cmd_save(args):
    v = pick(args.vm)
    vm, final = os.path.realpath(v["vm"]), saves_dir(os.path.realpath(v["vm"]), args.name)
    if os.path.lexists(final) and not args.replace:
        raise GuestError(f"{args.name} exists: pass --replace, or another name")
    argv = read_proc(v["pid"], "cmdline")
    if "tcg" not in " ".join(argv[:8]):
        raise GuestError("saving works on x86 PCs only for now (ACCEL=tcg)")
    env = dict(e.split("=", 1) for e in read_proc(v["pid"], "environ") if "=" in e)
    if not shutil.which("zstd"):
        raise GuestError("zstd is missing: install it with your package manager")
    monitor = Monitor(v["pid"])
    part = final + ".part"
    shutil.rmtree(part, ignore_errors=True)
    os.makedirs(part, mode=0o700)       # it holds the phone's memory
    started = time.time()
    was_running = monitor.call("query-status")["running"]
    # Compressed, the state is a fraction of the phone's memory. Into memory first, where there is
    # room: the phone then waits for the compression and not for the disk.
    memory = room_in_memory(memory_of(argv) // 2)
    state = os.path.join(memory or part, STATE)
    with stop_signals_raise():
        try:
            try:
                monitor.call("stop")
                monitor.call("migrate-set-capabilities",
                             capabilities=[{"capability": "mapped-ram", "state": False}])
                monitor.call("migrate-set-parameters", **{"max-bandwidth": 1 << 40})
                monitor.call("migrate", uri=f"exec:umask 077; exec zstd -q -T0 -1 -o {shlex.quote(state)}")
                wait_state(monitor, args.timeout)
                for name in dev.MUTABLE:
                    if os.path.exists(os.path.join(vm, name)):
                        dev.cow_copy(os.path.join(vm, name), os.path.join(part, name), args.full)
            except BaseException:
                monitor.call("migrate_cancel")
                raise
            finally:
                if was_running and not args.stop:
                    monitor.call("cont")
            paused = time.time() - started
            subprocess.run(["zstd", "-q", "-t", state], check=True)     # whole, before it is relied on
            if memory:
                dev.note(f"the phone runs again after {paused:.0f} s; writing the state to the disk")
                shutil.copyfile(state, os.path.join(part, STATE))
                os.chmod(os.path.join(part, STATE), 0o600)
            with open(os.path.join(part, "how.json"), "w") as f:
                json.dump({"argv": argv, "env": {k: x for k, x in env.items() if ENV.search(k) and k != "VPHONE_TB_WARM"},
                           "saved": time.strftime("%Y-%m-%d %H:%M:%S")}, f, indent=1)
            shutil.rmtree(final, ignore_errors=True)
            os.rename(part, final)
        except BaseException:
            shutil.rmtree(part, ignore_errors=True)
            raise
        finally:
            if memory:
                shutil.rmtree(memory, ignore_errors=True)
    if args.stop:
        monitor.sock.settimeout(5)
        try:
            monitor.call("quit")
        except (GuestError, OSError):
            pass
    size = os.path.getsize(os.path.join(final, STATE))
    dev.emit(args, {"name": args.name, "path": final, "bytes": size, "paused_seconds": round(paused, 1)},
             f"saved {args.name} ({size / 2**30:.1f} GiB); the phone was paused for {paused:.0f} s\n"
             f"go back to it: vphone resume {os.path.basename(vm)} {args.name}")


def end_now(vm):
    """End VM's QEMU at once: its disks are about to be replaced, so iOS need not shut down."""
    for v in running_vms():
        if os.path.realpath(v["vm"]) == vm:
            monitor = Monitor(v["pid"])
            try:
                monitor.call("quit")
            except (GuestError, OSError):
                pass                    # it may go before it answers
    deadline = time.time() + 30
    while dev.is_running(vm):
        if time.time() > deadline:
            raise GuestError("the running VM did not end")
        time.sleep(0.1)


def blocks_to_translate(src):
    """The file that lists the code QEMU translates before the phone runs, with what the last run added."""
    known, new = os.path.join(src, "warm"), os.path.join(src, "warm.log")
    if os.path.exists(new):
        with open(new, "rb") as a, open(known, "ab") as b:
            shutil.copyfileobj(a, b)
        os.unlink(new)
    return known


def cmd_resume(args):
    vm = dev.vm_path(args.source)
    found = saves(vm)
    if not args.name and len(found) != 1:
        raise GuestError("which one? " + (", ".join(s["name"] for s in found) or "nothing is saved"))
    src = saves_dir(vm, args.name or found[0]["name"])
    try:
        with open(os.path.join(src, "how.json")) as f:
            how = json.load(f)
    except OSError:
        raise GuestError(f"no saved state {args.name} (see: vphone saves {args.source})") from None
    if dev.is_running(vm) and not args.now:
        raise GuestError(f"{args.source} is running: add --now to end it and lose what it did since the save, "
                         f"or stop it first (vphone stop {args.source})")
    qemu = how["argv"][0]
    if not os.access(qemu, os.X_OK):
        raise GuestError(f"the QEMU it was saved with is gone: {qemu}")
    if dev.is_running(vm):
        end_now(vm)
    started = time.time()
    for name in dev.MUTABLE:
        a, b = os.path.join(src, name), os.path.join(vm, name)
        if os.path.exists(a):
            dev.cow_copy(a, b + ".new", args.full)
            os.replace(b + ".new", b)
        elif os.path.exists(b):
            os.unlink(b)
    env = {k: x for k, x in os.environ.items() if not ENV.search(k)} | how["env"] | {"QEMU": qemu}
    env.setdefault("VPHONE_TB_WARM", blocks_to_translate(src))
    if args.no_window:
        env["WINDOW"] = "0"
    log = os.path.join(vm, "serial.log")
    with open(log, "wb") as out:
        p = subprocess.Popen([RUN, vm, "-incoming", "defer"], stdin=subprocess.DEVNULL, stdout=out,
                             stderr=subprocess.STDOUT, env=env, start_new_session=True)
    try:
        monitor = None
        while monitor is None:
            if p.poll() is not None:
                raise GuestError(f"QEMU did not start; see {log}")
            if time.time() - started > 60:
                raise GuestError(f"QEMU did not answer; see {log}")
            time.sleep(0.2)
            try:
                if any(v["pid"] == p.pid for v in running_vms()):
                    monitor = Monitor(p.pid)
            except (GuestError, OSError):
                pass
        if comparable(read_proc(p.pid, "cmdline")) != comparable(how["argv"]):
            raise GuestError("the machine is not the one that was saved (its options changed); not resumed")
        monitor.call("migrate-incoming", uri=f"exec:exec zstd -q -dc {shlex.quote(os.path.join(src, STATE))}")
        wait_state(monitor, args.timeout)
        monitor.call("cont")
    except BaseException:
        if p.poll() is None:
            p.terminate()
        raise
    loaded = time.time() - started
    cid = next(v["cid"] for v in running_vms() if v["pid"] == p.pid)
    if cid:
        Guest(cid).wait_ready(60)
    ready = time.time() - started
    dev.emit(args, {"vm": vm, "pid": p.pid, "loaded_seconds": round(loaded, 1), "ready_seconds": round(ready, 1)},
             f"{args.source} runs again after {ready:.0f} s")


def saves(vm):
    out = []
    root = saves_dir(vm)
    for name in sorted(os.listdir(root)) if os.path.isdir(root) else ():
        try:
            with open(os.path.join(root, name, "how.json")) as f:
                saved = json.load(f)["saved"]
            size = os.path.getsize(os.path.join(root, name, STATE))
        except (OSError, ValueError, KeyError):
            continue
        out.append({"name": name, "saved": saved, "bytes": size})
    return out


def cmd_saves(args):
    vm = dev.vm_path(args.source)
    if args.delete:
        path = saves_dir(vm, args.delete)
        if not os.path.exists(os.path.join(path, "how.json")):
            raise GuestError(f"no saved state {args.delete}")
        shutil.rmtree(path)
        dev.emit(args, {"deleted": path}, f"deleted {args.delete}")
        return
    found = saves(vm)
    dev.emit(args, found, "\n".join(f"{s['name']:20} {s['saved']}  {s['bytes'] / 2**30:.1f} GiB" for s in found)
             or "nothing is saved")
