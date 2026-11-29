#!/usr/bin/env python3
"""Drive a Warwin phone over MCP: screenshots, accessibility, touch, apps, logs, files and VM controls.

Stdio (newline-delimited JSON-RPC) is the default. Use --http for Streamable HTTP,
or install/uninstall to manage client registration. See docs/MCP.md.
"""
import argparse
import collections
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import json
from pathlib import Path
import queue
import socket
import sys
import threading
import time
import traceback
from uuid import uuid4

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
sim = importlib.import_module("warwin-sim")

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER = {"name": "warwin", "title": "Warwin iOS VM", "version": "2.0.0"}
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


def tool(name, description, properties=None, required=(), annotations=None, output=None):
    schema = {"type": "object", "properties": properties or {}, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    entry = {"name": name, "description": description, "inputSchema": schema}
    entry["annotations"] = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False,
                            **(annotations or {})}
    if output:
        entry["outputSchema"] = {"type": "object", "properties": output, "required": list(output)}
    return entry


READ_ONLY = {"readOnlyHint": True}
SCREEN_OUTPUT = {"width": {"type": "integer"}, "height": {"type": "integer"},
                 "point_width": {"type": ["number", "null"]}, "point_height": {"type": ["number", "null"]},
                 "coordinate_scale": {"type": "number"}}
UI_OUTPUT = {"pid": {"type": ["integer", "null"]}, "count": {"type": ["integer", "null"]},
             "truncated": {"type": "boolean"}, "elements": {"type": "array", "items": {"type": "object"}}}
TOOLS = [
    tool("screenshot", "Capture the iOS screen as a JPEG image (scaled down in the guest). The text part "
         "gives the screen size in points, which taps use.",
         {"max_dimension": {"type": "integer", "minimum": 200, "maximum": 2796, "default": 1000,
                            "description": "Longer side of the image in pixels"},
          "quality": {"type": "number", "minimum": 0.1, "maximum": 1, "default": 0.7}},
         annotations=READ_ONLY, output=SCREEN_OUTPUT),
    tool("describe_ui", "List the frontmost app's visible accessibility elements: role, label, identifier, "
         "value, and frame/center in screen points (x, y, width, height).",
         {"clickable_only": {"type": "boolean", "default": False},
          "max_elements": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 500},
          "format": {"type": "string", "enum": ["text", "json"], "default": "text"}},
         annotations=READ_ONLY, output=UI_OUTPUT),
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
         annotations=READ_ONLY, output={"apps": {"type": "array", "items": {"type": "object"}}}),
    tool("install_app", "Install an .ipa from a host path (signed inside the guest; unsigned builds work).",
         {"ipa": {"type": "string", "description": "Host path of the .ipa"}}, ("ipa",),
         {"destructiveHint": True}),
    tool("launch_app", "Launch an app by bundle id and wait until it is frontmost.",
         {"bundle_id": {"type": "string"}, "url": {"type": "string", "description": "Open this URL in it"},
          "wait": {"type": "boolean", "default": True}}, ("bundle_id",), {"openWorldHint": True}),
    tool("terminate_app", "Stop an app's processes.", {"bundle_id": {"type": "string"}}, ("bundle_id",)),
    tool("uninstall_app", "Uninstall an app and delete its data.", {"bundle_id": {"type": "string"}},
         ("bundle_id",), {"destructiveHint": True}),
    tool("open_url", "Open a URL (web page or app URL scheme) in the guest.", {"url": {"type": "string"}}, ("url",),
         {"openWorldHint": True}),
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
          "local": {"type": "string", "description": "Host path for push/pull"}}, ("action",),
         {"destructiveHint": True}),
    tool("status", "VM and guest status: run, iOS version, lock state, screen size, foreground app.",
         annotations=READ_ONLY),
    tool("unlock", "Light the screen and dismiss the Lock Screen."),
    tool("liquid_glass", "Turn iOS 26's Liquid Glass off (Reduce Transparency: opaque fills, no blur or refraction) "
         "or back on, or read its state. A change restarts SpringBoard and unlocks again (about a minute); "
         "it persists across reboots.",
         {"state": {"type": "string", "enum": ["on", "off", "toggle", "status"], "default": "status"}},
         annotations={"destructiveHint": True}),
    tool("boot", "Start the VM (or find it running) and unlock it. Takes minutes.",
         {"vm": {"type": "string"}, "window": {"type": "boolean", "default": True,
                                              "description": "Ignored when the server uses --headless"}}),
    tool("shutdown", "Shut the guest and its VM down.", {"vm": {"type": "string"}}, annotations={"destructiveHint": True}),
]
TOOL_BY_NAME = {entry["name"]: entry for entry in TOOLS}
SLOW_TOOLS = {"boot": "Booting the phone", "install_app": "Installing the app"}
ARG_TYPES = {"boolean": (bool,), "integer": (int,), "number": (int, float), "string": (str,)}


