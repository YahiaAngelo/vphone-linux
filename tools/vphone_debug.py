"""vphone debug and vphone trace: lldb on the phone's processes and kernel, and
QEMU's own trace events, on a phone that is already running."""
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time

from vphone_guest import GuestError, running_vms

HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vphone_lldb.py")
DEBUGSERVERS = ("/usr/libexec/debugserver", "/usr/bin/debugserver", "/Developer/usr/bin/debugserver")


# ------------------------------------------------------------------ QEMU's monitor
class Monitor:
    """QMP of a running VM; hmp() runs one human monitor command."""

    def __init__(self, pid):
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = f.read().decode(errors="replace").split("\0")
        path = next((v.split(":", 1)[1].split(",")[0] for k, v in zip(argv, argv[1:])
                     if k == "-qmp" and v.startswith("unix:")), None)
        if not path:
            raise GuestError("this VM was started without a monitor socket")
        if not os.path.isabs(path):
            path = os.path.join(os.readlink(f"/proc/{pid}/cwd"), path)
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(20)
        try:
            self.sock.connect(path)
        except OSError as e:
            raise GuestError(f"cannot reach the VM's monitor at {path}: {e}") from e
        self.file = self.sock.makefile("rw")
        self.file.readline()
        self.call("qmp_capabilities")

    def call(self, command, **arguments):
        self.file.write(json.dumps({"execute": command, "arguments": arguments}) + "\n")
        self.file.flush()
        for line in self.file:
            r = json.loads(line)
            if "error" in r:
                raise GuestError(f"{command}: {r['error'].get('desc')}")
            if "return" in r:
                return r["return"]
        raise GuestError("the VM went away")

    def hmp(self, line):
        return self.call("human-monitor-command", **{"command-line": line})


def vm_of(guest):
    for v in running_vms():
        if v["cid"] == guest.cid:
            return v
    raise GuestError("cannot find the QEMU process of this phone")


# ------------------------------------------------------------------ debug
def find_lldb(path=None):
    for name in filter(None, (path, os.environ.get("VPHONE_LLDB"), "lldb")):
        found = shutil.which(name)
        if not found:
            continue
        r = subprocess.run([found, "--version"], capture_output=True, text=True)
        if r.returncode == 0:
            return found
        raise GuestError(f"{found} does not start: {(r.stderr or r.stdout).strip().splitlines()[-1]}")
    raise GuestError("no lldb: install your distribution's lldb package, or name one with "
                     "--lldb or VPHONE_LLDB (--server alone needs none)")


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


# iOS 27's own programs have arm64 CPU subtype 12, which lldb (21 at least) does not
# know: it then has no architecture and asks for breakpoints of size 0. Present them
# as arm64e (2) in the packets, the Mach-O headers read from memory and our copy.
MACHO12 = bytes.fromhex("cffaedfe0c0000010c0000")
MACHO2 = bytes.fromhex("cffaedfe0c000001020000")


class Arm64eRewriter:
    """The phone's half of a gdb-remote connection, packet by packet.

    The library lists that pass go to the file `images`, for vphone_lldb.py.
    """

    def __init__(self, images=None):
        self.held, self.images, self.known = b"", images, {}

    def note_images(self, body):
        text = re.sub(rb"\}(.)", lambda m: bytes([m[1][0] ^ 0x20]), body, flags=re.S)
        try:
            listed = json.loads(text)["images"]
        except (ValueError, KeyError, TypeError):
            return
        for i in listed:
            size = max([g.get("vmsize", 0) for g in i.get("segments", []) if g.get("name") == "__TEXT"] or [0])
            self.known[i.get("load_address", 0)] = [i.get("load_address", 0), size, i.get("pathname", "?")]
        with open(self.images + ".part", "w") as f:
            json.dump(sorted(self.known.values()), f)
        os.replace(self.images + ".part", self.images)

    def __call__(self, data):
        data, out = self.held + data, []
        self.held = b""
        while data:
            start = data.find(b"$")
            if start:                       # acks between packets
                out.append(data[:start] if start > 0 else data)
                data = data[start:] if start > 0 else b""
                continue
            end = data.find(b"#")           # escaped inside a packet
            if end < 0 or len(data) < end + 3:
                self.held = data
                break
            body, sums = data[1:end], data[end:end + 3]
            data = data[end + 3:]
            new = body.replace(MACHO12, MACHO2).replace(MACHO12.hex().encode(), MACHO2.hex().encode())
            new = new.replace(b"cpusubtype:c;", b"cpusubtype:2;")
            new = re.sub(rb'("cpusubtype":)(?:12|2147483660)\b', rb"\g<1>2", new)
            # compressed replies are not framed by '#'; do without them
            new = re.sub(rb";?(SupportedCompressions|DefaultCompressionMinSize)=[^;]*", b"", new)
            if self.images and new.startswith(b'{"images":'):
                self.note_images(new)
            if new != body:
                sums = b"#%02x" % (sum(new) % 256)
            out.append(b"$" + new + sums)
        return b"".join(out)


