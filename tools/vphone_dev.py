#!/usr/bin/env python3
"""The developer and research commands of `vphone` (which runs this file).

    vphone run App.ipa            install, launch and follow the app's log
    vphone shell                  a terminal in the phone
    vphone debug com.example.App  lldb on an app
    vphone help dev               all of them

They act on the running VM. With several running, name one: --vm NAME (or VPHONE_VM), or --cid N.
--json prints machine-readable output.
"""
import argparse
import base64
import datetime
import json
import os
import plistlib
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vphone_debug
import vphone_frida
import vphone_ssh
from vphone_guest import Guest, GuestError, OldDaemon, WebSocket, running_vms  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEVICES = os.path.abspath(os.environ.get("VSETUP_DEVICES") or os.path.expanduser("~/vphone-setup-work/devices"))
MUTABLE = ("Disk.img", "Disk.qcow2", "nvram.bin", "SEPStorage")
UPLOADS = "/var/root/Library/Caches"


def note(*a):
    print(*a, file=sys.stderr, flush=True)


def emit(args, value, text=None):
    """The command's result: JSON with --json, else the readable form."""
    if args.json:
        print(json.dumps(value, ensure_ascii=False))
    elif text is not None:
        print(text)
    else:
        print(json.dumps(value, indent=2, ensure_ascii=False))


# ------------------------------------------------------------------ which VM
def vm_path(name):
    for p in (name, os.path.join(DEVICES, name)):
        if os.path.exists(os.path.join(p, "Disk.img")):
            return os.path.realpath(p)
    raise GuestError(f"no VM at '{name}' (see 'vphone list')")


def pick_guest(args):
    if args.cid:
        return Guest(args.cid)
    running = [v for v in running_vms() if v["cid"]]
    want = args.vm or os.environ.get("VPHONE_VM")
    if want:
        path = vm_path(want)
        for v in running:
            if os.path.realpath(v["vm"]) == path:
                return Guest(v["cid"])
        raise GuestError(f"{os.path.basename(path)} is not running: vphone start {want}")
    if not running:
        raise GuestError("no VM is running: start one with 'vphone start'")
    if len(running) > 1:
        names = ", ".join(os.path.basename(v["vm"]) for v in running)
        raise GuestError(f"several VMs are running ({names}): pass --vm NAME")
    return Guest(running[0]["cid"])


# ------------------------------------------------------------------ apps
def ipa_info(path):
    """The Info.plist of the app inside an .ipa."""
    try:
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n):
                    return plistlib.loads(z.read(n))
    except (OSError, zipfile.BadZipFile) as e:
        raise GuestError(f"{path}: {e}") from e
    raise GuestError(f"{path}: no Payload/*.app/Info.plist in it")


def install(g, path):
    info = ipa_info(path)
    guest_path = f"{UPLOADS}/{re.sub(r'[^A-Za-z0-9._-]', '_', os.path.basename(path))}"
    with open(path, "rb") as f:
        g.upload(f.read(), guest_path)
    g.rpc("apps.install", 600, path=guest_path)
    return info


def newest_crash(g, process, since):
    r = [c for c in g.rpc("logs.crashes")["crashes"] if c["process"] == process and c["mtime"] >= since]
    return max(r, key=lambda c: c["mtime"]) if r else None


def log_line(e):
    where = "/".join(x for x in (e.get("subsystem"), e.get("category")) if x)
    return f"{(e.get('date') or '')[11:19]} {e.get('level', '')} {where}: {e.get('message', '')}"


def follow(g, args, process, seconds=0, subsystem=None, alive=None):
    """Print a process's log in back-to-back windows until ctrl-C, SECONDS, or the process ends."""
    end = time.monotonic() + seconds if seconds else None
    while end is None or time.monotonic() < end:
        window = 3 if end is None else max(1, min(3, end - time.monotonic()))
        r = g.rpc("logs.syslog", 60, seconds=window, process=process, max_lines=5000)
        for e in r.get("entries") or []:
            if subsystem and e.get("subsystem") != subsystem:
                continue
            print(json.dumps(e, ensure_ascii=False) if args.json else log_line(e), flush=True)
        if alive and not alive():
            return False
    return True


