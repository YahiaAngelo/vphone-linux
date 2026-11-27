#!/usr/bin/env python3
"""MCP server (stdio, JSON-RPC 2.0, one message per line) that lets a coding agent drive a running
Warwin phone like an iOS Simulator: screenshots, the accessibility tree, touches, typing, buttons,
apps, URLs, logs, files, status, boot and shutdown. No third-party modules.

    python -B tools/warwin-mcp.py [--vm NAME|PATH] [--vsock TARGET] [--cid CID]

The guest is found as tools/warwin-sim.py finds it (--vm, $WARWIN_VM, or the only running VM in
the library); it is looked up again on every call, so the server can start before the VM.
Registration for Claude Code and Codex: docs/MCP.md.
"""
import argparse
import base64
import collections
from datetime import datetime, timedelta, timezone
import importlib
import json
from pathlib import Path
import sys
import threading
import traceback

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
sim = importlib.import_module("warwin-sim")

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER = {"name": "warwin", "title": "Warwin iOS VM", "version": "1.0.0"}
INSTRUCTIONS = (
    "Drives an iOS 26 VM (iPhone, 430x932 points, 3x) like the iOS Simulator. Coordinates are screen points "
    "with the origin at the top left. Prefer describe_ui (labels, identifiers, frames) over guessing from "
    "screenshots, and tap by label or identifier when you can. The VM emulates its CPU, so every action is "
    "slow: allow seconds per step, and wait_for_element or a new screenshot before concluding an action failed.")

POINT = {"type": "number", "minimum": 0}
SELECTOR = {
    "text": {"type": "string", "description": "Text in the element's label, identifier or value"},
    "identifier": {"type": "string", "description": "Accessibility identifier (or label); used instead of text"},
    "role": {"type": "string", "description": "control (clickable), element (any), or an exact role such as button"},
    "match": {"type": "string", "enum": ["contains", "exact"], "default": "contains"},
}


