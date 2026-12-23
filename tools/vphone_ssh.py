"""`vphone ssh`: SSH and scp into the phone, over vphoned's own channel.

--setup installs the RootHide package environment (vphoned's `bootstrap.install`, which
fetches Irisin) and in it OwnGoal's `owngoal-bootstrap-vphone`: bash, apt, OpenSSH and the
usual tools. Nothing listens on this PC: each connection goes through `vphone tunnel 22`.
"""
import os
import plistlib
import re
import select
import shlex
import shutil
import subprocess
import sys
import threading

from vphone_guest import GuestError, WebSocket

PACKAGES = ["owngoal-bootstrap-vphone"]
NETWORK = re.compile(r"timed out|connection (was )?(lost|reset)|NSURLErrorDomain|offline", re.I)
HERE = os.path.dirname(os.path.abspath(__file__))


def say(text):
    print(text, file=sys.stderr, flush=True)


def keys():
    """This tool's own key pair: (directory, private key)."""
    base = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "vphone", "ssh")
    key = os.path.join(base, "id_ed25519")
    if not os.path.exists(key):
        if not shutil.which("ssh-keygen"):
            raise GuestError("this PC has no ssh-keygen: install OpenSSH")
        os.makedirs(base, mode=0o700, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "vphone", "-f", key], check=True)
    return base, key


def root_of(guest):
    """The package environment's directory in the phone, or None."""
    return guest.rpc("bootstrap.inspect").get("jbroot") or None


def sshd_of(guest, root):
    path = f"{root}/usr/sbin/sshd"
    return path if guest.exists(path) else None


def repositories(guest, root):
    """The package sources Irisin recommends for this iOS version (as vphoned picks them)."""
    app = f"{root}/Applications/irisin.app"
    arch = plistlib.loads(guest.download(f"{app}/Info.plist"))["IrisinCurrentArchitecture"]
    major = int(str(guest.rpc("device.info").get("ios_version", "0")).split(".")[0] or 0)
    for name in ("default-list-managed", f"default-list-{arch}"):
        path = f"{app}/{name}.plist"
        entries = plistlib.loads(guest.download(path)) if guest.exists(path) else []
        if entries:
            return pick(entries, major)
    raise GuestError("Irisin recommends no package sources for this phone")


def pick(entries, major):
    return [e["source"] for e in entries if e.get("source")
            and not (major and major < e.get("minimumSystemVersion", 0))
            and not (major and major > e.get("maximumSystemVersion", 1 << 30))]


def retried(work, attempts=4):
    """WORK again when a download in the phone timed out or was cut off."""
    for left in range(attempts - 1, -1, -1):
        try:
            return work()
        except GuestError as e:
            if not left or not NETWORK.search(str(e)):
                raise
            say("  the download was interrupted; trying again")
    return None


def with_progress(guest, work):
    """Run WORK, showing vphoned's bootstrap progress meanwhile."""
    done, last = threading.Event(), [None]

    def watch():
        while not done.wait(5):
            try:
                p = guest.rpc("bootstrap.status")
            except (GuestError, OSError):
                continue
            p = p.get("bootstrap", p)
            text = p.get("phase")
            if p.get("total_bytes"):
                text = f"{text} {100 * p.get('downloaded_bytes', 0) // p['total_bytes']}%"
            if text and text != last[0]:
                last[0] = text
                say(f"  {text}")

    threading.Thread(target=watch, daemon=True).start()
    try:
        return work()
    finally:
        done.set()


def setup(guest):
    root = root_of(guest)
    if not root:
        say("installing the package environment (the phone downloads it)")
        retried(lambda: with_progress(guest, lambda: guest.rpc("bootstrap.install", 900, layout="roothide")))
        root = root_of(guest)
        if not root:
            raise GuestError("the package environment did not install")
    if not sshd_of(guest, root):
        say("installing bash, apt, OpenSSH and the usual tools: this takes several minutes")
        cli = f"{root}/usr/bin/irisin-cli"
        if not guest.exists(cli):
            raise GuestError("this package environment has no irisin-cli: install "
                             "'OwnGoal Bootstrap for vphone' in the phone's Irisin app")
        argv = [cli, "install", "-y", "--bootstrap-install"]
        for r in repositories(guest, root):
            argv += ["--repository", r]
        retried(lambda: install_packages(guest, root, argv + PACKAGES))
    return root