def processes(g):
    return g.rpc("processes.list").get("processes", [])


def cmd_run(g, args):
    t = time.monotonic()
    info = install(g, args.ipa)
    bundle, exe = info["CFBundleIdentifier"], info["CFBundleExecutable"]
    note(f"installed {bundle} in {time.monotonic() - t:.1f} s")
    # The phone's clock can differ from this PC's, and crash reports carry the phone's.
    started = g.rpc("time.clock").get("time") if args.logs else None
    started = started if isinstance(started, (int, float)) else time.time()
    r = g.rpc("apps.launch", 180, bundle_id=bundle)
    pid = r.get("pid")
    note(f"launched {bundle} (pid {pid})")
    if not args.logs:
        emit(args, {"bundle_id": bundle, "pid": pid}, "")
        return 0
    note(f"following {exe}'s log; ctrl-C stops (the app keeps running)")
    if follow(g, args, exe, args.seconds, args.subsystem,
              lambda: any(p.get("pid") == pid for p in processes(g))):
        return 0
    note(f"{exe} (pid {pid}) has ended")
    time.sleep(2)                       # ReportCrash writes the report after the process is gone
    c = newest_crash(g, exe, started - 5)
    if c:
        note(f"it crashed: {c['name']}")
        print(crash_text(g.download(c["path"]).decode(errors="replace")))
        return 1
    return 0


def cmd_install(g, args):
    info = install(g, args.ipa)
    emit(args, {"bundle_id": info["CFBundleIdentifier"], "version": info.get("CFBundleVersion")},
         f"installed {info['CFBundleIdentifier']}")


def cmd_apps(g, args):
    apps = g.rpc("apps.list").get("apps", [])
    if args.filter:
        apps = [a for a in apps if args.filter.lower() in json.dumps(a).lower()]
    emit(args, apps, "\n".join(f"{a.get('bundle_id', a.get('id', '?')):<48} {a.get('name', '')}" for a in apps))


def cmd_launch(g, args):
    r = g.rpc("apps.launch", 180, bundle_id=args.bundle)
    emit(args, r, f"launched {args.bundle} (pid {r.get('pid')})")


def cmd_kill(g, args):
    emit(args, g.rpc("apps.terminate", bundle_id=args.bundle), f"ended {args.bundle}")


def cmd_uninstall(g, args):
    emit(args, g.rpc("apps.uninstall", bundle_id=args.bundle, force=True), f"removed {args.bundle}")


def cmd_applog(g, args):
    follow(g, args, args.process, args.seconds, args.subsystem)


# ------------------------------------------------------------------ crashes
def crash_text(raw):
    """A readable crash: reason and the faulting thread's frames, from an .ips file."""
    head, _, body = raw.partition("\n")
    try:
        meta, r = json.loads(head), json.loads(body)
    except ValueError:
        return raw
    out = [f"{r.get('procName', meta.get('app_name', '?'))} (pid {r.get('pid', '?')})  {r.get('captureTime', '')}"]
    e, t = r.get("exception") or {}, r.get("termination") or {}
    if e:
        out.append(f"exception: {e.get('type', '')} {e.get('signal', '')} {e.get('subtype', e.get('codes', ''))}".rstrip())
    if t:
        out.append(f"terminated: {t.get('namespace', '')} {t.get('indicator', t.get('code', ''))}".rstrip())
        out += [f"  {x}" for x in t.get("reasons") or []]
    for lib, lines in (r.get("asi") or {}).items():
        out += [f"{lib}: {x}" for x in lines]
    images, threads = r.get("usedImages") or [], r.get("threads") or []
    n = r.get("faultingThread", 0)
    if n < len(threads):
        out.append(f"thread {n} {threads[n].get('name', threads[n].get('queue', ''))}:".replace(" :", ":"))
        for i, f in enumerate(threads[n].get("frames") or []):
            k = f.get("imageIndex", -1)
            image = images[k].get("name", "?") if 0 <= k < len(images) else "?"
            where = (f"{f['symbol']} + {f.get('symbolLocation', 0)}" if "symbol" in f
                     else f"+{f.get('imageOffset', 0):#x}")
            line = f" ({f['sourceFile']}:{f.get('sourceLine', '?')})" if "sourceFile" in f else ""
            out.append(f"  {i:<3} {image:<28} {where}{line}")
    return "\n".join(out)


