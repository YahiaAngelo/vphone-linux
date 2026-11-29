#!/usr/bin/env python3
"""Search for iPhone apps or download an already-owned IPA with upstream ipatool."""
import argparse
import getpass
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.request import urlopen
import warnings

# The embedded Windows interpreter omits the script directory from sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from warwin_paths import APP, PACKAGED, TOOLS


EXE_NAME = "ipatool.exe" if os.name == "nt" else "ipatool"
STORE_VERSION = "2.8.1"
STORE_RELEASE = f"ipatool-{STORE_VERSION}-windows-amd64"
STORE_URL = f"https://github.com/majd/ipatool/releases/download/v{STORE_VERSION}/{STORE_RELEASE}.tar.gz"
STORE_ARCHIVE_SHA256 = "a8ccd8075bc083f99caa49976997860ba5e0e3e8f76b450360cd805262542e97"
STORE_EXE_SHA256 = "1c8145d4b39ff993ebce7cf832d5504ed563cc1526bb21ef5cef27d28aceb2dd"
STORE_ARCHIVE_MEMBER = f"bin/{STORE_RELEASE}.exe"
STORE_TERMS_EXE = "ipatool-terms.exe"
STORE_TERMS_SHA256 = "f7603094321490384247ec7e52dc32413b3175df3243be1788a792392b0671dd"
APPLE_TERMS_INDEX = "https://www.apple.com/legal/internet-services/itunes/ww/"

# Exact JSON error values from v2.8.1 and its file-keyring dependencies.
ACCOUNT_MISSING = "failed to get account: failed to get item: The specified item could not be found in the keyring"
KEYRING_UNLOCK_FAILED = "failed to get account: failed to get item: aes.KeyUnwrap(): integrity check failed."
LICENSE_REQUIRED = "license is required"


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
        raise RuntimeError(f"ipatool {action} failed (exit {result.returncode}); check upstream ipatool "
                           "directly in your own terminal")
    return result.stdout


def search(tool, term):
    output = run_ipatool(tool, "search", "--format", "json", "--", term, stdout=subprocess.PIPE)
    records = []
    for line in output.splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return app_list(records)


def app_list(records, *, include_price=False):
    fields = ("name", "bundleID", "price") if include_price else ("name", "bundleID")
    for record in records:
        apps = record.get("apps") if isinstance(record, dict) else None
        if isinstance(apps, list) and all(isinstance(app, dict) and all(
                isinstance(app.get(field), str) for field in ("name", "bundleID")) for app in apps):
            # Return public catalog fields only, not the upstream diagnostic stream.
            return [{field: app.get(field) for field in fields} for app in apps]
    raise RuntimeError("ipatool did not return an app list.")


def publish_new(staged, destination):
    if os.name == "nt":
        staged.rename(destination)  # Windows rename will not replace an existing destination.
    else:
        os.link(staged, destination)  # Publish without overwriting on POSIX, too.


def file_sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def install_store_ipatool(destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".warwin-ipatool-", dir=destination.parent) as folder:
        archive = Path(folder) / "release.tar.gz"
        staged = Path(folder) / destination.name
        try:
            with urlopen(STORE_URL, timeout=30) as response, archive.open("xb") as target:
                shutil.copyfileobj(response, target)
        except (OSError, HTTPException):
            raise RuntimeError("Could not download ipatool from GitHub. Check your connection and try again.") from None

        if file_sha256(archive) != STORE_ARCHIVE_SHA256:
            raise RuntimeError("The downloaded ipatool archive did not pass its SHA-256 check.")

        # The official archive contains exactly one ordinary file. Never use archive paths on disk.
        with tarfile.open(archive, "r:gz") as release:
            members = release.getmembers()
            if (len(members) != 1 or members[0].name != STORE_ARCHIVE_MEMBER
                    or members[0].type != tarfile.REGTYPE or members[0].size == 0):
                raise RuntimeError("The verified ipatool archive has an unexpected layout.")
            with release.extractfile(members[0]) as source, staged.open("xb") as target:
                shutil.copyfileobj(source, target)

        if file_sha256(staged) != STORE_EXE_SHA256:
            raise RuntimeError("The extracted ipatool executable did not pass its SHA-256 check.")
        publish_new(staged, destination)


def can_install_store_ipatool():
    return os.name == "nt" and platform.machine().lower() in ("amd64", "x86_64")


