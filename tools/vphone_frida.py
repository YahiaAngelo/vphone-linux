"""vphone frida: Frida's server in the phone, reached over vsock.

The server comes from Frida's own release for the version of the frida tools on this PC,
goes to a directory of its own in the phone and lives as long as this command.
"""
import hashlib
import io
import json
import lzma
import os
import shlex
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.request

from vphone_guest import GuestError

RELEASES = "https://api.github.com/repos/frida/frida/releases/tags/"
GUEST = "/var/root/Library/Caches/vphone-frida"
FILES = {"usr/sbin/frida-server": "usr/sbin/frida-server",
         "usr/lib/frida-1.0/frida-agent.dylib": "usr/lib/frida-1.0/frida-agent.dylib"}


def cache():
    return os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "vphone", "frida")


def host_tool(name):
    own = os.path.join(cache(), "venv", "bin", name)
    return own if os.path.exists(own) else shutil.which(name)


def install_host_tools(note):
    venv = os.path.join(cache(), "venv")
    note(f"installing frida-tools into {venv}")
    subprocess.run(["python3", "-m", "venv", venv], check=True)
    subprocess.run([os.path.join(venv, "bin", "pip"), "-q", "install", "--disable-pip-version-check",
                    "frida-tools"], check=True)


def deb_files(data):
    """{name: bytes} of the FILES in a .deb."""
    if data[:8] != b"!<arch>\n":
        raise GuestError("Frida's package is not a .deb")
    at = 8
    while at + 60 <= len(data):
        name, size = data[at:at + 16].decode().strip().rstrip("/"), int(data[at + 48:at + 58])
        body = data[at + 60:at + 60 + size]
        at += 60 + size + (size & 1)
        if name == "data.tar.xz":
            with tarfile.open(fileobj=io.BytesIO(lzma.decompress(body))) as tar:
                members = {m.name.removeprefix("./"): m for m in tar.getmembers() if m.isfile()}
                missing = [n for n in FILES if n not in members]
                if missing:
                    raise GuestError(f"Frida's package has no {missing[0]}")
                return {n: tar.extractfile(members[n]).read() for n in FILES}
    raise GuestError("Frida's package has no data.tar.xz")


def server_files(version, note):
    """Paths on this PC of the server and its agent, fetched once per version."""
    where = os.path.join(cache(), version)
    paths = {n: os.path.join(where, os.path.basename(n)) for n in FILES}
    if all(os.path.exists(p) for p in paths.values()):
        return paths
    ask = urllib.request.Request(RELEASES + version, headers={"User-Agent": "vphone"})
    with urllib.request.urlopen(ask, timeout=30) as r:
        assets = {a["name"]: a for a in json.load(r)["assets"]}
    name = f"frida_{version}_iphoneos-arm.deb"
    if name not in assets:
        raise GuestError(f"Frida {version} has no {name}")
    note(f"downloading {name} ({assets[name]['size'] >> 20} MiB)")
    ask = urllib.request.Request(assets[name]["browser_download_url"], headers={"User-Agent": "vphone"})
    with urllib.request.urlopen(ask, timeout=300) as r:
        data = r.read()
    digest = assets[name].get("digest") or ""
    if digest != "sha256:" + hashlib.sha256(data).hexdigest():
        raise GuestError(f"{name}: its SHA-256 is not the one GitHub lists")
    os.makedirs(where, exist_ok=True)
    for n, body in deb_files(data).items():
        with open(paths[n] + ".part", "wb") as f:
            f.write(body)
        os.replace(paths[n] + ".part", paths[n])
    return paths


class Server:
    def __init__(self, guest, version, note):
        base = f"{GUEST}/{version}"
        paths = server_files(version, note)
        have = guest.exists(base + "/ready")
        if not have:
            note("copying Frida's server to the phone")
            for n in paths:
                guest.mkdir(f"{base}/{os.path.dirname(n)}")
            for n, path in paths.items():
                with open(path, "rb") as f:
                    guest.upload(f.read(), f"{base}/{n}")
                guest.rpc("files.chmod", path=f"{base}/{n}", mode="755")
            guest.upload(b"1", f"{base}/ready")
        self.port, self.text = 27042, b""
        self.ended = threading.Event()
        self.ws = guest.websocket("/v1/shell?program=repl&cols=400&rows=50")
        threading.Thread(target=self.read, daemon=True).start()
        self.expect(b"probe>", 15)
        self.ws.send(f"proc.run({json.dumps(base + '/usr/sbin/frida-server')},['-l','127.0.0.1:{self.port}'],'')\r".encode())
        for _ in range(40):
            if b'"status":' in self.text:
                raise GuestError("frida-server ended: "
                                 + self.text.split(b'"status":')[-1][:600].decode(errors="replace"))
            if self.listening(guest):
                return
            time.sleep(0.5)
        raise GuestError("frida-server does not answer")

    def listening(self, guest):
        try:
            ws = guest.websocket(f"/v1/ports/{self.port}")
        except GuestError:
            return False
        try:
            ws.send(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            ws.sock.settimeout(3)
            while ws.feed():
                for op, _ in ws.messages():
                    return op == ws.BINARY
        except OSError:
            pass
        finally:
            ws.close()
        return False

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

    def close(self, guest):
        for p in guest.rpc("processes.list").get("processes", []):
            if (p.get("executable") or "").startswith(GUEST):
                try:
                    guest.rpc("processes.kill", pid=p["pid"], force=True)
                except GuestError:
                    pass
        self.ws.close()


def cmd_frida(guest, args):
    from vphone_dev import forward, note

    if not host_tool("frida"):
        if not args.setup:
            raise GuestError("frida is not installed on this PC: vphone frida --setup installs it "
                             "for vphone alone, or use pipx install frida-tools")
        install_host_tools(note)
    frida = host_tool("frida")
    version = subprocess.run([frida, "--version"], capture_output=True, text=True, check=True).stdout.strip()
    server = Server(guest, version, note)
    try:
        port = forward(guest, args.port or 0, server.port)
        address = f"127.0.0.1:{port}"
        rest = args.args[1:] if args.args[:1] == ["--"] else args.args
        if not rest:
            note(f"Frida {version} is up: use any Frida tool with -H {address}")
            note(f"for example: {shlex.quote(host_tool('frida-ps') or 'frida-ps')} -H {address} -a      (ctrl-C here ends it)")
            server.ended.wait()
            return 0
        tool = rest.pop(0) if rest[0].startswith("frida") else "frida"
        path = host_tool(tool)
        if not path:
            raise GuestError(f"no {tool} on this PC")
        return subprocess.run([path, "-H", address, *rest]).returncode
    except KeyboardInterrupt:
        return 0
    finally:
        server.close(guest)