def cmd_crash(g, args):
    crashes = sorted(g.rpc("logs.crashes")["crashes"], key=lambda c: c["mtime"], reverse=True)
    if not args.name:
        def when(c):
            return datetime.datetime.fromtimestamp(c["mtime"]).strftime("%Y-%m-%d %H:%M:%S")
        emit(args, crashes, "\n".join(f"{when(c)}  {c['name']}" for c in crashes[:args.limit]) or "no crash reports")
        return 0
    match = [c for c in crashes if args.name in (c["name"], c["process"])] or \
            [c for c in crashes if args.name.lower() in c["name"].lower()]
    if not match:
        raise GuestError(f"no crash report matches '{args.name}'")
    raw = g.download(match[0]["path"]).decode(errors="replace")
    if args.save:
        with open(args.save, "w") as f:
            f.write(raw)
        note(f"saved {args.save}")
    elif args.raw or args.json:
        print(raw)
    else:
        print(crash_text(raw))
    return 0


# ------------------------------------------------------------------ screen and input
def cmd_shot(g, args):
    data = base64.b64decode(g.rpc("screen.screenshot")["data"])
    path = args.file or datetime.datetime.now().strftime("vphone-%Y%m%d-%H%M%S.jpg")
    with open(path, "wb") as f:
        f.write(data)
    emit(args, {"path": os.path.abspath(path), "bytes": len(data)}, path)


def cmd_ui(g, args):
    r = g.rpc("ui.describe" if args.ocr else "ui.tree", 90)
    if args.json or args.ocr:
        emit(args, r)
        return
    for e in r.get("elements", []):
        f = e.get("frame") or e.get("rect") or {}
        if isinstance(f, dict):
            f = [f.get(k) for k in ("x", "y", "width", "height")]
        label = e.get("label") or e.get("text") or e.get("value") or e.get("identifier") or ""
        print(f"{str(e.get('role', e.get('type', ''))):<14} {str(f):<32} {label}")


def cmd_tap(g, args):
    if len(args.target) == 2 and all(re.fullmatch(r"-?[\d.]+", x) for x in args.target):
        r = g.rpc("input.tap", x=float(args.target[0]), y=float(args.target[1]))
    else:
        r = g.rpc("ui.tap_element", 60, text=" ".join(args.target))
    emit(args, r, "ok")


def cmd_wait(g, args):
    emit(args, g.rpc("ui.wait_gone" if args.gone else "ui.wait", args.timeout + 30,
                     text=args.text, timeout=args.timeout), "ok")


def cmd_type(g, args):
    emit(args, g.rpc("input.type", 120, text=" ".join(args.text)), "ok")


def button(g, name):
    """vphoned calls the side button "power"; everything here says "lock"."""
    return g.rpc("input.button", name="power" if name == "lock" else name)


def cmd_button(g, args):
    emit(args, button(g, args.name), "ok")


# ------------------------------------------------------------------ files
def cmd_push(g, args):
    dest = args.guest
    if dest.endswith("/"):
        dest += os.path.basename(args.local)
    with open(args.local, "rb") as f:
        data = f.read()
    g.upload(data, dest)
    emit(args, {"path": dest, "bytes": len(data)}, f"{dest}: {len(data)} bytes")


def cmd_pull(g, args):
    data = g.download(args.guest)
    dest = args.local or os.path.basename(args.guest)
    if os.path.isdir(dest):
        dest = os.path.join(dest, os.path.basename(args.guest))
    with open(dest, "wb") as f:
        f.write(data)
    emit(args, {"path": dest, "bytes": len(data)}, f"{dest}: {len(data)} bytes")