def find_store_ipatool(explicit):
    # Store sends hidden credentials. Only trust the pinned executable, never look on PATH.
    folder = APP / "tools/ipatool"
    if explicit is None:
        reviewed = folder / STORE_TERMS_EXE
        if os.path.lexists(reviewed):
            if not executable(reviewed) or file_sha256(reviewed) != STORE_TERMS_SHA256:
                raise RuntimeError("The App Store terms preview failed its SHA-256 check. "
                                   "Reinstall the verified build or move it aside to use official ipatool.")
            return reviewed
    candidate = explicit.expanduser().absolute() if explicit is not None else folder / EXE_NAME
    if explicit is not None or os.path.lexists(candidate):
        if not executable(candidate) or file_sha256(candidate) != STORE_EXE_SHA256:
            raise RuntimeError(f"App Store requires official ipatool v{STORE_VERSION}. "
                               f"Move the unverified file at {candidate} aside and reopen App Store, "
                               "or select the official executable with --ipatool.")
        return candidate

    if not can_install_store_ipatool():
        raise RuntimeError("Warwin can set up ipatool for App Store only on Windows x64.")

    while True:
        answer = store_prompt(f"Set up App Store (verified ipatool v{STORE_VERSION}) [y/N]").strip().casefold()
        if answer in ("", "n", "no"):
            return None
        if answer in ("y", "yes"):
            break
        store_line("!", "Enter y or n.")
    store_line("i", "Downloading the verified Store helper…")
    install_store_ipatool(candidate)
    return candidate


def download(tool, bundle_id, output):
    return staged_download(output, lambda staged: run_ipatool(
        tool, "download", f"--bundle-identifier={bundle_id}", "--output", str(staged)))


def staged_download(output, fetch):
    destination = output.expanduser().absolute()
    if destination.suffix.lower() != ".ipa":
        raise ValueError("--output must name an .ipa file")
    if os.path.lexists(destination):
        raise FileExistsError(f"output already exists: {destination}")
    # Publish only after upstream succeeds. Keep partial downloads out of the handoff path.
    with TemporaryDirectory(prefix=".warwin-ipatool-", dir=destination.parent) as folder:
        staged = Path(folder) / destination.name
        fetch(staged)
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


def store_color(text, rgb, stream=None):
    stream = sys.stdout if stream is None else stream
    return f"\x1b[38;2;{rgb}m{text}\x1b[0m" if stream.isatty() else text


def store_line(mark, text, *, stream=None):
    colors = {"i": "127;174;255", "*": "120;220;150", "!": "250;204;90"}
    print(f"  {store_color(f'[{mark}]', colors[mark], stream)} {text}", file=stream, flush=True)


def store_prompt(label):
    return input(f"  {store_color(label, '127;174;255')}: ")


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


def wait_to_return():
    if sys.stdin.isatty():
        try:
            store_prompt("Enter to return")
        except (EOFError, KeyboardInterrupt):
            pass


def store_credentials():
    if os.name == "nt":
        import ipatool_credentials
        return ipatool_credentials
    return None


def command_failure(records):
    # Only classify upstream's final structured error. Do not display it: it can include account metadata.
    return next((record.get("error") for record in reversed(records)
                 if record.get("success") is False), None)


def license_failure(records):
    # Match known ipatool errors but never print server text, verbose metadata, or URLs
    # from the response. Some failures contain cookies or account details.
    error = command_failure(records)
    detail = error.casefold() if isinstance(error, str) else ""
    if detail.endswith("account not in this store"):
        return ("STORE-REGION: The account's saved App Store region was rejected. "
                "Use a build of ipatool with the upstream storefront fix (issue #666); "
                "do not change the account's country just to work around this error.")
    if detail.endswith("app store terms were not accepted"):
        return "STORE-TERMS: You did not accept the updated App Store terms."
    if "failed to accept app store terms:" in detail:
        return ("STORE-TERMS: ipatool could not complete Apple's terms check. "
                "No free license was confirmed; complete any account prompts Apple shows before retrying.")
    if ("unsupported import dyld_lazy_load" in detail and "amsopenurl" in detail):
        return ("STORE-REVIEW: ipatool could not open an App Store dialog. Pending terms are a known "
                "cause (issue #665). On this PC, sign in at music.apple.com or tv.apple.com with the "
                "same account, complete any prompts Apple presents, then retry in Warwin.")
    if detail.endswith("purchasing paid apps is not supported"):
        return "STORE-PAID: The App Store lookup did not confirm a free app. Warwin will not buy it."
    if detail.endswith("subscription required"):
        return "STORE-SUBSCRIPTION: Apple requires a subscription. Warwin will not start one."
    if detail.endswith("your account is disabled."):
        return "STORE-ACCOUNT: Apple reports that this account is disabled. Contact Apple Support."
    if detail.endswith("password token is expired"):
        return "STORE-SESSION: ipatool could not refresh the App Store session. Sign in again with ipatool."
    return ("STORE-UNKNOWN: ipatool did not provide a recognized reason. "
            "Check for incomplete Apple Account setup at music.apple.com or tv.apple.com. "
            "The iPhone is not required to check account setup.")


