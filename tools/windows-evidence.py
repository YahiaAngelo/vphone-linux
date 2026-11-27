#!/usr/bin/env python3
"""Collect guest version, display, and IPA launch evidence from a running Windows VM."""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import plistlib
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
from xml.parsers.expat import ExpatError
import zipfile
import zlib

# The embedded Windows Python ignores the script directory on sys.path.
sys.dont_write_bytecode = True
TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
from vphoned_client import rpc
from windows_vm import read_state


SYSTEM_VERSION = "/System/Library/CoreServices/SystemVersion.plist"
HOME = "com.apple.springboard"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PPM_NUMBER = re.compile(rb"(?:[ \t\r\n]|#[^\r\n]*[\r\n])+([0-9]+)")
FAILURES = (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError,
            plistlib.InvalidFileException, ExpatError, zipfile.BadZipFile)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def ipa_bundle_id(path):
    with zipfile.ZipFile(path) as ipa:
        plists = [entry for entry in ipa.infolist()
                  if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", entry.filename)]
        if len(plists) != 1:
            raise ValueError(f"expected one top-level app Info.plist in {path}")
        return plistlib.loads(ipa.read(plists[0]))["CFBundleIdentifier"]


def locate_run(path):
    path = path.resolve()
    run = path
    if not (path / "state.json").is_file():
        runs = [p.parent for p in (path / ".windows-runs").glob("*/state.json")
                if not (p.parent / "stopped").exists()]
        if len(runs) != 1:
            raise RuntimeError(f"expected one running supervisor under {path}, found {len(runs)}; pass the run directory")
        run = runs[0]
    state = read_state(run)
    vm = Path(state["vm"]).resolve()
    launch = json.loads((run / "launch.json").read_text(encoding="utf-8"))
    if ((run / "stopped").exists() or Path(state["run"]).resolve() != run
            or (path != run and path != vm) or Path(launch["vm"]).resolve() != vm
            or launch["mode"] != state["mode"]):
        raise RuntimeError(f"supervisor state does not match the requested running VM: {run}")
    return state, launch


def ppm_png(data):
    """Convert the binary, 8-bit RGB P6 variant written by QEMU to PNG."""
    if not data.startswith(b"P6") or data[2:3] not in (b" ", b"\t", b"\r", b"\n"):
        raise ValueError("expected a P6 PPM screendump")
    cursor = 2
    numbers = []
    for _ in range(3):
        match = PPM_NUMBER.match(data, cursor)
        if not match or match.start(1) == cursor:
            raise ValueError("invalid PPM header")
        numbers.append(int(match[1]))
        cursor = match.end()
    width, height, maximum = numbers
    if width <= 0 or height <= 0 or maximum != 255:
        raise ValueError("expected a nonempty 8-bit RGB PPM")
    stride = 3 * width
    if len(data) - cursor == stride * height + 2 and data[cursor:cursor + 2] == b"\r\n":
        cursor += 1
    if data[cursor:cursor + 1] not in (b" ", b"\t", b"\r", b"\n") or len(data) - cursor - 1 != stride * height:
        raise ValueError("PPM raster size does not match its header")
    cursor += 1

    def chunk(tag, payload):
        return struct.pack("!I", len(payload)) + tag + payload + struct.pack("!I", zlib.crc32(payload, zlib.crc32(tag)))

    encoder = zlib.compressobj()
    pixels = memoryview(data)
    rows = bytearray()
    for offset in range(cursor, len(data), stride):
        rows.extend(encoder.compress(b"\x00"))  # PNG filter: None
        rows.extend(encoder.compress(pixels[offset:offset + stride]))
    rows.extend(encoder.flush())
    return (PNG_SIGNATURE + chunk(b"IHDR", struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", rows) + chunk(b"IEND", b""))


def normalize_text(value):
    # OCR can emit a typographic dash and spaces around it; keep the letters intact.
    return re.sub(r"\s*[-\u2010-\u2015\u2212]\s*", "-", " ".join(value.split()))


def matching_text(marker, candidates):
    wanted = normalize_text(marker)
    return next((text for text in candidates if isinstance(text, str) and wanted in normalize_text(text)), None)


class QmpError(RuntimeError):
    pass


class Evidence:
    def __init__(self):
        self.report = {"command": [sys.executable, *sys.argv], "started_at": utc_now(),
                       "commands": [], "results": {}}

    def bind(self, state, launch):
        self.target = launch.get("vsock_uds")
        self.port = state["ports"]["qmp"]
        self.name = launch["name"]
        self.report["vm"] = {key: state[key] for key in ("run", "vm", "mode", "ecid", "ports", "pids")}
        self.report["vm"].update(qmp_name=self.name, vsock=self.target)

    def observe(self, command, action, summarize=lambda value: value):
        entry = {"command": command, "started_at": utc_now()}
        self.report["commands"].append(entry)
        try:
            value = action()
            entry["result"] = summarize(value)
            return value
        except FAILURES + (KeyboardInterrupt,) as exc:
            entry["error"] = str(exc) or type(exc).__name__
            raise
        finally:
            entry["finished_at"] = utc_now()

    def guest(self, method, timeout=20, **params):
        def request():
            if not self.target:
                raise RuntimeError("this run has no vphoned vsock endpoint in launch.json")
            result = rpc(None, self.target, method, timeout=timeout, **params)
            if not isinstance(result, dict) or "error" in result:
                raise ValueError(f"invalid {method} result: {result}")
            return result

        def summary(result):
            if method == "screen.screenshot":
                return {k: v for k, v in result.items() if k != "data"}
            return result

        return self.observe({"vphoned": method, "params": params}, request, summary)

    def process(self, argv, timeout):
        argv = list(map(str, argv))

        def run():
            try:
                completed = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                # In particular, retain a successful install line if the launch itself hung.
                raise TimeoutError(f"{Path(argv[0]).name} timed out after {timeout}s; "
                                   f"stdout={exc.stdout!r}; stderr={exc.stderr!r}") from exc
            return {"returncode": completed.returncode, "stdout": completed.stdout, "stderr": completed.stderr}

        return self.observe(argv, run)

    def windows_image(self, source, *args):
        result = self.process(["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
                               TOOLS / "windows-evidence-image.ps1", "-Image", source, *args], 30)
        if result["returncode"]:
            raise RuntimeError(result["stderr"].strip() or "Windows image helper failed")
        return json.loads(result["stdout"])

    def screendump(self, raw):
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock, sock.makefile("rb") as stream:
            def reply(key):
                while line := stream.readline():
                    msg = json.loads(line)
                    if key is None and "QMP" in msg:
                        return msg["QMP"]
                    if key is not None and msg.get("id") == key:
                        if "return" not in msg:
                            raise QmpError(f"QMP {key}: {msg.get('error', msg)}")
                        return msg["return"]
                raise ConnectionError("QMP closed the connection")

            def execute(command, **params):
                def send():
                    sock.sendall(json.dumps({"execute": command, "arguments": params, "id": command}).encode() + b"\n")
                    return reply(command)

                return self.observe({"qmp": command, "arguments": params}, send)

            reply(None)
            execute("qmp_capabilities")
            if execute("query-name").get("name") != self.name:
                raise RuntimeError("the QMP listener does not belong to this VM")
            # The Windows VM's only graphical console is Apple GFX (console 0).
            try:
                execute("screendump", filename=str(raw), format="png")
                return "png"
            except QmpError:
                execute("screendump", filename=str(raw))  # QMP's default is PPM
                return "ppm"

    def screenshot(self, out):
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out.parent, prefix=".windows-evidence-") as scratch:
            raw = Path(scratch) / "capture"
            png = raw.with_suffix(".png")

            def checked_image():
                stats = self.windows_image(raw, "-Png", png)
                if stats["variance"] <= 1:
                    raise ValueError(f"screenshot is blank or nearly uniform (variance {stats['variance']:.4g})")
                return stats

            guest_error = None
            try:
                frame = self.guest("screen.screenshot", timeout=30)
                raw.write_bytes(base64.b64decode(frame["data"], validate=True))
                stats = checked_image()
                if (stats["width"], stats["height"]) != (frame["width"], frame["height"]):
                    raise ValueError("decoded guest screenshot dimensions do not match vphoned")
                source = "vphoned screen.screenshot"
            except FAILURES as exc:
                guest_error = str(exc)
                try:
                    fmt = self.screendump(raw)
                    if fmt == "ppm":
                        raw.write_bytes(ppm_png(raw.read_bytes()))
                    stats = checked_image()
                except FAILURES as qmp_exc:
                    raise RuntimeError(f"guest screenshot: {guest_error}; QMP screendump: {qmp_exc}") from qmp_exc
                source = f"QMP screendump ({fmt})"
            png.replace(out)
        digest = file_sha256(out)
        record = {"path": str(out), "captured_at": utc_now(), "source": source, **stats,
                  "bytes": out.stat().st_size, "sha256": digest}
        if guest_error is not None:
            record["guest_screenshot_error"] = guest_error
        return record

    def version(self):
        try:
            system = self.guest("files.plist", path=SYSTEM_VERSION)["plist"]
            version = self.version_fields(system)
            source = "vphoned files.plist"
        except FAILURES:
            reply = self.guest("files.read", path=SYSTEM_VERSION, binary=True, limit=65536)
            if reply["truncated"] or reply["encoding"] != "base64":
                raise ValueError("expected the complete guest SystemVersion.plist in base64")
            version = self.version_fields(plistlib.loads(base64.b64decode(reply["content"], validate=True)))
            source = "vphoned files.read"
        return {"source": source, "guest_path": SYSTEM_VERSION, **version}

    @staticmethod
    def version_fields(system):
        fields = {key: system[key] for key in ("ProductVersion", "ProductBuildVersion")}
        if not all(isinstance(value, str) and value.strip() for value in fields.values()):
            raise ValueError("missing guest ProductVersion or ProductBuildVersion")
        return fields

    def wait_foreground(self, bundle_id):
        deadline = time.monotonic() + 45
        last = None
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                last = self.guest("apps.foreground", timeout=min(10, remaining))
                if self.is_foreground(last, bundle_id):
                    return last
            except FAILURES as exc:
                last = str(exc)
            time.sleep(max(0, min(0.75, deadline - time.monotonic())))
        raise TimeoutError(f"{bundle_id} did not come to the foreground; last observation: {last}")

    @staticmethod
    def is_foreground(reply, bundle_id):
        # On Home, SpringBoard's bundle ID can be a fallback with no focal assertion.
        return reply.get("bundle_id") == bundle_id and (bundle_id == HOME or reply.get("verified") is True)

    def home(self, detail, out):
        screen = self.guest("screen.unlock", timeout=40, timeout_ms=30000)
        if screen.get("locked") is not False or screen.get("screen_off") is not False:
            raise RuntimeError("guest is locked or its screen is off; unlock it and rerun")
        self.guest("input.button", name="home")
        detail["foreground_before"] = self.wait_foreground(HOME)
        detail["screenshot"] = self.screenshot(out)
        detail["foreground_after"] = self.guest("apps.foreground")
        screen = self.guest("device.screen")
        if (not self.is_foreground(detail["foreground_after"], HOME) or screen.get("locked") is not False
                or screen.get("screen_off") is not False):
            raise RuntimeError("guest was not on the unlocked Home screen after capture")

    def marker_readback(self, marker, out, pid):
        try:
            tree = self.guest("ui.tree", visible_only=True)
            if tree.get("source") == "ax" and (not pid or tree.get("pid") == pid):
                text = matching_text(marker, (node.get(key) for node in tree.get("elements", [])
                                              for key in ("label", "value")))
                if text is not None:
                    return {"source": "vphoned ui.tree", "text": text, "matched": True}
        except FAILURES:
            pass  # The failed observation remains in the evidence log.
        try:
            ocr = self.guest("ui.ocr")
            text = matching_text(marker, (block["text"] for block in ocr["blocks"]))
            if text is not None:
                return {"source": "vphoned ui.ocr", "engine": ocr["engine"], "text": text, "matched": True}
        except FAILURES:
            pass
        ocr = self.windows_image(out, "-Ocr")
        text = matching_text(marker, (ocr["text"],))
        return {"source": ocr["engine"], "text": ocr["text"], "matched": text is not None}

    def ipa(self, detail, ipa, bundle_id, marker, out):
        detail.update(ipa=str(ipa), bundle_id=bundle_id, marker={"expected": marker, "verified": False})
        if not self.target:
            raise RuntimeError("cannot install an IPA without the running VM's vphoned endpoint")
        archive_id = ipa_bundle_id(ipa)
        if bundle_id != archive_id:
            raise ValueError(f"{ipa} declares bundle ID {archive_id!r}, not {bundle_id!r}")
        detail["ipa_sha256"] = file_sha256(ipa)
        result = self.process([sys.executable, "-B", "-u", TOOLS / "install-ipa.py", ipa, "--vsock",
                               self.target, "--launch", bundle_id], 900)
        detail["install_and_launch"] = result
        if result["returncode"]:
            raise RuntimeError(result["stderr"].strip() or f"install-ipa.py exited {result['returncode']}")
        detail["foreground_before"] = before = self.wait_foreground(bundle_id)
        detail["screenshot"] = self.screenshot(out)
        readback = self.marker_readback(marker, out, before.get("pid"))
        detail["marker"]["readback"] = readback
        detail["foreground_after"] = after = self.guest("apps.foreground")
        if not self.is_foreground(after, bundle_id) or before.get("pid") != after.get("pid"):
            raise RuntimeError(f"{bundle_id} did not remain in the foreground during evidence capture")
        if not readback["matched"]:
            raise RuntimeError(f"marker {marker!r} not found in UI readback; OCR read {readback['text']!r}")
        detail["marker"]["verified"] = True

    def stage(self, name, action):
        detail = {"started_at": utc_now()}
        self.report["results"][name] = detail
        try:
            detail.update(action(detail) or {})
            detail["ok"] = True
        except FAILURES as exc:
            detail.update(ok=False, error=str(exc))
            print(f"{name}: {exc}", file=sys.stderr)
        finally:
            detail["finished_at"] = utc_now()
        return detail["ok"]


def ipa_options(parser, required=False):
    parser.add_argument("--bundle-id", required=required)
    parser.add_argument("--marker", required=required)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vm", type=Path, help="active Windows supervisor run directory or VM bundle path")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="read iOS version and build from the guest")
    commands.add_parser("screenshot", help="capture the current display").add_argument("png", type=Path)
    ipa = commands.add_parser("ipa", help="install and launch an IPA, then verify its UI marker")
    ipa.add_argument("ipa", type=Path)
    ipa.add_argument("--out", type=Path, required=True)
    ipa_options(ipa, required=True)
    all_cmd = commands.add_parser("all", help="collect version, Home screen, and optional IPA evidence")
    all_cmd.add_argument("out", type=Path)
    all_cmd.add_argument("--ipa", type=Path)
    ipa_options(all_cmd)
    args = parser.parse_args()
    if args.command == "all" and any((args.ipa, args.bundle_id, args.marker)) and not all((args.ipa, args.bundle_id, args.marker)):
        parser.error("--ipa, --bundle-id and --marker must be supplied together")
    if getattr(args, "ipa", None) and (not args.bundle_id.strip() or not args.marker.strip()):
        parser.error("--bundle-id and --marker must be nonempty")
    if args.command == "screenshot" and args.png.suffix.lower() != ".png":
        parser.error("screenshot output must end in .png")

    evidence = Evidence()
    manifest = None
    try:
        if args.command in ("ipa", "all"):
            out = args.out.resolve()
            out.mkdir(parents=True, exist_ok=True)
            if any((out / name).exists() for name in ("evidence.json", "home.png", "app.png")):
                raise ValueError(f"evidence already exists in {out}; choose a new output directory")
            manifest = out / "evidence.json"
        evidence.bind(*locate_run(args.vm))
        if args.command == "version":
            print(json.dumps(evidence.version(), indent=2))
            return 0
        if args.command == "screenshot":
            print(json.dumps(evidence.screenshot(args.png.resolve()), indent=2))
            return 0
        ok = True
        if args.command == "all":
            ok = evidence.stage("version", lambda _: evidence.version())
            ok = evidence.stage("home", lambda detail: evidence.home(detail, out / "home.png")) and ok
        if args.ipa:
            ok = evidence.stage("ipa", lambda detail: evidence.ipa(detail, args.ipa.resolve(), args.bundle_id,
                                                                   args.marker, out / "app.png")) and ok
        evidence.report["ok"] = ok
        return 0 if ok else 1
    except FAILURES as exc:
        evidence.report.update(ok=False, error=str(exc))
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        evidence.report.update(ok=False, error="interrupted")
        return 130
    finally:
        if manifest is not None:
            evidence.report["finished_at"] = utc_now()
            manifest.write_text(json.dumps(evidence.report, indent=2) + "\n", encoding="utf-8")
            print(f"evidence: {manifest}")


if __name__ == "__main__":
    sys.exit(main())