# ------------------------------------------------------------------ shell, exec, ports
def terminal(ws):
    """Connect this terminal to a guest session; its exit status."""
    import fcntl
    import struct
    import termios
    import tty
    fd = sys.stdin.fileno()
    tty_in = os.isatty(fd)
    saved = termios.tcgetattr(fd) if tty_in else None

    def resize(*_):
        rows, cols = struct.unpack("HHHH", fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, b"\0" * 8))[:2]
        ws.send(json.dumps({"resize": [cols, rows]}).encode(), WebSocket.TEXT)

    status, stdin_open = 0, True
    try:
        if tty_in:
            tty.setraw(fd)
        if os.isatty(sys.stdout.fileno()):
            signal.signal(signal.SIGWINCH, resize)
            resize()
        while True:
            for op, data in ws.messages():
                if op == WebSocket.BINARY:
                    os.write(sys.stdout.fileno(), data)
                elif op == WebSocket.CLOSE:
                    return status
                else:
                    r = json.loads(data)
                    if "error" in r:
                        raise GuestError(r["error"])
                    status = r.get("exit", 128 + r.get("signal", 0))
                    return status
            ready, _, _ = select.select([ws] + ([fd] if stdin_open else []), [], [])
            if fd in ready:
                data = os.read(fd, 4096)
                if data:
                    ws.send(data)
                else:
                    stdin_open = False
                    ws.send(b"\x04")
            if ws in ready and not ws.feed():
                return status
    finally:
        if saved:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
            print()
        ws.close()


def guest_shell(g):
    """A shell this phone has, or None (a phone without a jailbreak bootstrap has none)."""
    try:
        r = g.rpc("script.info")
    except OldDaemon:
        raise
    except GuestError:
        return None
    r = r.get("shells", r.get("programs", r))
    have = r if isinstance(r, list) else [k for k in ("bash", "zsh", "sh") if r.get(k)]
    return next((s for s in ("bash", "zsh", "sh") if s in have), None)


def cmd_shell(g, args):
    program = args.program or guest_shell(g) or "repl"
    if program == "repl" and not args.program:
        note("this phone has no sh; this is vphoned's JavaScript console (try: fs.ls('/'), "
             "proc.run('/bin/ps', ['aux']))")
    cols, rows = shutil.get_terminal_size()
    return terminal(g.websocket(f"/v1/shell?program={program}&cols={cols}&rows={rows}"))


def cmd_exec(g, args):
    argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not argv:
        raise GuestError("usage: vphone exec PROGRAM [ARG...]")
    r = g.run(argv, timeout=args.timeout)
    if args.json:
        emit(args, r)
    else:
        sys.stdout.write(r.get("stdout") or "")
        sys.stderr.write(r.get("stderr") or "")
    return r.get("status") or (128 + r["signal"] if r.get("signal") else 0)


def cmd_js(g, args):
    source = args.source if args.source != "-" else sys.stdin.read()
    if os.path.isfile(source):
        with open(source) as f:
            source = f.read()
    r = g.rpc("script.eval", args.timeout + 10, source=source, timeout=args.timeout)
    if args.json:
        emit(args, r)
    else:
        sys.stdout.write(r.get("output") or "")
        print(r.get("result") if r.get("ok") else f"error: {r.get('error')}")
    return 0 if r.get("ok") else 1


def pump(conn, g, port, rewrite=None):
    """One host TCP connection over its own guest tunnel; rewrite edits what the phone sends."""
    try:
        ws = g.websocket(f"/v1/ports/{port}")
    except GuestError as e:
        note(e)
        conn.close()
        return
    try:
        while True:
            for op, data in ws.messages():
                if op == WebSocket.CLOSE:
                    return
                conn.sendall(rewrite(data) if rewrite else data)
            ready, _, _ = select.select([ws, conn], [], [])
            if conn in ready:
                data = conn.recv(1 << 16)
                if not data:
                    return
                ws.send(data)
            if ws in ready and not ws.feed():
                return
    except OSError:
        pass
    finally:
        conn.close()
        ws.close()