def tool(name, description, properties=None, required=(), annotations=None):
    schema = {"type": "object", "properties": properties or {}, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    entry = {"name": name, "description": description, "inputSchema": schema}
    if annotations:
        entry["annotations"] = annotations
    return entry


READ_ONLY = {"readOnlyHint": True}
TOOLS = [
    tool("screenshot", "Capture the iOS screen as a JPEG image (scaled down in the guest). The text part "
         "gives the screen size in points, which taps use.",
         {"max_dimension": {"type": "integer", "minimum": 200, "maximum": 2796, "default": 1000,
                            "description": "Longer side of the image in pixels"},
          "quality": {"type": "number", "minimum": 0.1, "maximum": 1, "default": 0.7}}, annotations=READ_ONLY),
    tool("describe_ui", "List the frontmost app's visible accessibility elements: role, label, identifier, "
         "value, and frame/center in screen points (x, y, width, height).",
         {"clickable_only": {"type": "boolean", "default": False},
          "max_elements": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 500},
          "format": {"type": "string", "enum": ["text", "json"], "default": "text"}}, annotations=READ_ONLY),
    tool("tap", "Tap at screen points (x, y), or the element whose label/identifier matches text/identifier.",
         {"x": POINT, "y": POINT, **SELECTOR,
          "index": {"type": "integer", "minimum": 0, "default": 0, "description": "Which match, from 0"},
          "kind": {"type": "string", "enum": ["tap", "double", "long"], "default": "tap"},
          "seconds": {"type": "number", "minimum": 0.1, "maximum": 60, "default": 1,
                      "description": "Hold time of a long press"}}),
    tool("swipe", "Swipe (drag one finger) between two screen points; e.g. scroll down with a swipe from "
         "(215, 700) to (215, 300).",
         {"x1": POINT, "y1": POINT, "x2": POINT, "y2": POINT,
          "seconds": {"type": "number", "minimum": 0.05, "maximum": 60, "default": 0.3}},
         ("x1", "y1", "x2", "y2")),
    tool("type_text", "Type text into the focused text field (tap the field first).",
         {"text": {"type": "string", "minLength": 1},
          "paste": {"type": "boolean", "default": False, "description": "Send it as one input event"},
          "delay_ms": {"type": "integer", "minimum": 0, "maximum": 1000, "default": 30}}, ("text",)),
    tool("press_key", "Press a keyboard key: return, tab, escape, space, delete, up, down, left, right, "
         "a-z, or a combination such as cmd+a.", {"name": {"type": "string"}}, ("name",)),
    tool("press_button", "Press a hardware button (home, lock, power, volume-up, volume-down, mute, wake) "
         "or open the app switcher.",
         {"button": {"type": "string", "enum": [*sim.BUTTONS, "app-switcher"]}}, ("button",)),
    tool("wait_for_element", "Wait until an element matching text/identifier appears (or, with gone, "
         "disappears).", {**SELECTOR, "gone": {"type": "boolean", "default": False},
                          "timeout": {"type": "number", "minimum": 0, "maximum": 60, "default": 15}},
         annotations=READ_ONLY),
    tool("list_apps", "List installed apps with bundle id, name, version and whether they run.",
         {"filter": {"type": "string", "enum": ["all", "running", "user", "system"], "default": "user"}},
         annotations=READ_ONLY),
    tool("install_app", "Install an .ipa from a host path (signed inside the guest; unsigned builds work).",
         {"ipa": {"type": "string", "description": "Host path of the .ipa"}}, ("ipa",)),
    tool("launch_app", "Launch an app by bundle id and wait until it is frontmost.",
         {"bundle_id": {"type": "string"}, "url": {"type": "string", "description": "Open this URL in it"},
          "wait": {"type": "boolean", "default": True}}, ("bundle_id",)),
    tool("terminate_app", "Stop an app's processes.", {"bundle_id": {"type": "string"}}, ("bundle_id",)),
    tool("uninstall_app", "Uninstall an app and delete its data.", {"bundle_id": {"type": "string"}},
         ("bundle_id",), {"destructiveHint": True}),
    tool("open_url", "Open a URL (web page or app URL scheme) in the guest.", {"url": {"type": "string"}}, ("url",)),
    tool("logs", "Guest unified-log lines. action capture (default): the lines written during the next "
         "`seconds`. action start: keep collecting in the background (one collector; starting again "
         "replaces it), then read returns the newest `tail` lines, or those of the last `since` seconds, and "
         "stop ends it. Lines arrive in 10 s batches. Filters apply to capture and start.",
         {"action": {"type": "string", "enum": ["capture", "start", "read", "stop"], "default": "capture"},
          "process": {"type": "string", "description": "Executable name"},
          "bundle_id": {"type": "string", "description": "An app, for its executable's lines"},
          "seconds": {"type": "number", "minimum": 0.5, "maximum": 60, "default": 5},
          "contains": {"type": "string"},
          "level": {"type": "string", "enum": ["all", "debug", "info", "default", "error", "fault"]},
          "tail": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 200},
          "since": {"type": "number", "minimum": 0, "description": "read: only lines of the last N seconds"},
          "max_lines": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 300}}),
    tool("crash_reports", "List the guest's crash reports (newest first), or summarize one: what ended the "
         "process (exception, watchdog) and the crashed thread's frames.",
         {"bundle_id": {"type": "string", "description": "Only this app's"},
          "path": {"type": "string", "description": "Summarize this report"},
          "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 10}}, annotations=READ_ONLY),
    tool("files", "Guest files: list a directory, read a small text file, push a host file into the guest "
         "or pull a guest file to the host. With bundle_id, paths are relative to that app's data "
         "container (its Documents, Library, tmp).",
         {"action": {"type": "string", "enum": ["list", "read", "push", "pull", "remove", "container"]},
          "path": {"type": "string", "description": "Guest path (absolute, or relative with bundle_id)"},
          "bundle_id": {"type": "string"},
          "local": {"type": "string", "description": "Host path for push/pull"}}, ("action",)),
    tool("status", "VM and guest status: run, iOS version, lock state, screen size, foreground app.",
         annotations=READ_ONLY),
    tool("unlock", "Light the screen and dismiss the Lock Screen."),
    tool("liquid_glass", "Turn iOS 26's Liquid Glass off (Reduce Transparency: opaque fills, no blur or refraction) "
         "or back on, or read its state. A change restarts SpringBoard and unlocks again (about a minute); "
         "it persists across reboots.",
         {"state": {"type": "string", "enum": ["on", "off", "toggle", "status"], "default": "status"}}),
    tool("boot", "Start the VM (or find it running) and unlock it. Takes minutes.",
         {"vm": {"type": "string"}, "window": {"type": "boolean", "default": True}}),
    tool("shutdown", "Shut the guest and its VM down.", {"vm": {"type": "string"}}, annotations={"destructiveHint": True}),
]


class LogCollector(threading.Thread):
    """Chained 10 s logs.syslog captures, kept in memory (the newest 20000 lines)."""

    def __init__(self, target, filters):
        super().__init__(daemon=True)
        self.target, self.filters = target, filters
        self.entries = collections.deque(maxlen=20000)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.error = None

    def run(self):
        while not self.stop.is_set():
            try:
                result = sim.logs_capture(self.target, 10, **self.filters)
                self.error = None
            except sim.FAILURES as exc:
                self.error = str(exc)
                self.stop.wait(5)
                continue
            with self.lock:
                self.entries.extend(result.get("entries") or [])

    def read(self, tail=200, since=None):
        with self.lock:
            entries = list(self.entries)
        if since is not None:
            start = (datetime.now(timezone.utc) - timedelta(seconds=since)).strftime("%Y-%m-%dT%H:%M:%SZ")
            entries = [e for e in entries if (e.get("date") or "") >= start]
        lines = [sim.log_line(e) for e in entries[-tail:]]
        if self.error:
            lines.append(f"(collector error, retrying: {self.error})")
        return "\n".join(lines) or "(no lines yet; they arrive in 10 s batches)"


class Server:
    def __init__(self, options):
        self.options = options
        self.collector = None

    def target(self):
        return sim.resolve(argparse.Namespace(vm=self.options.vm, vsock=self.options.vsock, cid=self.options.cid))

    def call(self, name, a):
        handler = getattr(self, f"tool_{name}", None)
        if not handler:
            raise KeyError(f"unknown tool {name}")
        return handler(a)

    def tool_screenshot(self, a):
        data, frame = sim.screenshot(self.target(), a.get("max_dimension", 1000), a.get("quality", 0.7))
        text = (f"Screen {frame.get('point_width')}x{frame.get('point_height')} points; image "
                f"{frame['width']}x{frame['height']} px (1 px = {1 / frame['coordinate_scale']:.3f} points).")
        return [{"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": frame["mime_type"]},
                {"type": "text", "text": text}]

    def tool_describe_ui(self, a):
        described = sim.describe_ui(self.target(), a.get("clickable_only", False), a.get("max_elements", 500))
        if a.get("format") == "json":
            return json.dumps(described, ensure_ascii=False)
        return sim.describe_text(described)

    def tool_tap(self, a):
        t = self.target()
        if a.get("text") or a.get("identifier"):
            if a.get("kind", "tap") != "tap":
                raise ValueError("double and long presses take x and y")
            return sim.tap_element(t, a.get("text"), a.get("identifier"), a.get("role"), a.get("match", "contains"),
                                   a.get("index", 0))
        if "x" not in a or "y" not in a:
            raise ValueError("pass x and y, or text or identifier")
        kind = a.get("kind", "tap")
        if kind == "double":
            return t.rpc("input.double_tap", timeout=60, x=a["x"], y=a["y"])
        if kind == "long":
            return t.rpc("input.long_press", timeout=60 + a.get("seconds", 1), x=a["x"], y=a["y"],
                         seconds=a.get("seconds", 1))
        return t.rpc("input.tap", timeout=60, x=a["x"], y=a["y"])

    def tool_swipe(self, a):
        return sim.swipe(self.target(), a["x1"], a["y1"], a["x2"], a["y2"], a.get("seconds", 0.3))

    def tool_type_text(self, a):
        return sim.type_text(self.target(), a["text"], a.get("delay_ms", 30), a.get("paste", False))

    def tool_press_key(self, a):
        return self.target().rpc("input.key", timeout=30, name=a["name"])

    def tool_press_button(self, a):
        return sim.press_button(self.target(), a["button"])

    def tool_wait_for_element(self, a):
        return sim.wait_element(self.target(), a.get("text"), a.get("identifier"), a.get("gone", False),
                                a.get("timeout", 15), a.get("role"), a.get("match", "contains"))

    def tool_list_apps(self, a):
        apps = sim.list_apps(self.target(), a.get("filter", "user"))
        return "\n".join(f"{x.get('bundle_id')}\t{x.get('name', '')}\t{x.get('version', '')}\t{x.get('type', '')}"
                         f"{chr(9) + 'running' if x.get('running') else ''}" for x in apps) or "(none)"

    def tool_install_app(self, a):
        return sim.install(self.target(), a["ipa"])

    def tool_launch_app(self, a):
        return sim.launch(self.target(), a["bundle_id"], a.get("url"), a.get("wait", True), 60)

    def tool_terminate_app(self, a):
        return self.target().rpc("apps.terminate", timeout=60, bundle_id=a["bundle_id"])

    def tool_uninstall_app(self, a):
        return self.target().rpc("apps.uninstall", timeout=120, bundle_id=a["bundle_id"], force=True)

    def tool_open_url(self, a):
        return self.target().rpc("apps.open_url", timeout=60, url=a["url"])

    def tool_logs(self, a):
        action = a.get("action", "capture")
        if action in ("read", "stop"):
            if not self.collector:
                raise RuntimeError("no background log collection; start one with action start")
            text = self.collector.read(a.get("tail", 200), a.get("since"))
            if action == "stop":
                self.collector.stop.set()
                self.collector = None
            return text
        t = self.target()
        process = a.get("process") or (sim.executable_of(t, a["bundle_id"]) if a.get("bundle_id") else None)
        filters = {"process": process, "level": a.get("level"), "contains": a.get("contains")}
        if action == "start":
            if self.collector:
                self.collector.stop.set()
            self.collector = LogCollector(t, filters)
            self.collector.start()
            return f"collecting {process or 'all processes'}'s log lines in the background; read them with action read"
        result = sim.logs_capture(t, a.get("seconds", 5), max_lines=a.get("max_lines", 300), **filters)
        lines = [sim.log_line(e) for e in result.get("entries") or []]
        if result.get("truncated"):
            lines.append(f"(truncated at {a.get('max_lines', 300)} lines)")
        return "\n".join(lines) or "(no lines)"

    def tool_crash_reports(self, a):
        t = self.target()
        if a.get("path"):
            return sim.crash_summary(t.rpc("logs.crash", timeout=60, path=a["path"]).get("content") or "")
        reports = sim.crash_reports(t, a.get("bundle_id"), a.get("limit", 10))
        return "\n".join(f"{r.get('process', '')}\t{r['path']}" for r in reports) or "no crash reports"

    def tool_files(self, a):
        t, action, bundle = self.target(), a["action"], a.get("bundle_id")
        if action == "container":
            if not bundle:
                raise ValueError("container needs bundle_id")
            return {"data": sim.container(t, bundle, "data"), "app": sim.container(t, bundle, "app")}
        path = a.get("path") or ("." if bundle and action == "list" else None)
        if not path:
            raise ValueError(f"{action} needs path")
        if action == "list":
            return sim.list_files(t, "" if path == "." else path, bundle)
        if action == "read":
            return t.rpc("files.read", timeout=60, path=sim.guest_path(t, path, bundle), limit=262144)
        if action == "remove":
            return t.rpc("files.remove", timeout=60, path=sim.guest_path(t, path, bundle), recursive=True)
        if not a.get("local"):
            raise ValueError(f"{action} needs local")
        if action == "push":
            return sim.push_file(t, a["local"], path, bundle)
        return sim.pull_file(t, path, a["local"], bundle)

    def tool_status(self, a):
        return sim.status(self.target())

    def tool_unlock(self, a):
        return sim.unlock(self.target())

    def tool_liquid_glass(self, a):
        t, state = self.target(), a.get("state", "status")
        return {"liquid_glass": sim.liquid_glass(t)} if state == "status" else sim.set_liquid_glass(t, state)

    def tool_boot(self, a):
        return sim.start_vm(a.get("vm") or self.options.vm, window=a.get("window", True))

    def tool_shutdown(self, a):
        return sim.stop_vm(a.get("vm") or self.options.vm)


def content(result):
    if isinstance(result, list):
        return result
    text = result if isinstance(result, str) else json.dumps(result, indent=1, ensure_ascii=False)
    return [{"type": "text", "text": text}]


def handle(server, message):
    """The reply to one JSON-RPC message, or None for a notification."""
    method, params, ident = message.get("method"), message.get("params") or {}, message.get("id")
    if ident is None:
        return None  # notifications/initialized, notifications/cancelled, ...
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                  "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER,
                  "instructions": INSTRUCTIONS}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        try:
            result = {"content": content(server.call(name, params.get("arguments") or {})), "isError": False}
        except sim.FAILURES as exc:
            result = {"content": [{"type": "text", "text": f"{name} failed: {exc}"}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--vm", help="VM name in the library, bundle path or run directory (default $WARWIN_VM)")
    parser.add_argument("--vsock", help="vphoned's vsock socket (RUN/v.sock) or tcp:HOST:PORT")
    parser.add_argument("--cid", type=int)
    server = Server(parser.parse_args())
    out = sys.stdout.buffer
    for raw in sys.stdin.buffer:
        if not raw.strip():
            continue
        try:
            message = json.loads(raw)
        except ValueError as exc:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {exc}"}}
        else:
            try:
                reply = handle(server, message) if isinstance(message, dict) else {
                    "jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "batches are not supported"}}
            except Exception as exc:  # a bug must not end the session
                traceback.print_exc(file=sys.stderr)
                reply = {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32603, "message": str(exc)}}
        if reply is not None:
            out.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
            out.flush()


if __name__ == "__main__":
    main()
