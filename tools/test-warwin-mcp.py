#!/usr/bin/env python3
"""Host-only tests and a short loopback microbenchmark for Warwin's MCP server."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import io
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
mcp = importlib.import_module("warwin-mcp")
import warwin_mcp_config as config

SCRIPT = Path(__file__).with_name("warwin-mcp.py").resolve()
FRAME = {"point_width": 430, "point_height": 932, "width": 461, "height": 1000, "coordinate_scale": 1.07,
         "mime_type": "image/jpeg", "data": base64.b64encode(b"x" * 120000).decode()}
GUEST_RESULTS = {"screen.screenshot": FRAME,
                 "files.plist": {"plist": {"ProductVersion": "26", "ProductBuildVersion": "fake"}},
                 "ui.tree": {"pid": 123, "count": 1, "elements": [{"role": "button", "label": "Home"}]},
                 "input.tap": {"ok": True}}


class Guest(BaseHTTPRequestHandler):
    """One HTTP request per connection, after the same CONNECT handshake as the vsock mux."""
    protocol_version = "HTTP/1.1"

    def handle(self):
        with self.server.connections_lock:
            self.server.connections += 1
        if self.rfile.readline() == b"CONNECT 1339\n":
            self.wfile.write(b"OK 1339\n")
            self.handle_one_request()

    def answer(self, body, status=200):
        self.send_response_only(status)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer(b'{"ok":true,"capabilities":[]}')

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if self.server.failure == "transport":
            return
        if self.server.failure == "rpc":
            self.answer(b'{"error":"guest rejected the operation"}', 409)
            return
        method = json.loads(raw)["method"]
        self.answer(BODIES.get(method, b'{"result":{}}'))

    def log_message(self, *_args):
        pass


BODIES = {method: json.dumps({"result": value}).encode() for method, value in GUEST_RESULTS.items()}


@contextmanager
def thread_server(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(2)


@contextmanager
def guest_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Guest)
    server.failure = None
    server.connections = 0
    server.connections_lock = threading.Lock()
    with thread_server(server):
        yield server, f"tcp:127.0.0.1:{server.server_port}"


def options(**kwargs):
    return argparse.Namespace(**({"vm": None, "vsock": None, "cid": None, "headless": False,
                                  "host": "127.0.0.1", "port": 0} | kwargs))


def rpc(method, params=None, ident=1):
    msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if ident is not None:
        msg["id"] = ident
    return msg


def call(name, arguments=None, **meta):
    return rpc("tools/call", {"name": name, "arguments": arguments or {}, "_meta": meta})


class ToolTests(unittest.TestCase):
    def test_cache_survives_guest_errors_and_refreshes_after_transport_failure(self):
        with guest_server() as (guest, endpoint), patch.object(mcp.sim, "resolve", wraps=mcp.sim.resolve) as resolve:
            service = mcp.Server(options(vsock=endpoint))
            args = {"x": 10, "y": 20}
            self.assertFalse(mcp.handle(service, call("tap", args))["result"]["isError"])
            guest.failure = "rpc"
            self.assertIn("guest rejected", mcp.handle(service, call("tap", args))["result"]["content"][0]["text"])
            self.assertEqual(resolve.call_count, 1)
            guest.failure = "transport"
            reply = mcp.handle(service, call("tap", args))["result"]
            self.assertTrue(reply["isError"])
            self.assertIn("no operation was retried", reply["content"][0]["text"])
            self.assertEqual(guest.connections, 3)
            self.assertEqual(resolve.call_count, 1)
            guest.failure = None
            self.assertFalse(mcp.handle(service, call("tap", args))["result"]["isError"])
            self.assertEqual(resolve.call_count, 2)
            self.assertEqual(guest.connections, 4)

    def test_headless_uses_existing_boot_path_and_reports_progress(self):
        with patch.object(mcp.sim, "start_vm", return_value="ready") as boot:
            service = mcp.Server(options(vm="phone-a", headless=True))
            events = []
            result = mcp.handle(service, call("boot", {"window": True}, progressToken="test"), events.append)["result"]
            self.assertFalse(result["isError"])
            boot.assert_called_once_with("phone-a", window=False)
            self.assertEqual([e["method"] for e in events], ["notifications/progress"] * 2)
            self.assertEqual([e["params"]["progressToken"] for e in events], ["test"] * 2)
            self.assertLess(events[0]["params"]["progress"], events[1]["params"]["progress"])
            service = mcp.Server(options(vm="phone-b"))
            self.assertFalse(mcp.handle(service, call("boot"))["result"]["isError"])
            boot.assert_called_with("phone-b", window=True)

    def test_output_schema_and_validation(self):
        with guest_server() as (guest, endpoint):
            service = mcp.Server(options(vsock=endpoint))
            screenshot = mcp.handle(service, call("screenshot"))["result"]
            image = screenshot["content"][0]
            self.assertEqual((image["data"], image["mimeType"]), (FRAME["data"], FRAME["mime_type"]))
            self.assertEqual(screenshot["structuredContent"]["point_width"], FRAME["point_width"])
            ui = mcp.handle(service, call("describe_ui", {"format": "json"}))["result"]
            self.assertEqual(ui["structuredContent"]["elements"][0]["label"], "Home")
            self.assertEqual(json.loads(ui["content"][0]["text"]), ui["structuredContent"])
            tools = mcp.handle(service, rpc("tools/list"))["result"]["tools"]
            screenshot_tool = next(t for t in tools if t["name"] == "screenshot")
            self.assertTrue(screenshot_tool["annotations"]["readOnlyHint"])
            self.assertEqual(set(screenshot_tool["outputSchema"]["required"]), set(screenshot["structuredContent"]))
            bad = mcp.handle(service, call("tap", {"x": True, "y": 1}))["result"]
            self.assertTrue(bad["isError"])
            self.assertIn("x must be of type number", bad["content"][0]["text"])
            self.assertEqual(guest.connections, 2)


def http_request(port, method, message=None, *, headers=None, path="/mcp"):
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    body = json.dumps(message) if message is not None else None
    try:
        connection.request(method, path, body, {"Accept": "application/json, text/event-stream",
                                                "Content-Type": "application/json"} | (headers or {}))
        reply = connection.getresponse()
        data = reply.read()
        return reply.status, dict(reply.getheaders()), json.loads(data) if data else None
    finally:
        connection.close()


def initialize(port):
    code, headers, body = http_request(port, "POST", rpc("initialize", {"protocolVersion": "2025-11-25"}))
    assert code == 200, (code, body)
    return {mcp.SESSION_ID: headers[mcp.SESSION_ID], mcp.PROTOCOL_HEADER: body["result"]["protocolVersion"]}


class HttpTests(unittest.TestCase):
    def test_session_lifecycle_and_origin(self):
        with thread_server(mcp.McpHttpServer(options())) as server:
            port = server.server_port
            msg = rpc("initialize")
            for bad in ({"Origin": "https://remote.invalid"}, {"Origin": "null"}, {"Host": f"remote.invalid:{port}"}):
                self.assertEqual(http_request(port, "POST", msg, headers=bad)[0], 403)
            self.assertEqual(http_request(port, "POST", msg, path="/other")[0], 404)
            self.assertEqual(http_request(port, "POST", rpc("ping"))[0], 400)
            headers = initialize(port)
            self.assertEqual(http_request(port, "POST", rpc("notifications/initialized", ident=None),
                                          headers=headers)[0::2], (202, None))
            code, _, body = http_request(port, "POST", rpc("tools/list"), headers=headers)
            self.assertEqual(code, 200)
            self.assertEqual(body["result"]["tools"], mcp.TOOLS)
            self.assertEqual(http_request(port, "POST", rpc("ping"), headers=headers | {mcp.PROTOCOL_HEADER: "x"})[0], 400)
            self.assertEqual(http_request(port, "GET", headers=headers | {"Accept": "application/json"})[0], 405)
            self.assertEqual(http_request(port, "DELETE", headers=headers)[0], 204)
            self.assertEqual(http_request(port, "POST", rpc("ping"), headers=headers)[0], 404)

    def test_serializes_each_session_without_blocking_other_sessions(self):
        entered, release = threading.Event(), threading.Event()

        def boot(*_args, **_kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return "ready"

        with patch.object(mcp.sim, "start_vm", side_effect=boot), thread_server(mcp.McpHttpServer(options())) as server:
            port = server.server_port
            first, second = initialize(port), initialize(port)
            with ThreadPoolExecutor(2) as workers:
                try:
                    pending = workers.submit(http_request, port, "POST", call("boot"), headers=first)
                    self.assertTrue(entered.wait(3))
                    queued = workers.submit(http_request, port, "POST", rpc("ping"), headers=first)
                    self.assertEqual(http_request(port, "POST", rpc("ping"), headers=second)[0], 200)
                    self.assertFalse(queued.done())
                finally:
                    release.set()
                self.assertFalse(pending.result()[2]["result"]["isError"])
                self.assertEqual(queued.result()[0], 200)

    def test_progress_stream_and_json_result(self):
        with patch.object(mcp.sim, "install", return_value="installed"), thread_server(mcp.McpHttpServer(options(
                vsock="tcp:127.0.0.1:1"))) as server:
            port = server.server_port
            headers = initialize(port)
            listener = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                listener.request("GET", "/mcp", headers=headers | {"Accept": "text/event-stream"})
                events = listener.getresponse()
                self.assertEqual(events.getheader("Content-Type"), "text/event-stream")
                self.assertEqual(events.fp.readline(), b": connected\n")
                code, _, reply = http_request(port, "POST", call("install_app", {"ipa": "a.ipa"}, progressToken=7),
                                              headers=headers)
                self.assertEqual(code, 200)
                self.assertFalse(reply["result"]["isError"])
                self.assertEqual(events.fp.readline(), b"\n")
                for _ in range(2):
                    self.assertEqual(events.fp.readline(), b"event: message\n")
                    event = json.loads(events.fp.readline().removeprefix(b"data: "))
                    self.assertEqual(event["params"]["progressToken"], 7)
                    self.assertEqual(events.fp.readline(), b"\n")
                self.assertEqual(http_request(port, "DELETE", headers=headers)[0], 204)
            finally:
                listener.close()

    def test_http_ignores_eof_and_rejects_busy_port(self):
        with subprocess.Popen([sys.executable, "-B", SCRIPT, "--http", "--port", "0"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            try:
                # Probe readiness via the flushed contract line before attempting the first RPC.
                ready = child.stdout.readline().strip()
                self.assertRegex(ready, r"^warwin-mcp listening on http://127\.0\.0\.1:[0-9]+/mcp$")
                port = int(ready.removesuffix("/mcp").rsplit(":", 1)[1])
                initialize(port)
                other = subprocess.run([sys.executable, "-B", SCRIPT, "--http", "--port", str(port)],
                                       capture_output=True, text=True, timeout=3)
                self.assertEqual((other.returncode, other.stdout, other.stderr),
                                 (2, "", f"warwin-mcp: port {port} is already in use\n"))
            finally:
                child.terminate()
                child.wait(3)

    def test_stdio_default(self):
        process = subprocess.run([sys.executable, "-B", SCRIPT],
                                 input=json.dumps(rpc("initialize", {"protocolVersion": "2024-11-05"})) + "\n",
                                 text=True, capture_output=True, timeout=5, check=True)
        self.assertEqual(process.stderr, "")
        self.assertEqual(json.loads(process.stdout)["result"]["protocolVersion"], "2024-11-05")


class ClientTests(unittest.TestCase):
    @contextmanager
    def home(self):
        with tempfile.TemporaryDirectory(dir=SCRIPT.parent) as folder:
            home = Path(folder)
            with patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}, clear=True):
                with patch.object(config.shutil, "which", return_value=None):
                    yield home

    def run_registration(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(config.registration(args), 0)
        return out.getvalue().splitlines()

    def test_add_update_remove_preserves_fixture_configs(self):
        with self.home() as home:
            fixtures = {
                "claude": (home / ".claude.json", b'{\r\n  "mcpServers": {"other": {"command": "x"}},\r\n  "keep": 42\r\n}\r\n'),
                "codex": (home / ".codex/config.toml", b'# keep\r\n[\"mcp_servers\".other]\r\ncommand = \"x\"\r\n'),
                "omp": (home / ".omp/agent/mcp.json", b'{\"mcpServers\": {\"other\": {\"command\":\"x\"}}, \"disabledServers\": []}\n'),
                "opencode": (home / ".config/opencode/opencode.jsonc",
                             b'{\"mcp\": {\"other\": {\"type\":\"local\", \"command\":[\"x\"]}, // keep\n}, \"theme\": \"z\",}\n'),
            }
            for path, original in fixtures.values():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(original)
            lines = self.run_registration("install", "all", "--vm", "a b", "--headless", "--dry-run")
            self.assertTrue(all(line.startswith(f"{client}: added ") for client, line in zip(fixtures, lines, strict=True)))
            for path, original in fixtures.values():
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(path.with_name(path.name + ".warwin-bak").exists())
            self.run_registration("install", "all", "--vm", "a b", "--headless")
            for client, (path, original) in fixtures.items():
                current = path.read_bytes()
                if client == "codex":
                    self.assertTrue(current.startswith(original))
                    entry = tomllib.loads(current.decode())["mcp_servers"]["warwin"]
                else:
                    entry = config.JsonSpans(current.decode()).data["mcp" if client == "opencode" else
                                                                   "mcpServers"]["warwin"]
                command = entry["command"]
                argv = command if isinstance(command, list) else [command, *entry["args"]]
                self.assertEqual(argv, [sys.executable, "-B", str(SCRIPT), "--vm", "a b", "--headless"])
                stamp = path.stat().st_mtime_ns
                self.assertEqual(self.run_registration("install", client, "--vm", "a b", "--headless"),
                                 [f"{client}: updated {path}"])
                self.assertEqual(path.stat().st_mtime_ns, stamp)
                self.assertEqual(path.read_bytes(), current)
            url = "http://127.0.0.1:8765/mcp"
            self.run_registration("install", "all", "--http", url)
            for client, (path, original) in fixtures.items():
                current = path.read_text(encoding="utf-8")
                if client == "codex":
                    entry = tomllib.loads(current)["mcp_servers"]["warwin"]
                else:
                    entry = config.JsonSpans(current).data["mcp" if client == "opencode" else "mcpServers"]["warwin"]
                self.assertEqual(entry["url"], url)
                self.assertNotIn("command", entry)
                self.assertEqual(path.with_name(path.name + ".warwin-bak").read_bytes(), original)
            self.run_registration("uninstall", "all")
            for path, original in fixtures.values():
                self.assertEqual(path.read_bytes(), original)
            self.assertEqual(self.run_registration("uninstall", "all"),
                             [f"{client}: not installed (skipped)" for client in fixtures])

    def test_version_two_opencode_and_named_omp_profile(self):
        with self.home() as home, patch.dict(os.environ, {"OMP_PROFILE": "work"}):
            open_config = home / ".config/opencode/opencode.json"
            open_config.parent.mkdir(parents=True)
            open_config.write_text('{"mcp":{"servers":{"other":{"type":"local","command":["x"]}}}}', encoding="utf-8")
            omp_config = home / ".omp/profiles/work/agent/mcp.json"
            omp_config.parent.mkdir(parents=True)
            self.run_registration("install", "opencode", "omp")
            self.assertIn("warwin", json.loads(open_config.read_text(encoding="utf-8"))["mcp"]["servers"])
            self.assertIn("warwin", json.loads(omp_config.read_text(encoding="utf-8"))["mcpServers"])

    def test_codex_ignores_table_shape_inside_multiline_strings(self):
        text = ('text = """hello\n[mcp_servers.warwin]\nworld"""\n\n'
                ' [ "mcp_servers" . "warwin" ]\nurl = "http://localhost:1/old"\n\n'
                '# keep the comment above the next table\n[mcp_servers.other]\ncommand = "keep"\n')
        updated, action = config.edit_codex(text, {"url": "http://localhost:1/mcp"})
        self.assertEqual(action, "updated")
        self.assertEqual(updated, text.replace(' [ "mcp_servers" . "warwin" ]\nurl = "http://localhost:1/old"',
                                               '[mcp_servers.warwin]\nurl = "http://localhost:1/mcp"'))


def benchmark():
    with tempfile.TemporaryDirectory(dir=SCRIPT.parent) as folder, guest_server() as (_, endpoint):
        library = Path(folder)
        for i in range(12):
            phone = library / f"phone-{i}"
            phone.mkdir()
            (phone / "config.plist").touch()
            (phone / "cid").write_text("3", encoding="ascii")
            (phone / "state.json").write_text("{}", encoding="ascii")
        phone = library / "phone-0"
        (phone / "launch.json").write_text(json.dumps({"vsock_uds": endpoint, "name": "fake"}), encoding="utf-8")
        state = {"mode": "normal", "ports": {"qmp": None}, "pids": {}, "ecid": "fake"}

        def running(path):
            (path / "cid").read_bytes()
            (path / "state.json").read_bytes()
            return (path, state, json.loads((path / "launch.json").read_bytes())) if path == phone else None

        def measure(label, operation):
            operation()
            samples = []
            for _ in range(60):
                start = time.perf_counter_ns()
                operation()
                samples.append((time.perf_counter_ns() - start) / 1000)
            print(f"{label}: p50={statistics.median(samples):.1f} µs p95={sorted(samples)[56]:.1f} µs")

        server = mcp.Server(options())
        with patch.object(mcp.sim, "library", return_value=library), patch.object(mcp.sim, "running", side_effect=running):
            target = server.target()
            measure("target resolution", server.target)
            measure("connection", lambda: mcp.sim.connect(target.cid, target.vsock).close())
            measure("vphoned tap RPC", lambda: target.rpc("input.tap", x=1, y=1))
            measure("guest frame JSON parse", lambda: json.loads(BODIES["screen.screenshot"]))
            measure("base64 roundtrip (old path)",
                    lambda: base64.b64encode(base64.b64decode(FRAME["data"], validate=True)).decode())
            measure("screenshot RPC + repacking", lambda: server.tool_screenshot({}))
            for name, args in (("tap", {"x": 1, "y": 1}), ("describe_ui", {}), ("status", {}), ("screenshot", {})):
                msg = call(name, args)
                measure(f"{name} serialized", lambda: mcp.json_text(mcp.handle(server, msg)).encode())


if __name__ == "__main__":
    if sys.argv[1:] == ["--benchmark"]:
        benchmark()
    else:
        unittest.main()
