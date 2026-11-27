#!/usr/bin/env python3
"""Build, install, launch and follow an SDK-free Objective-C app on a running Warwin phone."""

import argparse
from importlib import import_module
from pathlib import Path
import plistlib
import subprocess
import sys

TOOLS = Path(__file__).resolve().parent
WORKSPACE = TOOLS.parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(TOOLS))
sim = import_module("warwin-sim")


def run(script, *args):
    subprocess.run([sys.executable, "-B", "-u", str(script), *map(str, args)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vm", help="running VM name, bundle path, or run directory")
    parser.add_argument("--vsock", help="vphoned socket or tcp:HOST:PORT")
    parser.add_argument("--cid", type=int)
    parser.add_argument("--project", type=Path, default=TOOLS.parent / "examples/windows-objc-app",
                        help="directory with build.py and Info.plist (default: the UIKit sample)")
    parser.add_argument("--sdk", type=Path, help="override the generated SDK selected by guest build")
    parser.add_argument("--llvm-bin", type=Path, default=WORKSPACE / "toolchain/msys64/clang64/bin")
    parser.add_argument("--output-dir", type=Path, default=WORKSPACE / "build/windows-objc-app")
    parser.add_argument("--log-seconds", type=int,
                        help="collect this many seconds and exit; default: follow until Ctrl+C")
    parser.add_argument("--log-contains", help="show only log messages containing this text")
    args = parser.parse_args()
    if args.log_seconds is not None and args.log_seconds <= 0:
        parser.error("--log-seconds must be positive")
    try:
        target = sim.resolve(args)
        sdk = args.sdk or (WORKSPACE / "cache/ios-stubs" / target.version()["build"] / "SDK")
        project = args.project.resolve()
        output = args.output_dir.resolve()
        with (project / "Info.plist").open("rb") as file:
            info = plistlib.load(file)
        executable, bundle = info["CFBundleExecutable"], info["CFBundleIdentifier"]
        if Path(executable).name != executable or executable in ("", ".", ".."):
            raise ValueError(f"invalid CFBundleExecutable: {executable!r}")
        run(project / "build.py", "--sdk", sdk, "--llvm-bin", args.llvm_bin, "--output-dir", output)
        endpoint = ["--vsock", target.vsock] if target.vsock else ["--cid", target.cid]
        run(TOOLS / "install-ipa.py", output / f"{executable}.ipa", *endpoint)
        result = target.rpc("apps.launch", timeout=60, bundle_id=bundle)
        if not result["pid"] and not result.get("frontmost_verified"):
            raise RuntimeError(f"{bundle}: launch returned no running process; check guest crash reports and foreground")
        warning = f" (warning: {result['warning']})" if result.get("warning") else ""
        print(f"{bundle}: {result['pid']}{warning}", flush=True)
        logs = argparse.Namespace(**vars(args), process=executable, subsystem=None, level=None,
                                  contains=args.log_contains, follow=args.log_seconds is None,
                                  seconds=args.log_seconds or 2, json=False)
        # Reuse the verified endpoint while the independent log captures run. Launch comes first so
        # collection can start immediately; wait/inspect foreground separately with warwin-sim.
        logs.vm, logs.vsock, logs.cid = target.vm, target.vsock, target.cid
        sim.cmd_logs(logs)
    except KeyboardInterrupt:
        return 130
    except subprocess.CalledProcessError as exc:
        return exc.returncode
    except sim.FAILURES as exc:
        parser.exit(1, f"error: {exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