def command_succeeded(records):
    return any(record.get("success") is True for record in records)


def hidden_input(label):
    if not sys.stdin.isatty():
        raise RuntimeError("Hidden input requires an interactive terminal.")
    # Never fall back to an echoed read when the terminal cannot hide input.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(label) or None
        except getpass.GetPassWarning:
            raise RuntimeError("Hidden input is unavailable in this terminal.") from None


class StoreSession:
    def __init__(self, tool):
        self.tool = tool
        self.credentials = store_credentials()
        self.passphrase = None
        self.used_passphrase = False
        if self.credentials is not None:
            try:
                self.passphrase = self.credentials.load()
            except OSError:
                store_line("!", "Could not read the saved keyring passphrase.", stream=sys.stderr)
        self.remembered = self.passphrase is not None

    def prompt(self, kind):
        if kind == "keyring":
            self.used_passphrase = True
            if self.passphrase is None:
                self.passphrase = hidden_input("  Local keyring passphrase (not your Apple password): ")
            return self.passphrase
        return hidden_input({
            "account": "  Apple Account email or phone: ",
            "password": "  Apple Account password: ",
            "code": "  Verification code: ",
        }[kind])

    def run(self, *args):
        from ipatool_terminal import run

        def prompt(kind):
            if kind.startswith("terms:"):
                if args[0] != "purchase" or self.tool.name != STORE_TERMS_EXE:
                    raise RuntimeError("ipatool unexpectedly requested App Store terms acceptance.")
                _, country, version = kind.split(":")
                store_line("!", f"Apple’s terms changed ({country}, v{version}). Review for your region:")
                print(f"      {APPLE_TERMS_INDEX}")
                answer = store_prompt("Type ACCEPT to submit acceptance to Apple (Enter cancels)")
                return "ACCEPT" if answer.strip() == "ACCEPT" else ""
            # Account credentials belong to explicit sign-in, never to search or commerce operations.
            if kind != "keyring" and args[:2] != ("auth", "login"):
                raise RuntimeError("ipatool unexpectedly requested Apple Account credentials.")
            return self.prompt(kind)

        while True:
            self.used_passphrase = False
            code, records = run(self.tool, args, prompt)
            if not code or command_failure(records) != KEYRING_UNLOCK_FAILED:
                return code, records
            if not (self.remembered and self.used_passphrase):
                raise RuntimeError("Could not unlock the local ipatool keyring. Check the passphrase and try again.")
            store_line("!", "The remembered passphrase did not unlock the keyring.")
            # Retry without the saved value, but do not delete it (an integrity failure can also be corruption).
            self.passphrase = None
            self.remembered = False

    def auth_info(self):
        code, records = self.run("auth", "info", "--format", "json")
        if code and command_failure(records) == ACCOUNT_MISSING:
            return False
        if not code and command_succeeded(records):
            return True
        raise RuntimeError("Could not read the local ipatool session. If a remembered passphrase may be stale, "
                           "reopen App Store and enter /forget, then retry.")

    def ensure_account(self):
        if not self.auth_info():
            store_line("i", "ipatool saves your Apple password in its encrypted keyring.")
            answer = store_prompt("Sign in to App Store [y/N]")
            if answer.strip().casefold() not in ("y", "yes"):
                raise EOFError
            code, records = self.run("auth", "login", "--format", "json")
            if code or not command_succeeded(records):
                raise RuntimeError("Apple Account sign-in did not complete. Check your sign-in details and connection, "
                                   "then try again.")
            # Login writes a new session. Verify it can actually be unlocked before offering to save anything.
            if not self.auth_info():
                raise RuntimeError("ipatool did not create a usable App Store session.")

        if self.credentials is not None and not self.remembered and self.used_passphrase and self.passphrase is not None:
            answer = store_prompt("Save the local passphrase in Windows Credential Manager [y/N]")
            if answer.strip().casefold() in ("y", "yes"):
                try:
                    self.credentials.save(self.passphrase)
                except OSError:
                    store_line("!", "Could not save the local passphrase.", stream=sys.stderr)