class DebugServer:
    """debugserver in the phone, in a console session that ends with this object."""

    def __init__(self, guest, how):
        path = next((p for p in DEBUGSERVERS if self.exists(guest, p)), None)
        if not path:
            raise GuestError("this phone has no debugserver")
        self.port = 20000 + int(time.time() * 10) % 20000
        self.guest = guest
        self.before = {p.get("pid") for p in guest.rpc("processes.list").get("processes", [])}
        self.text = b""
        self.ended = threading.Event()
        self.ws = guest.websocket("/v1/shell?program=repl&cols=400&rows=50")
        threading.Thread(target=self.read, daemon=True).start()
        self.expect(b"probe>", 15)
        argv = [f"127.0.0.1:{self.port}", *how]
        self.ws.send(f"proc.run({json.dumps(path)},{json.dumps(argv)},'')\r".encode())
        # its port cannot be probed: debugserver serves one connection and ends
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            procs = guest.rpc("processes.list").get("processes", [])
            if any(p.get("name") == "debugserver" and p.get("pid") not in self.before for p in procs):
                time.sleep(1.5)
                break
            time.sleep(0.3)
        if b'"status":' in self.text:
            raise GuestError("debugserver ended: " + self.text.split(b'"status":')[-1][:300].decode(errors="replace"))

    @staticmethod
    def exists(guest, path):
        r = guest.rpc("script.eval", 20, source=f"fs.stat({json.dumps(path)}) ? 1 : 0", timeout=10)
        return bool(r.get("ok")) and str(r.get("result")) == "1"

    def read(self):
        try:
            while self.ws.feed():
                for _, data in self.ws.messages():
                    self.text += data if isinstance(data, bytes) else str(data).encode()
        except OSError:
            pass
        self.ended.set()

    def expect(self, what, seconds):
        deadline = time.monotonic() + seconds
        while what not in self.text and time.monotonic() < deadline:
            time.sleep(0.05)

    def close(self):
        """End the session; a debugserver nobody detached would keep its process frozen."""
        for p in self.guest.rpc("processes.list").get("processes", []):
            if p.get("name") == "debugserver" and p.get("pid") not in self.before:
                try:
                    self.guest.rpc("processes.kill", pid=p["pid"], force=True)
                except GuestError:
                    pass
        self.ws.close()


def target_pid(guest, target):
    """The process a debug target names: a pid, a bundle id (launched) or a process name."""
    if target.isdigit():
        return int(target)
    if "." in target and not target.startswith("/"):
        r = guest.rpc("apps.launch", bundle_id=target)
        if r.get("pid"):
            return r["pid"]
    procs = guest.rpc("processes.list").get("processes", [])
    hits = [p for p in procs if target in (p.get("name"), p.get("executable"))]
    if len(hits) == 1:
        return hits[0]["pid"]
    if hits:
        raise GuestError(f"{len(hits)} processes are called {target}: use a pid of "
                         + ", ".join(str(p["pid"]) for p in hits))
    raise GuestError(f"no process or app called {target} (see 'vphone procs' and 'vphone apps')")


def executable(guest, pid):
    """The process's own Mach-O, copied from the phone once per build of it."""
    procs = guest.rpc("processes.list").get("processes", [])
    path = next((p.get("executable") for p in procs if p.get("pid") == pid), None)
    if not path:
        return None
    try:
        data = guest.download(path)
    except GuestError:
        return None
    if data.startswith(MACHO12):
        data = MACHO2 + data[len(MACHO12):]
    base = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "vphone", "debug")
    where = os.path.join(base, hashlib.sha256(data).hexdigest()[:16])
    os.makedirs(where, exist_ok=True)
    out = os.path.join(where, os.path.basename(path))
    if not os.path.exists(out):
        with open(out + ".part", "wb") as f:
            f.write(data)
        os.replace(out + ".part", out)
    return out


