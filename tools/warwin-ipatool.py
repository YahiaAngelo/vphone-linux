#!/usr/bin/env python3
"""Search for iPhone apps or download an already-owned IPA with upstream ipatool."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

# The embedded Windows interpreter omits the script directory from sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from warwin_paths import APP, PACKAGED, TOOLS


EXE_NAME = "ipatool.exe" if os.name == "nt" else "ipatool"


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # Do not echo unexpected arguments (e.g. a mistaken credential flag).
        super().error("invalid arguments; use --help for usage")


class IPAToolError(RuntimeError):
    def __init__(self, tool, action, returncode):
        super().__init__(f"ipatool {action} failed (exit {returncode}); check upstream ipatool "
                         "directly in your own terminal")
        self.tool = tool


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
        folders.append(APP / "tools/ipatool")
    # Do not implicitly search the working directory for third-party software.
    folders.extend(path for entry in os.get_exec_path()
                   if (path := Path(entry.strip('"'))).is_absolute())
    for folder in folders:
        path = folder / EXE_NAME
        if executable(path):
            return path
    raise FileNotFoundError(f"{EXE_NAME} not found; install upstream ipatool and use --ipatool PATH, "
                            "place it in Warwin's tools/ipatool folder or beside this helper, or add it to PATH")


def run_ipatool(tool, action, *args, stdout=subprocess.DEVNULL):
    # On Windows upstream uses an encrypted file keyring. It must prompt directly on the
    # console to unlock it; an argv flag or redirecting stdin would expose or block the prompt.
    result = subprocess.run([str(tool), action, "--platform", "iphone", *args],
                            stdout=stdout, encoding="utf-8", errors="replace")
    if result.returncode:
        raise IPAToolError(tool, action, result.returncode)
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


def publish_new(staged, destination):
    if os.name == "nt":
        staged.rename(destination)  # Windows rename will not replace an existing destination.
    else:
        os.link(staged, destination)  # Publish without overwriting on POSIX, too.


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
        publish_new(staged, destination)
    return destination


def ipa_name(bundle_id):
    name = f"{bundle_id}.ipa"
    # Bundle IDs are ASCII. Also reject Windows device names, even with an extension.
    if (len(name) > 255
            or not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*", bundle_id)
            or re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]",
                            bundle_id.partition(".")[0], re.IGNORECASE)):
        raise ValueError("ipatool returned a bundle identifier that cannot safely name an IPA")
    return name


def display_text(value):
    # The App Store supplies these fields; do not let them control the console.
    return "".join(char if char.isprintable() else " " for char in value)


def submit_install_request(request, ipa):
    # The current monitor owns this directory; never recreate it after the run ends.
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=request.parent,
                              prefix=".warwin-store-", suffix=".tmp", delete=False)
    staged = Path(temp.name)
    try:
        with temp:
            json.dump(str(ipa), temp, ensure_ascii=False)
        publish_new(staged, request)
    finally:
        staged.unlink(missing_ok=True)


def wait_to_close():
    if sys.stdin.isatty():
        try:
            input("Press Enter to close this window...")
        except (EOFError, KeyboardInterrupt):
            pass


def store(tool, output_dir, install_request):
    if not install_request.is_absolute():
        raise ValueError("--install-request must be an absolute path")

    print("Warwin App Store — download apps you already own.")
    while term := input("Search for an iPhone app (Enter to cancel): ").strip():
        print("Searching the App Store...", flush=True)
        apps = search(tool, term)
        if apps:
            break
        print("No matching apps.")
    else:
        return

    for index, app in enumerate(apps, start=1):
        print(f"  {index}. {display_text(app['name'])} ({display_text(app['bundleID'])})")

    while selection := input(f"Choose an app (1–{len(apps)}, Enter to cancel): ").strip():
        try:
            index = int(selection)
        except ValueError:
            index = 0
        if 1 <= index <= len(apps):
            break
        print(f"Enter a number from 1 to {len(apps)}.")
    else:
        return

    bundle_id = apps[index - 1]["bundleID"]
    name = ipa_name(bundle_id)
    output_dir = output_dir.expanduser().absolute()
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {bundle_id} using your existing license...", flush=True)
    ipa = download(tool, bundle_id, output_dir / name)
    print(f"Saved IPA: {ipa}")
    print("Use the App Store instead for apps that require App Store installation.")
    answer = input("If this IPA is authorized and compatible for local installation on this phone, "
                   "type yes to submit it for installation (Enter to skip): ")
    if answer.strip().casefold() == "yes":
        submit_install_request(install_request, ipa)
        print("Install request submitted for this run.")
        wait_to_close()


def run_store(explicit, output_dir, install_request):
    try:
        store(find_ipatool(explicit), output_dir, install_request)
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Warwin App Store: {exc}", file=sys.stderr)
        if isinstance(exc, IPAToolError):
            # ipatool uses the same exit code for missing sessions and other failures.
            tool = str(exc.tool).replace("'", "''")
            print("If you have no upstream session, run this directly in your own PowerShell:\n"
                  f"& '{tool}' auth login", file=sys.stderr)
        wait_to_close()
        raise SystemExit(1) from None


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
    wizard = commands.add_parser("store", help="interactively find and download an owned iPhone IPA",
                                 allow_abbrev=False)
    wizard.add_argument("--output-dir", type=Path, required=True, metavar="PATH",
                        help="host directory for downloaded IPAs")
    wizard.add_argument("--install-request", type=Path, required=True, metavar="PATH",
                        help="absolute request file for the current Warwin run")
    args = parser.parse_args(argv)

    if args.action == "store":
        run_store(args.ipatool, args.output_dir, args.install_request)
        return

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
