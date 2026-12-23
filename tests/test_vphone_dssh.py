"""`vphone ssh` without a phone."""
import os
import plistlib
import shlex
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import vphone_ssh as ssh  # noqa: E402
from vphone_guest import GuestError, OldDaemon  # noqa: E402

JB = "/var/containers/Bundle/Application/.jbroot-1"


class Phone:
    cid, stalls = 7, 0

    def __init__(self, files=(), root=None):
        self.files, self.root, self.modes, self.ran = dict(files), root, {}, []

    def rpc(self, method, timeout=60, /, **p):
        if method == "bootstrap.install":
            if self.stalls:
                self.stalls -= 1
                raise GuestError("NSURLErrorDomain Code=-1001 The request timed out.")
            self.root = JB
            app = f"{JB}/Applications/irisin.app"
            self.files |= {f"{JB}/usr/bin/irisin-cli": b"", f"{app}/Info.plist": plistlib.dumps(
                {"IrisinCurrentArchitecture": "iphoneos-arm64e"}), f"{app}/default-list-iphoneos-arm64e.plist":
                plistlib.dumps([{"source": "https://a"}, {"source": "https://old", "maximumSystemVersion": 26}])}
        if method == "files.chmod":
            self.modes[p["path"]] = p["mode"]
        return {"bootstrap.inspect": {"jbroot": self.root}, "device.info": {"ios_version": "27.0"}}.get(method, {})

    def exists(self, path): return path in self.files
    def download(self, path): return self.files[path]
    def upload(self, data, path): self.files[path] = data
    def mkdir(self, path): pass

    def run(self, argv, timeout=0):
        self.ran.append(argv)
        self.files[f"{JB}/usr/sbin/sshd"] = b""
        return {"status": 0}


class Ssh(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        with open(os.path.join(d.name, "k.pub"), "w") as f:
            f.write("ssh-ed25519 AAAA vphone\n")
        for m in (mock.patch.object(ssh, "keys", lambda: (d.name, os.path.join(d.name, "k"))),
                  mock.patch.object(ssh, "say", lambda text: None)):
            m.start()
            self.addCleanup(m.stop)

    def args(self, **kw):
        return SimpleNamespace(**{"setup": False, "config": False, "user": "root", "args": []} | kw)

    def test_needs_setup(self):
        with self.assertRaisesRegex(GuestError, "--setup"):
            ssh.cmd_ssh(Phone(), self.args())

    def test_an_old_vphoned_installs_nothing(self):
        g = Phone()
        with mock.patch.object(g, "rpc", side_effect=lambda m, *a, **k: Phone.rpc(g, m, *a, **k) if m != "script.eval"
                               else (_ for _ in ()).throw(OldDaemon("old"))), self.assertRaises(OldDaemon):
            ssh.cmd_ssh(g, self.args(setup=True))
        self.assertIsNone(g.root)

    def test_setup(self):
        g = Phone()
        g.stalls = 2
        self.assertEqual(ssh.cmd_ssh(g, self.args(setup=True)), 0)
        self.assertEqual(g.ran, [[f"{JB}/usr/bin/irisin-cli", "install", "-y", "--bootstrap-install",
                                  "--repository", "https://a", "owngoal-bootstrap-vphone"]])
        for home in ("root", "mobile"):
            self.assertEqual(g.files[f"{JB}/var/{home}/.ssh/authorized_keys"], b"ssh-ed25519 AAAA vphone\n")
            self.assertEqual(g.modes[f"{JB}/var/{home}/.ssh"], "700")

    def test_keeps_other_keys_and_passes_the_command(self):
        keys = f"{JB}/var/root/.ssh/authorized_keys"
        g = Phone({f"{JB}/usr/sbin/sshd": b"", keys: b"ssh-rsa mine"}, JB)
        with mock.patch.object(ssh.subprocess, "run", return_value=SimpleNamespace(returncode=5)) as run:
            self.assertEqual(ssh.cmd_ssh(g, self.args(args=["--", "ls", "-l"])), 5)
            self.assertEqual(ssh.cmd_ssh(g, self.args()), 5)
        self.assertEqual(g.files[keys], b"ssh-rsa mine\nssh-ed25519 AAAA vphone\n")
        argv = run.call_args_list[0][0][0]
        self.assertEqual(argv[-3:], ["root@vphone", "ls", "-l"])
        proxy = next(a for a in argv if a.startswith("ProxyCommand="))
        self.assertEqual(shlex.split(proxy.split("=", 1)[1])[-4:], ["tunnel", "--cid", "7", "22"])


if __name__ == "__main__":
    unittest.main()