class TransportError(OSError):
    pass


class CachedTarget(sim.Target):
    """Invalidate this run even if a higher-level helper catches an RPC failure."""

    def __init__(self, target, resolver):
        super().__init__(target.cid, target.vsock, target.vm, target.run, target.state, target.launch)
        self.resolver = resolver

    def exchange(self, method, *args, **kwargs):
        try:
            return method(*args, **kwargs)
        except sim.VphonedError:
            raise  # The endpoint answered; an application error does not invalidate it.
        except (OSError, ValueError, KeyError) as exc:
            self.resolver.invalidate(self)
            raise TransportError(f"could not talk to vphoned at {self.vsock or f'CID {self.cid}'}: {exc}. "
                                 "The phone will be resolved again on the next call; no operation was retried.") from exc

    def rpc(self, method, timeout=30, **params):
        return self.exchange(super().rpc, method, timeout, **params)

    def health(self, timeout=10):
        return self.exchange(super().health, timeout)

    def http(self, method, path, **kwargs):
        return self.exchange(super().http, method, path, **kwargs)


class TargetCache:
    def __init__(self, options):
        self.options = options
        self.lock = threading.Lock()
        self.cached = None

    def resolve(self):
        with self.lock:
            if self.cached is None:
                self.cached = CachedTarget(sim.resolve(self.options), self)
            return self.cached

    def invalidate(self, target=None):
        with self.lock:
            if target is None or self.cached is target:
                self.cached = None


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
                result = sim.logs_capture(self.target(), 10, **self.filters)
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
    def __init__(self, options, targets=None):
        self.options = options
        self.targets = targets if targets is not None else TargetCache(options)
        self.collector = None

    def target(self):
        return self.targets.resolve()

    def call(self, name, args):
        return getattr(self, f"tool_{name}")(args)

    def close(self):
        if self.collector:
            self.collector.stop.set()
            self.collector = None

    def tool_screenshot(self, a):
        # Vphoned provides the MIME type and base64 that MCP needs; do not round-trip the JPEG.
        frame = self.target().rpc("screen.screenshot", timeout=120, max_dimension=a.get("max_dimension", 1000),
                                  quality=a.get("quality", 0.7))
        text = (f"Screen {frame.get('point_width')}x{frame.get('point_height')} points; image "
                f"{frame['width']}x{frame['height']} px (1 px = {1 / frame['coordinate_scale']:.3f} points).")
        return ([{"type": "image", "data": frame["data"], "mimeType": frame["mime_type"]},
                 {"type": "text", "text": text}], {key: frame.get(key) for key in SCREEN_OUTPUT})

    def tool_describe_ui(self, a):
        described = sim.describe_ui(self.target(), a.get("clickable_only", False), a.get("max_elements", 500))
        text = json_text(described) if a.get("format") == "json" else sim.describe_text(described)
        return text_content(text), described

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
        text = "\n".join(f"{x.get('bundle_id')}\t{x.get('name', '')}\t{x.get('version', '')}\t{x.get('type', '')}"
                         f"{chr(9) + 'running' if x.get('running') else ''}" for x in apps)
        return text_content(text or "(none)"), {"apps": apps}

    def tool_install_app(self, a):
        target = self.target()
        try:
            return sim.install(target, a["ipa"])
        except sim.FAILURES:
            # The installer is a subprocess and cannot report a typed transport failure.
            self.targets.invalidate(target)
            raise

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
                self.close()
            return text
        t = self.target()
        process = a.get("process") or (sim.executable_of(t, a["bundle_id"]) if a.get("bundle_id") else None)
        filters = {"process": process, "level": a.get("level"), "contains": a.get("contains")}
        if action == "start":
            self.close()
            self.collector = LogCollector(self.target, filters)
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
        try:
            return sim.start_vm(a.get("vm") or self.options.vm, window=not self.options.headless and a.get("window", True))
        finally:
            self.targets.invalidate()

    def tool_shutdown(self, a):
        try:
            return sim.stop_vm(a.get("vm") or self.options.vm)
        finally:
            self.targets.invalidate()


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def text_content(text):
    return [{"type": "text", "text": text}]