def run_lldb(lldb, commands, args):
    argv = [lldb]
    if args.batch:
        argv.append("--batch")
    for c in [*commands, *args.commands]:
        argv += ["-o", c]
    return subprocess.run(argv, stdin=subprocess.DEVNULL if args.batch else None).returncode


def cmd_debug(guest, args):
    from vphone_dev import forward, note

    lldb = None if args.server or args.off else find_lldb(args.lldb)
    if args.target == "kernel":
        mon = Monitor(vm_of(guest)["pid"])
        if args.off:
            mon.hmp("gdbserver none")
            mon.hmp("cont")
            return 0
        port = args.port or free_port()
        mon.hmp(f"gdbserver tcp:127.0.0.1:{port}")
        note(f"kernel: 127.0.0.1:{port} (gdb-remote); the phone stands still while a debugger holds it")
        if args.server:
            note("end it with: vphone debug kernel --off")
            return 0
        try:
            return run_lldb(lldb, ["settings set plugin.process.gdb-remote.packet-timeout 60",
                                   *([f"target create {shlex.quote(args.symbols)}"] if args.symbols else []),
                                   f"gdb-remote 127.0.0.1:{port}"], args)
        finally:
            mon.hmp("gdbserver none")
            mon.hmp("cont")
    pid = target_pid(guest, args.target)
    binary = args.symbols or (None if args.server else executable(guest, pid))
    where = tempfile.TemporaryDirectory(prefix="vphone-debug-")
    images = os.path.join(where.name, "images.json")
    server = DebugServer(guest, [f"--attach={pid}"])
    try:
        port = forward(guest, args.port or 0, server.port, lambda: Arm64eRewriter(images))
        note(f"process {pid}: 127.0.0.1:{port}")
        if args.server:
            note(f"in lldb: platform select remote-ios, then process connect connect://127.0.0.1:{port}   (ctrl-C here ends it)")
            server.ended.wait()
            return 0
        return run_lldb(lldb, ["settings set plugin.process.gdb-remote.packet-timeout 60",
                               # without an Apple platform lldb reads the phone's signals as Linux's
                               "platform select remote-ios",
                               f"command script import {shlex.quote(HELPER)}",
                               f"process connect connect://127.0.0.1:{port}",
                               f"vprogram {shlex.quote(images)} {shlex.quote(binary or '')}"], args)
    except KeyboardInterrupt:
        return 0
    finally:
        server.close()
        where.cleanup()


# ------------------------------------------------------------------ trace
def cmd_trace(guest, args):
    """Turn QEMU trace events (and -d log items) on for a while and show what they wrote."""
    from vphone_dev import emit, note

    vm = vm_of(guest)
    mon = Monitor(vm["pid"])
    if args.list:
        names = [e["name"] for e in mon.call("trace-event-get-state", name=args.events[0] if args.events else "*")]
        emit(args, names, "\n".join(sorted(names)))
        return 0
    if not args.events and not args.log:
        raise GuestError("name a trace event (vphone trace --list 'apple*'), or --log int,unimp")
    events = [e["name"] for pat in args.events for e in mon.call("trace-event-get-state", name=pat)]
    if args.events and not events:
        raise GuestError("no trace event matches")
    out = os.path.abspath(args.output or f"trace-{time.strftime('%H%M%S')}.log")
    old = log_file(vm["pid"])
    mon.hmp(f"logfile {out}")
    try:
        for e in events:
            mon.call("trace-event-set-state", name=e, enable=True)
        if args.log:
            mon.hmp(f"log {args.log}")
        time.sleep(args.seconds)
    except KeyboardInterrupt:
        pass
    finally:
        for e in events:
            mon.call("trace-event-set-state", name=e, enable=False)
        if args.log:
            mon.hmp(f"log {old[1]}")
        if old[0]:
            mon.hmp(f"logfile {old[0]}")
    lines = 0
    if os.path.exists(out):
        with open(out, "rb") as f:
            lines = sum(1 for _ in f)
    note(f"{lines} lines from {len(events)} events in {args.seconds:g} s")
    emit(args, {"file": out, "lines": lines, "events": len(events)}, out)
    return 0


def log_file(pid):
    """(-D file, -d items) QEMU was started with."""
    with open(f"/proc/{pid}/cmdline", "rb") as f:
        argv = f.read().decode(errors="replace").split("\0")
    pairs = dict(zip(argv, argv[1:]))
    path = pairs.get("-D")
    if path and not os.path.isabs(path):
        path = os.path.join(os.readlink(f"/proc/{pid}/cwd"), path)
    return path, pairs.get("-d", "none")