def forward(g, host_port, guest_port, rewriter=None):
    """Listen on 127.0.0.1:HOST_PORT (0: any) in the background; the port listened on."""
    s = socket.create_server(("127.0.0.1", host_port))

    def serve():
        while True:
            conn, _ = s.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=pump, args=(conn, g, guest_port, rewriter and rewriter()),
                             daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return s.getsockname()[1]


def cmd_forward(g, args):
    for spec in args.ports:
        host, _, guest = spec.rpartition(":")
        port = forward(g, int(host or guest), int(guest))
        note(f"127.0.0.1:{port} -> phone:{guest}")
    note("ctrl-C stops")
    while True:
        time.sleep(3600)


def cmd_capture(g, args):
    r = g.rpc("network.capture", args.seconds + 60, seconds=args.seconds, interface=args.interface,
              **({"filter": args.filter} if args.filter else {}))
    emit(args, r)


def cmd_rpc(g, args):
    try:
        params = json.loads(args.params)
    except ValueError as e:
        raise GuestError(f"PARAMS is not JSON: {e}") from e
    emit(args, g.rpc(args.method, args.timeout, **params))


def cmd_ps(g, args):
    ps = processes(g)
    if args.filter:
        ps = [p for p in ps if args.filter.lower() in json.dumps(p).lower()]
    emit(args, ps, "\n".join(f"{p.get('pid', ''):>6}  {p.get('name', p.get('path', ''))}" for p in ps))


# ------------------------------------------------------------------ copies of a VM
def is_running(path):
    return any(os.path.realpath(v["vm"]) == path for v in running_vms())


def cow_copy(src, dst, allow_full):
    """Copy a VM's file or directory. What a linked file names is copied: a copied link would let two
    VMs write to one disk. The read-only Disk.img under a Disk.qcow2 stays a link, and so do folders
    (firmware, perhaps on another drive), which a running VM does not write."""
    if os.path.islink(dst):
        os.unlink(dst)
    base = os.path.basename(src) == "Disk.img" and os.path.exists(os.path.join(os.path.dirname(src), "Disk.qcow2"))
    if os.path.islink(src) and (base or os.path.isdir(src)):
        os.symlink(os.path.realpath(src), dst)
        return
    r = subprocess.run(["cp", "-a", "-H", "--reflink=always", src, dst], capture_output=True, text=True)
    if r.returncode == 0:
        return
    if os.path.exists(dst) and not os.path.isdir(dst):
        os.unlink(dst)
    if not allow_full:
        raise GuestError("this filesystem cannot make instant copies (btrfs and XFS can): "
                         "pass --full to copy the whole disk")
    subprocess.run(["cp", "-a", "-H", "--sparse=always", src, dst], check=True)


def free_cid():
    used = {v["cid"] for v in running_vms()}
    for d in os.scandir(DEVICES) if os.path.isdir(DEVICES) else ():
        try:
            with open(os.path.join(d.path, "cid")) as f:
                used.add(int(f.read()))
        except (OSError, ValueError):
            used.add(3)                 # a VM without the file uses 3
    return next(n for n in range(3, 1 << 16) if n not in used)


def cmd_clone(args):
    src = vm_path(args.source)
    if is_running(src):
        raise GuestError(f"{args.source} is running: stop it first (vphone stop {args.source})")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", args.name):
        raise GuestError("a VM name is letters, digits, '.', '_' and '-'")
    dst = os.path.join(DEVICES, args.name)
    if os.path.lexists(dst):
        raise GuestError(f"{dst} exists")
    os.makedirs(dst)
    try:
        for name in os.listdir(src):
            # Restore trees, logs and saved states (which name this VM's files) are not needed to run the copy.
            if name.endswith(("_Restore", ".log")) or name.startswith(".runs") or name == "saves":
                continue
            cow_copy(os.path.join(src, name), os.path.join(dst, name), args.full)
        with open(os.path.join(dst, "cid"), "w") as f:
            f.write(f"{free_cid()}\n")
        with open(os.path.join(dst, ".cloned-from"), "w") as f:
            f.write(src + "\n")
    except BaseException:
        shutil.rmtree(dst)              # only what this call made
        raise
    emit(args, {"name": args.name, "path": dst, "source": src}, f"made {args.name}; start it: vphone start {args.name}")