def tool_result(result):
    if isinstance(result, tuple):
        content, structured = result
    else:
        structured = result if isinstance(result, dict) else None
        content = text_content(result if isinstance(result, str) else json_text(result))
    reply = {"content": content, "isError": False}
    if structured is not None:
        reply["structuredContent"] = structured
    return reply


def validate_arguments(name, args):
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    schema = TOOL_BY_NAME[name]["inputSchema"]
    missing = set(schema.get("required", ())) - args.keys()
    if missing:
        raise ValueError(f"missing argument(s): {', '.join(sorted(missing))}")
    for key, value in args.items():
        field = schema["properties"].get(key)
        if field is None:
            raise ValueError(f"unknown argument: {key}")
        if type(value) not in ARG_TYPES[field["type"]]:
            raise ValueError(f"{key} must be of type {field['type']}")
        if "enum" in field and value not in field["enum"]:
            raise ValueError(f"{key} must be one of: {', '.join(field['enum'])}")
        if "minimum" in field and not value >= field["minimum"]:
            raise ValueError(f"{key} must be at least {field['minimum']}")
        if "maximum" in field and not value <= field["maximum"]:
            raise ValueError(f"{key} must be at most {field['maximum']}")
        if "minLength" in field and len(value) < field["minLength"]:
            raise ValueError(f"{key} must not be empty")


def call_with_progress(call, notify, token, label):
    done = threading.Event()
    start = time.monotonic()

    def report(progress, message):
        try:
            notify({"jsonrpc": "2.0", "method": "notifications/progress",
                    "params": {"progressToken": token, "progress": progress, "message": message}})
        except OSError:
            pass  # Disconnecting a progress stream does not cancel the operation.

    def tick():
        while not done.wait(10):
            elapsed = time.monotonic() - start
            report(elapsed, f"{label} ({elapsed:.0f}s elapsed)")

    report(0, label)
    worker = threading.Thread(target=tick, daemon=True)
    worker.start()
    try:
        result = call()
    finally:
        done.set()
        worker.join()
    report(time.monotonic() - start, f"{label}: finished")
    return result


