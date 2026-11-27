#!/usr/bin/env python3
"""Run Windows OpenSSH as root on a managed VM's booted SSH ramdisk."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

# The embedded Windows Python ignores the script directory on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from windows_vm import read_state, python_tool


def shell(args):
    state = read_state(args.run)
    mux_port = state["ports"].get("mux")
    if mux_port is None:
        raise ValueError("this VM was started without a mux daemon")
    proxy = subprocess.list2cmdline(list(map(str, python_tool("usbmux-connect.py", "proxy", 22))))
    proxy = proxy.replace("%", "%%")  # OpenSSH expands token escapes in ProxyCommand.
    env = dict(os.environ, USBMUXD_SOCKET_ADDRESS=f"127.0.0.1:{mux_port}",
               VPHONE_ECID=state["ecid"], SSH_ASKPASS_REQUIRE="force")
    ssh = args.ssh.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="ssh-", dir=state["run"]) as directory:
        if custom_askpass := os.environ.get("VPHONE_SSH_ASKPASS"):
            askpass = Path(custom_askpass).resolve(strict=True)
            if not askpass.is_file():
                raise ValueError("VPHONE_SSH_ASKPASS must name an executable helper")
        else:
            askpass = Path(directory) / "askpass.cmd"
            askpass.write_bytes(b"@echo off\r\necho alpine\r\n")
        env["SSH_ASKPASS"] = str(askpass)
        command = [ssh, "-F", "NUL", "-o", "StrictHostKeyChecking=no",
                   "-o", "UserKnownHostsFile=NUL", "-o", "GlobalKnownHostsFile=NUL",
                   "-o", f"ProxyCommand={proxy}", "-o", "NumberOfPasswordPrompts=1",
                   "-o", "ConnectTimeout=15", "-o", "PreferredAuthentications=password,keyboard-interactive",
                   "root@vphone", *args.remote_command]
        return subprocess.run(command, env=env).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    parser.add_argument("--ssh", type=Path, default=system32 / "OpenSSH/ssh.exe")
    parser.add_argument("run", type=Path, help="running VM's Windows harness run directory")
    parser.add_argument("remote_command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("native Windows OpenSSH is required")
    try:
        return shell(args)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"error: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "interrupted\n")


if __name__ == "__main__":
    sys.exit(main())