def install_packages(guest, root, argv):
    r = guest.run(argv, timeout=1800)
    if r.get("status") != 0 or not sshd_of(guest, root):
        tail = ((r.get("stdout") or "") + (r.get("stderr") or "")).strip().splitlines()[-8:]
        raise GuestError("the packages did not install:\n  " + "\n  ".join(tail))


def authorize(guest, root, public):
    """Let this tool's key in, for root and mobile, keeping the keys already there."""
    for home, owner in ((f"{root}/var/root", 0), (f"{root}/var/mobile", 501)):
        path = f"{home}/.ssh/authorized_keys"
        have = guest.download(path).decode(errors="replace") if guest.exists(path) else ""
        if public in have:
            continue
        guest.mkdir(f"{home}/.ssh")
        guest.upload((have.rstrip("\n") + "\n" if have else "").encode() + public.encode() + b"\n", path)
        for p, mode in ((f"{home}/.ssh", "700"), (path, "600")):
            guest.rpc("files.chmod", path=p, mode=mode)
            guest.rpc("files.chown", path=p, owner=f"{owner}:{owner}")


def options(guest, key):
    """ssh's options for this phone."""
    proxy = shlex.join([sys.executable, os.path.join(HERE, "vphone_dev.py"), "tunnel", "--cid", str(guest.cid), "22"])
    return {"ProxyCommand": proxy.replace("%", "%%"), "IdentityFile": key, "IdentitiesOnly": "yes",
            "HostKeyAlias": f"vphone-{guest.cid}",
            # A reset or new phone on the same CID has another key, and with an old one on file ssh
            # warns of an attack and refuses forwarding. The channel never leaves this PC.
            "UserKnownHostsFile": "/dev/null", "StrictHostKeyChecking": "no", "LogLevel": "ERROR"}


def cmd_ssh(guest, args):
    _, key = keys()
    root = root_of(guest)
    if not root or not sshd_of(guest, root):
        guest.rpc("script.eval", source="1")    # an old vphoned lacks it: say so before installing anything
        if not args.setup:
            raise GuestError("this phone has no SSH server yet; install one with: vphone ssh --setup")
        root = setup(guest)
    with open(key + ".pub") as f:
        authorize(guest, root, f.read().strip())
    opts = options(guest, key)
    if args.config:
        print(f"Host vphone\n  HostName vphone\n  User {args.user}\n"
              + "\n".join(f"  {k} {v}" for k, v in opts.items()))
        return 0
    if args.setup and not args.args:
        say("SSH is ready: 'vphone ssh', or 'vphone ssh --config >> ~/.ssh/config' for ssh and scp")
        return 0
    rest = args.args[1:] if args.args[:1] == ["--"] else args.args
    argv = ["ssh"]
    for k, v in opts.items():
        argv += ["-o", f"{k}={v}"]
    return subprocess.run([*argv, f"{args.user}@vphone", *rest]).returncode


def cmd_tunnel(guest, args):
    """stdin/stdout to a TCP port of the phone."""
    ws, out, reading = guest.websocket(f"/v1/ports/{args.port}"), sys.stdout.buffer, True
    try:
        while True:
            for op, data in ws.messages():
                if op == WebSocket.CLOSE:
                    return 0
                out.write(data)
                out.flush()
            ready, _, _ = select.select([ws, 0] if reading else [ws], [], [])
            if 0 in ready:
                data = os.read(0, 1 << 16)
                if not data:
                    return 0
                ws.send(data)
            if ws in ready and not ws.feed():
                return 0
    except OSError:
        return 1
    finally:
        ws.close()