def store(explicit, output_dir, install_request):
    if not install_request.is_absolute():
        raise ValueError("--install-request must be an absolute path")

    print(f"\n  {store_color('App Store', '127;174;255')}\n")
    session = None
    while term := store_prompt("Search (Enter to exit; /forget clears saved passphrase)").strip():
        if term.casefold() == "/forget":
            credentials = store_credentials()
            if credentials is not None:
                try:
                    credentials.forget()
                except OSError:
                    raise RuntimeError("Could not forget the passphrase in Windows Credential Manager.") from None
                store_line("*", "Saved passphrase cleared; not signed out.")
            else:
                store_line("!", "Saving a passphrase is available only on Windows.")
            wait_to_return()
            return
        if session is None:
            tool = find_store_ipatool(explicit)
            if tool is None:
                return
            session = StoreSession(tool)
            session.ensure_account()
        store_line("i", "Searching…")
        code, records = session.run("search", "--platform", "iphone", "--format", "json", "--", term)
        if code:
            raise RuntimeError("Could not search the App Store. Check your connection and try again.")
        apps = app_list(records, include_price=True)
        if apps:
            break
        store_line("!", "No results.")
    else:
        return

    for index, app in enumerate(apps, start=1):
        print(f"  {store_color(f'{index}.', '127;174;255')} "
              f"{display_text(app['name'])} ({display_text(app['bundleID'])})")

    while selection := store_prompt(f"Choose 1–{len(apps)} (Enter cancels)").strip():
        try:
            index = int(selection)
        except ValueError:
            index = 0
        if 1 <= index <= len(apps):
            break
        store_line("!", f"Choose a number from 1 to {len(apps)}.")
    else:
        return

    app = apps[index - 1]
    bundle_id = app["bundleID"]
    name = ipa_name(bundle_id)
    output_dir = output_dir.expanduser().absolute()
    output_dir.mkdir(parents=True, exist_ok=True)
    store_line("i", f"Downloading {display_text(app['name'])}…")

    def fetch(staged):
        arguments = ("--platform", "iphone", "--format", "json", f"--bundle-identifier={bundle_id}")
        code, records = session.run("download", *arguments, "--output", str(staged))
        if code and command_failure(records) == LICENSE_REQUIRED:
            help_text = "This app requires an App Store license on the same Apple Account. Warwin cannot buy paid apps."
            price = app["price"]
            if type(price) not in (int, float) or price != 0:
                raise RuntimeError(help_text)
            # A missing upstream catalog price also logs as zero. The pinned purchase command
            # looks up the bundle in this account's storefront, refuses paid apps and requests price=0.
            answer = store_prompt("Get a free license and download? [y/N]")
            if answer.strip().casefold() not in ("y", "yes"):
                raise EOFError
            store_line("i", "Requesting the free license…")
            code, records = session.run("purchase", *arguments)
            if code or not command_succeeded(records):
                raise RuntimeError(f"No free license was confirmed. {license_failure(records)}")
            store_line("i", "License confirmed · downloading…")
            code, records = session.run("download", *arguments, "--output", str(staged))
            if code and command_failure(records) == LICENSE_REQUIRED:
                raise RuntimeError(help_text)
        if code or not command_succeeded(records):
            raise RuntimeError("Could not download the IPA from the App Store. Check your connection and try again.")

    ipa = staged_download(output_dir / name, fetch)
    store_line("*", f"Saved: {ipa.name}")
    answer = store_prompt("Install on this phone [y/N]")
    if answer.strip().casefold() in ("y", "yes"):
        submit_install_request(install_request, ipa)
        return  # The launcher owns all install progress after the handoff.
    print(f"      {ipa.parent}")
    wait_to_return()


def run_store(explicit, output_dir, install_request):
    try:
        store(explicit, output_dir, install_request)
    except (EOFError, KeyboardInterrupt):
        store_line("i", "Cancelled.")
    except (OSError, RuntimeError, ValueError, tarfile.TarError) as exc:
        store_line("!", str(exc), stream=sys.stderr)
        wait_to_return()
        raise SystemExit(1) from None


def main(argv=None):
    parser = ArgumentParser(description=__doc__, allow_abbrev=False,
                            epilog="Store handles sign-in in this terminal. Direct search and download use "
                                   "an existing upstream ipatool session.")
    parser.add_argument("--ipatool", type=Path, metavar="PATH", help="explicit upstream executable path")
    commands = parser.add_subparsers(dest="action", required=True)
    find = commands.add_parser("search", help="list matching iPhone apps by name and bundle ID", allow_abbrev=False)
    find.add_argument("term")
    fetch = commands.add_parser("download", help="download an already-owned iPhone IPA", allow_abbrev=False)
    fetch.add_argument("bundle_id")
    fetch.add_argument("--output", type=Path, required=True, help="new .ipa file in an existing directory")
    wizard = commands.add_parser("store", help="interactively find and download iPhone apps",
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