def clone_source(name):
    path = vm_path(name)
    try:
        with open(os.path.join(path, ".cloned-from")) as f:
            src = f.read().strip()
    except OSError:
        raise GuestError(f"{name} is not a copy made by 'vphone clone'; nothing was changed") from None
    if is_running(path):
        raise GuestError(f"{name} is running: stop it first (vphone stop {name})")
    return path, src


def cmd_reset(args):
    path, src = clone_source(args.name)
    if not os.path.exists(os.path.join(src, "Disk.img")):
        raise GuestError(f"the VM it was copied from is gone: {src}")
    if is_running(src):
        raise GuestError(f"{os.path.basename(src)} is running: stop it first")
    for name in MUTABLE:
        a, b = os.path.join(src, name), os.path.join(path, name)
        if os.path.exists(a):
            cow_copy(a, b + ".new", args.full)
            os.replace(b + ".new", b)
        elif os.path.exists(b):
            os.unlink(b)
    emit(args, {"name": args.name, "source": src}, f"{args.name} is back to {os.path.basename(src)}'s state")


def snapshot(name):
    """The command NAME of vphone_snapshot, which imports this module."""
    def run(args):
        import vphone_snapshot
        return getattr(vphone_snapshot, name)(args)
    return run


def cmd_delete(args):
    path, _ = clone_source(args.name)
    if not args.yes:
        if not sys.stdin.isatty():
            raise GuestError("pass --yes to delete without a question")
        if input(f"Delete {path}? [y/N] ").strip().lower() != "y":
            return 1
    shutil.rmtree(path)
    emit(args, {"deleted": path}, f"deleted {args.name}")
    return 0


