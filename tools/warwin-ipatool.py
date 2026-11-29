#!/usr/bin/env python3
"""Search for iPhone apps or download an already-owned IPA with upstream ipatool."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

# The embedded Windows interpreter omits the script directory from sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from warwin_paths import APP, PACKAGED, TOOLS


EXE_NAME = "ipatool.exe" if os.name == "nt" else "ipatool"


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # Do not echo unexpected arguments (e.g. a mistaken credential flag).
        super().error("invalid arguments; use --help for usage")


def executable(path):
    # A batch file can be interpreted by cmd.exe even without shell=True.
    return ((os.name != "nt" or path.suffix.lower() == ".exe")
            and path.is_file() and os.access(path, os.X_OK))


def find_ipatool(explicit):
    if explicit is not None:
        path = explicit.expanduser().absolute()
        if not executable(path):
            raise FileNotFoundError(f"not an ipatool executable file: {path}")
        return path

    folders = [TOOLS]
    if PACKAGED:
        folders.append(APP)
    # Do not implicitly search the working directory for third-party software.
    folders.extend(path for entry in os.get_exec_path()
                   if (path := Path(entry.strip('"'))).is_absolute())
    for folder in folders:
        path = folder / EXE_NAME
        if executable(path):
            return path
    raise FileNotFoundError(f"{EXE_NAME} not found; install upstream ipatool and use --ipatool PATH, "
                            "place it beside Warwin or this helper, or add its folder to PATH")


def run_ipatool(tool, action, *args, stdout=subprocess.DEVNULL):
    # On Windows upstream uses an encrypted file keyring. It must prompt directly on the
    # console to unlock it; an argv flag or redirecting stdin would expose or block the prompt.
    result = subprocess.run([str(tool), action, "--platform", "iphone", *args],
                            stdout=stdout, encoding="utf-8", errors="replace")
    if result.returncode:
        raise RuntimeError(f"ipatool {action} failed (exit {result.returncode}); check upstream ipatool "
                           "directly in your own terminal")
    return result.stdout


def search(tool, term):
    output = run_ipatool(tool, "search", "--format", "json", "--", term, stdout=subprocess.PIPE)
    fields = ("name", "bundleID")
    for line in output.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        apps = record.get("apps") if isinstance(record, dict) else None
        if isinstance(apps, list) and all(isinstance(app, dict) and all(
                isinstance(app.get(field), str) for field in fields) for app in apps):
            # Print public search fields only, not the upstream diagnostic stream.
            return [{field: app[field] for field in fields} for app in apps]
    raise RuntimeError("ipatool did not return an app list; check upstream ipatool directly in your own terminal")


def download(tool, bundle_id, output):
    destination = output.expanduser().absolute()
    if destination.suffix.lower() != ".ipa":
        raise ValueError("--output must name an .ipa file")
    if os.path.lexists(destination):
        raise FileExistsError(f"output already exists: {destination}")
    # Publish only after upstream succeeds. Keep partial downloads out of the handoff path.
    with TemporaryDirectory(prefix=".warwin-ipatool-", dir=destination.parent) as folder:
        staged = Path(folder) / destination.name
        run_ipatool(tool, "download", f"--bundle-identifier={bundle_id}", "--output", str(staged))
        if not staged.is_file() or staged.stat().st_size == 0:
            raise RuntimeError("ipatool did not create a non-empty IPA")
        if os.name == "nt":
            staged.rename(destination)  # Windows rename will not replace an existing destination.
        else:
            os.link(staged, destination)  # Publish without overwriting on POSIX, too.
    return destination


def main(argv=None):
    parser = ArgumentParser(description=__doc__, allow_abbrev=False,
                            epilog="Log in separately by running upstream `ipatool auth login` in your own terminal.")
    parser.add_argument("--ipatool", type=Path, metavar="PATH", help="explicit upstream executable path")
    commands = parser.add_subparsers(dest="action", required=True)
    find = commands.add_parser("search", help="list matching iPhone apps by name and bundle ID", allow_abbrev=False)
    find.add_argument("term")
    fetch = commands.add_parser("download", help="download an already-owned iPhone IPA", allow_abbrev=False)
    fetch.add_argument("bundle_id")
    fetch.add_argument("--output", type=Path, required=True, help="new .ipa file in an existing directory")
    args = parser.parse_args(argv)

    try:
        tool = find_ipatool(args.ipatool)
        if args.action == "search":
            print(json.dumps(search(tool, args.term), indent=2))
        else:
            print(f"IPA ready for explicit installation: {download(tool, args.bundle_id, args.output)}")
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