def rpc_error(ident, code, message):
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def handle(server, message, notify=None):
    """Handle one MCP JSON-RPC message (no reply for notifications or client responses)."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return rpc_error(None, -32600, "expected one JSON-RPC 2.0 message")
    method, ident = message.get("method"), message.get("id")
    if "id" in message and type(ident) not in (int, str):
        return rpc_error(None, -32600, "request id must be an integer or string")
    if method is None and "id" in message and ("result" in message or "error" in message):
        return None
    if not isinstance(method, str):
        return rpc_error(ident, -32600, "request method must be a string")
    params = message.get("params", {})
    if not isinstance(params, dict):
        return rpc_error(ident, -32602, "params must be an object")
    if "id" not in message:
        return None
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
        if not isinstance(name, str) or name not in TOOL_BY_NAME:
            return rpc_error(ident, -32602, f"unknown tool: {name}")
        args = params.get("arguments", {})
        meta = params.get("_meta")
        token = meta.get("progressToken") if isinstance(meta, dict) else None
        try:
            validate_arguments(name, args)
            if notify and name in SLOW_TOOLS and type(token) in (int, str):
                called = call_with_progress(lambda: server.call(name, args), notify, token, SLOW_TOOLS[name])
            else:
                called = server.call(name, args)
            result = tool_result(called)
        except sim.FAILURES as exc:
            result = {"content": text_content(f"{name} failed: {exc}"), "isError": True}
    else:
        return rpc_error(ident, -32601, f"method not found: {method}")
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def dispatch(server, message, notify=None):
    try:
        return handle(server, message, notify)
    except Exception:  # A server bug must not end the session.
        traceback.print_exc(file=sys.stderr)
        return rpc_error(message.get("id") if isinstance(message, dict) else None, -32603, "internal server error")


def serve_stdio(server):
    out = sys.stdout.buffer

    def send(message):
        out.write(json_text(message).encode("utf-8"))
        out.write(b"\n")
        out.flush()

    try:
        for raw in sys.stdin.buffer:
            if not raw.strip():
                continue
            try:
                message = json.loads(raw)
            except ValueError as exc:
                reply = rpc_error(None, -32700, f"parse error: {exc}")
            else:
                reply = dispatch(server, message, send)
            if reply is not None:
                send(reply)
    finally:
        server.close()


SESSION_ID = "Mcp-Session-Id"
PROTOCOL_HEADER = "MCP-Protocol-Version"
SSE_TYPE = "text/event-stream"


class HttpSession:
    def __init__(self, service, version):
        self.service = service
        self.version = version
        self.turn = threading.Condition()
        self.next_ticket = self.serving = 0
        self.stream_lock = threading.Lock()
        self.stream = None
        self.closed = False

    @contextmanager
    def ordered(self):
        """Admit one request at a time, in the order it arrived after reading its body."""
        with self.turn:
            ticket = self.next_ticket
            self.next_ticket += 1
            self.turn.wait_for(lambda: self.serving == ticket)
        try:
            yield
        finally:
            with self.turn:
                self.serving += 1
                self.turn.notify_all()

    def publish(self, message):
        with self.stream_lock:
            if self.stream is not None:
                self.stream.put(message)

    def close(self):
        with self.stream_lock:
            self.closed = True
            if self.stream is not None:
                self.stream.put(None)
        self.service.close()


class McpHttpServer(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, options):
        self.options = options
        self.targets = TargetCache(options)
        self.sessions = {}
        self.sessions_lock = threading.Lock()
        if ":" in options.host:
            self.address_family = socket.AF_INET6
        super().__init__((options.host, options.port), McpHttpHandler)
        host = f"[{options.host}]" if self.address_family == socket.AF_INET6 else options.host
        names = {host.lower()}
        if host.lower() in {"localhost", "127.0.0.1", "[::1]"}:
            names.update(("localhost", "127.0.0.1", "[::1]"))
        self.hosts = {f"{name}:{self.server_port}" for name in names}
        if self.server_port == 80:
            self.hosts.update(names)
        self.origins = {f"http://{authority}" for authority in self.hosts}
        self.url = f"http://{host}:{self.server_port}/mcp"

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class McpHttpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 30

    def log_message(self, *_args):
        pass

    def respond(self, code, body=None, *, session_id=None, allow=None, close=False):
        data = json_text(body).encode("utf-8") if body is not None else b""
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if body is not None:
            self.send_header("Content-Type", "application/json")
        if session_id:
            self.send_header(SESSION_ID, session_id)
        if allow:
            self.send_header("Allow", allow)
        if close:
            self.send_header("Connection", "close")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def fail(self, code, message, rpc_code=-32600):
        # Unread request bytes must not be mistaken for the next HTTP request.
        self.respond(code, rpc_error(None, rpc_code, message), close=True)

    def endpoint(self):
        hosts = self.headers.get_all("Host", ())
        origins = self.headers.get_all("Origin", ())
        if (len(hosts) != 1 or hosts[0].lower() not in self.server.hosts
                or (origins and (len(origins) != 1 or origins[0].lower() not in self.server.origins))):
            self.fail(403, "invalid Host or Origin")
            return False
        if self.path != "/mcp":
            self.fail(404, "MCP endpoint is /mcp")
            return False
        version = self.headers.get(PROTOCOL_HEADER)
        if version is not None and version not in PROTOCOL_VERSIONS:
            self.fail(400, f"unsupported MCP protocol version: {version}")
            return False
        return True

    def session(self, session_id):
        if not session_id:
            self.fail(400, f"{SESSION_ID} is required after initialize")
            return None
        with self.server.sessions_lock:
            session = self.server.sessions.get(session_id)
        if session is None:
            self.fail(404, "unknown or closed MCP session; initialize again")
            return None
        if self.headers.get(PROTOCOL_HEADER, session.version) != session.version:
            self.fail(400, f"{PROTOCOL_HEADER} must match the version negotiated at initialize")
            return None
        return session

    def do_POST(self):
        if not self.endpoint():
            return
        if self.headers.get_content_type() != "application/json":
            self.fail(415, "expected Content-Type: application/json")
            return
        lengths = self.headers.get_all("Content-Length", ())
        if (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                or self.headers.get("Transfer-Encoding")):
            self.fail(400, "expected one Content-Length and no Transfer-Encoding")
            return
        if len(lengths[0]) > 7 or int(lengths[0]) > 1 << 20:
            self.fail(413, "MCP request body exceeds 1 MiB")
            return
        size = int(lengths[0])
        try:
            data = self.rfile.read(size)
            if len(data) != size:
                self.fail(400, "incomplete request body")
                return
            message = json.loads(data)
        except ValueError as exc:
            self.fail(400, f"parse error: {exc}", -32700)
            return
        session_id = self.headers.get(SESSION_ID)
        initialize = isinstance(message, dict) and message.get("method") == "initialize"
        if initialize and session_id is None:
            service = Server(self.server.options, self.server.targets)
            reply = dispatch(service, message)
            if reply is None:
                self.fail(400, "initialize must be a request with an id")
            elif "result" not in reply:
                self.respond(400, reply)
            else:
                session_id = uuid4().hex
                with self.server.sessions_lock:
                    self.server.sessions[session_id] = HttpSession(service, reply["result"]["protocolVersion"])
                self.respond(200, reply, session_id=session_id)
            return
        session = self.session(session_id)
        if session is None:
            return
        if initialize:
            self.fail(400, "an initialized session cannot initialize again")
            return
        with session.ordered():
            if session.closed:
                self.fail(404, "MCP session is closed; initialize again")
                return
            reply = dispatch(session.service, message, session.publish)
            if reply is None:
                self.respond(202)
            else:
                self.respond(200, reply)

    def do_GET(self):
        if not self.endpoint():
            return
        session = self.session(self.headers.get(SESSION_ID))
        if session is None:
            return
        accepted = {part.split(";", 1)[0].strip() for part in self.headers.get("Accept", "").split(",")}
        if SSE_TYPE not in accepted:
            self.respond(405, allow="POST, DELETE", close=True)
            return
        events = queue.SimpleQueue()
        with session.stream_lock:
            if session.closed:
                self.fail(404, "MCP session is closed; initialize again")
                return
            if session.stream is not None:
                self.fail(409, "this session already has a progress stream")
                return
            session.stream = events
        try:
            self.send_response(200)
            self.send_header("Content-Type", SSE_TYPE)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            while True:
                try:
                    message = events.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    continue
                if message is None:
                    return
                self.wfile.write(f"event: message\ndata: {json_text(message)}\n\n".encode("utf-8"))
        except OSError:
            pass
        finally:
            with session.stream_lock:
                session.stream = None

    def do_DELETE(self):
        if not self.endpoint():
            return
        session_id = self.headers.get(SESSION_ID)
        session = self.session(session_id)
        if session is None:
            return
        with session.ordered():
            if session.closed:
                self.fail(404, "MCP session is closed; initialize again")
                return
            with self.server.sessions_lock:
                del self.server.sessions[session_id]
            session.close()
        self.respond(204, close=True)


def serve_http(options):
    try:
        httpd = McpHttpServer(options)
    except OSError as exc:
        # Windows exclusive binds also report WSAEACCES when another socket owns the port.
        if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) in (10048, 10013):
            print(f"warwin-mcp: port {options.port} is already in use", file=sys.stderr)
        else:
            print(f"warwin-mcp: cannot listen on {options.host}:{options.port}: {exc}", file=sys.stderr)
        return 2
    with httpd:
        print(f"warwin-mcp listening on {httpd.url}", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("install", "uninstall"):
        from warwin_mcp_config import registration

        return registration(argv)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.epilog = "Client registration: warwin-mcp.py {install,uninstall} --help"
    parser.add_argument("--vm", help="VM name in the library, bundle path or run directory (default $WARWIN_VM)")
    parser.add_argument("--vsock", help="vphoned's vsock socket (RUN/v.sock) or tcp:HOST:PORT")
    parser.add_argument("--cid", type=int)
    parser.add_argument("--headless", action="store_true", help="boot the phone without a display window")
    parser.add_argument("--http", action="store_true", help="serve MCP over HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP listen address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="HTTP listen port (default 8765; 0 picks a free port)")
    options = parser.parse_args(argv)
    if not 0 <= options.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if options.http:
        return serve_http(options)
    serve_stdio(Server(options))
    return 0


if __name__ == "__main__":
    sys.exit(main())