# ------------------------------------------------------------------ command line
def parser():
    ap = argparse.ArgumentParser(prog="vphone", description="Developer and research commands (on the running VM)",
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--vm", help="the VM's name or path (needed when several run)")
    common.add_argument("--cid", type=int, help="its vsock CID instead")
    common.add_argument("--json", action="store_true", help="machine-readable output")
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name, fn, text, guest=True):
        p = sub.add_parser(name, help=text, description=text, parents=[common])
        p.set_defaults(fn=fn, guest=guest)
        return p

    def log_options(p):
        p.add_argument("--seconds", type=float, default=0, help="stop after this long (default: until ctrl-C)")
        p.add_argument("--subsystem", help="only the app's own os.Logger lines with this subsystem")

    p = add("run", cmd_run, "install an .ipa, launch it and follow its log; shows the crash if it crashes")
    p.add_argument("ipa")
    p.add_argument("--no-logs", dest="logs", action="store_false")
    log_options(p)
    add("install-app", cmd_install, "install an .ipa (signed inside the phone)").add_argument("ipa")
    add("apps", cmd_apps, "list the installed apps").add_argument("filter", nargs="?")
    add("launch", cmd_launch, "open an app").add_argument("bundle")
    add("kill", cmd_kill, "end an app").add_argument("bundle")
    add("uninstall", cmd_uninstall, "remove an app").add_argument("bundle")
    p = add("applog", cmd_applog, "follow a process's log")
    p.add_argument("process", help="the executable's name, e.g. HelloVPhone")
    log_options(p)
    p = add("crash", cmd_crash, "list crash reports, or show the newest one of a process")
    p.add_argument("name", nargs="?", help="a process or report name")
    p.add_argument("--raw", action="store_true", help="the .ips file as it is")
    p.add_argument("--save", metavar="FILE")
    p.add_argument("--limit", type=int, default=20)
    add("shot", cmd_shot, "save a screenshot").add_argument("file", nargs="?")
    add("ui", cmd_ui, "list what is on the screen").add_argument("--ocr", action="store_true", help="read the picture")
    add("tap", cmd_tap, "tap a point (X Y) or the element with this text").add_argument("target", nargs="+")
    p = add("wait", cmd_wait, "wait until an element with this text is on the screen")
    p.add_argument("text")
    p.add_argument("--gone", action="store_true", help="until it is gone")
    p.add_argument("--timeout", type=float, default=30)
    add("type", cmd_type, "type text into the focused field").add_argument("text", nargs="+")
    add("button", cmd_button, "press home, lock, volume-up or volume-down").add_argument("name")
    p = add("push", cmd_push, "copy a file into the phone")
    p.add_argument("local")
    p.add_argument("guest")
    p = add("pull", cmd_pull, "copy a file out of the phone")
    p.add_argument("guest")
    p.add_argument("local", nargs="?")
    add("shell", cmd_shell, "a terminal in the phone").add_argument("program", nargs="?", help="sh, bash, repl or a path")
    p = add("exec", cmd_exec, "run one program in the phone (absolute path)")
    p.add_argument("--timeout", type=float, default=60)
    p.add_argument("argv", nargs=argparse.REMAINDER)
    p = add("js", cmd_js, "run JavaScript with Objective-C access in the phone (text, a file, or -)")
    p.add_argument("source")
    p.add_argument("--timeout", type=float, default=60)
    add("forward", cmd_forward, "reach a TCP port of the phone from this PC").add_argument(
        "ports", nargs="+", metavar="[HOST:]GUEST")
    p = add("debug", vphone_debug.cmd_debug, "lldb on an app, a daemon or the kernel of the running phone")
    p.add_argument("target", help="a bundle id, a process name, a pid, or 'kernel'")
    p.add_argument("--server", action="store_true", help="only open the port, for your own debugger")
    p.add_argument("--off", action="store_true", help="kernel: close the port and let the phone go on")
    p.add_argument("--port", type=int, help="port on this PC (default: a free one)")
    p.add_argument("--symbols", help="a Mach-O with symbols to load first")
    p.add_argument("--libraries", choices=("minimal", "partial", "complete"), default="partial",
                   help="how much of each system library lldb reads from the phone: more names, much slower")
    p.add_argument("--lldb", help="the lldb to run (default: VPHONE_LLDB, or the one in PATH)")
    p.add_argument("--batch", action="store_true", help="run the -c commands and leave")
    p.add_argument("-c", "--command", dest="commands", action="append", default=[], help="an lldb command to run after attaching")
    p = add("frida", vphone_frida.cmd_frida, "run Frida's server in the phone and a Frida tool here")
    p.add_argument("--setup", action="store_true", help="install the Frida tools for vphone if this PC has none")
    p.add_argument("--port", type=int, help="port on this PC (default: a free one)")
    p.add_argument("args", nargs=argparse.REMAINDER,
                   help="a Frida command line without -H, e.g. 'frida-ps -a' or '-n SpringBoard -l hook.js'")
    p = add("ssh", vphone_ssh.cmd_ssh, "SSH into the phone, or run a command there")
    p.add_argument("--setup", action="store_true", help="install the SSH server, bash and apt in the phone first")
    p.add_argument("--user", choices=("root", "mobile"), default="root")
    p.add_argument("--config", action="store_true", help="print a ~/.ssh/config entry, for scp, sftp and editors")
    p.add_argument("args", nargs=argparse.REMAINDER, help="a command to run in the phone")
    add("tunnel", vphone_ssh.cmd_tunnel, "connect stdin and stdout to a TCP port of the phone").add_argument(
        "port", type=int)
    p = add("trace", vphone_debug.cmd_trace, "log QEMU trace events of the running phone for a while")
    p.add_argument("events", nargs="*", help="event names or patterns, e.g. 'virtio*'")
    p.add_argument("--list", action="store_true", help="list the events (matching a pattern)")
    p.add_argument("--log", help="QEMU -d items to log as well, e.g. int,unimp")
    p.add_argument("--seconds", type=float, default=5)
    p.add_argument("-o", "--output", help="file to write (default: trace-TIME.log here)")
    p = add("capture", cmd_capture, "capture network packets in the phone")
    p.add_argument("--seconds", type=float, default=5)
    p.add_argument("--interface", default="en0")
    p.add_argument("--filter", help="a tcpdump filter, e.g. 'tcp port 443'")
    add("procs", cmd_ps, "list the phone's processes").add_argument("filter", nargs="?")
    p = add("rpc", cmd_rpc, "call any vphoned method")
    p.add_argument("method")
    p.add_argument("params", nargs="?", default="{}", help="JSON")
    p.add_argument("--timeout", type=float, default=60)

    p = add("clone", cmd_clone, "copy a stopped VM instantly (btrfs, XFS)", guest=False)
    p.add_argument("source")
    p.add_argument("name")
    p.add_argument("--full", action="store_true", help="copy the whole disk where instant copies are not possible")
    p = add("reset", cmd_reset, "put a copy back to its source's state", guest=False)
    p.add_argument("name")
    p.add_argument("--full", action="store_true")
    p = add("delete", cmd_delete, "delete a copy made by clone", guest=False)
    p.add_argument("name")
    p.add_argument("--yes", action="store_true")

    p = add("save", snapshot("cmd_save"), "save the running phone's whole state, to go back to it later", guest=False)
    p.add_argument("name")
    p.add_argument("--replace", action="store_true", help="over an earlier state of this name")
    p.add_argument("--stop", action="store_true", help="end the VM once it is saved")
    p.add_argument("--full", action="store_true")
    p.add_argument("--timeout", type=float, default=300, help="seconds QEMU may take")
    p = add("resume", snapshot("cmd_resume"), "start a VM from a saved state, in seconds", guest=False)
    p.add_argument("source", metavar="VM")
    p.add_argument("name", nargs="?")
    p.add_argument("--no-window", action="store_true")
    p.add_argument("--full", action="store_true")
    p.add_argument("--timeout", type=float, default=300, help="seconds QEMU may take")
    p.add_argument("--now", action="store_true", help="end the running phone at once, losing what it did since")
    p = add("saves", snapshot("cmd_saves"), "list a VM's saved states", guest=False)
    p.add_argument("source", metavar="VM")
    p.add_argument("--delete", metavar="NAME")
    return ap


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["ssh"]:         # likewise: from the first word that is not ours, the phone's
        n = 1
        while n < len(argv) and argv[n] in ("--setup", "--config", "--json", "-h", "--help", "--vm", "--cid", "--user"):
            n += 2 if argv[n] in ("--vm", "--cid", "--user") else 1
        if n < len(argv) and argv[n] != "--":
            argv.insert(n, "--")
    if argv[:1] == ["frida"]:       # everything from the first word that is not ours is Frida's
        n = 1
        while n < len(argv) and argv[n] in ("--setup", "--json", "-h", "--help", "--vm", "--cid", "--port"):
            n += 2 if argv[n] in ("--vm", "--cid", "--port") else 1
        if argv[n:n + 1] != ["--"]:
            argv.insert(n, "--")
    args = parser().parse_args(argv)
    try:
        return (args.fn(pick_guest(args), args) if args.guest else args.fn(args)) or 0
    except GuestError as e:
        if args.json:
            print(json.dumps({"error": str(e)}))
        note(f"vphone {args.command}: {e}")
        return 1
    except FileNotFoundError as e:
        note(f"vphone {args.command}: {e.filename}: no such file")
        return 1
    except KeyboardInterrupt:
        note()
        return 130
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


def stopped(number, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    for n in (signal.SIGTERM, signal.SIGHUP):   # end as Ctrl-C does, cleaning up in the phone
        if signal.getsignal(n) != signal.SIG_IGN:       # nohup's
            signal.signal(n, stopped)
    sys.exit(main())
