#!/usr/bin/env python3
"""Talk to tools/vphone-mcp.py as an MCP client does and keep what it answers.

    python -B tools/test-vphone-mcp.py OUTDIR [--vm NAME] [--call TOOL JSON]...

Runs initialize, notifications/initialized, tools/list, then tools/call screenshot and describe_ui
(and every --call) against the running VM. Writes OUTDIR/transcript.jsonl (each request and reply,
images shortened), OUTDIR/screenshot.jpg and OUTDIR/<tool>.txt; exits 1 if a call failed.
"""
import argparse
import base64
import json
from pathlib import Path
import subprocess
import sys
import time

SERVER = Path(__file__).resolve().parent / "vphone-mcp.py"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("--vm")
    parser.add_argument("--call", nargs=2, action="append", default=[], metavar=("TOOL", "JSON"))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    server = subprocess.Popen([sys.executable, "-B", SERVER, *(["--vm", args.vm] if args.vm else [])],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    transcript = (args.out / "transcript.jsonl").open("w", encoding="utf-8")
    ids = iter(range(1, 1000))
    failed = False

    def send(method, params=None, notify=False):
        message = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
        if not notify:
            message["id"] = next(ids)
        server.stdin.write(json.dumps(message).encode() + b"\n")
        server.stdin.flush()
        transcript.write(json.dumps({"send": message}) + "\n")
        if notify:
            return None
        start = time.monotonic()
        reply = json.loads(server.stdout.readline())
        shown = json.loads(json.dumps(reply))
        for part in (shown.get("result") or {}).get("content") or []:
            if part.get("type") == "image":
                part["data"] = f"<{len(part['data'])} base64 characters>"
        transcript.write(json.dumps({"reply": shown, "seconds": round(time.monotonic() - start, 2)}) + "\n")
        transcript.flush()
        if reply.get("id") != message["id"]:
            raise RuntimeError(f"reply id {reply.get('id')} for request {message['id']}")
        return reply

    try:
        init = send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "test-vphone-mcp", "version": "1"}})
        print(f"initialize: {init['result']['serverInfo']} protocol {init['result']['protocolVersion']}")
        send("notifications/initialized", notify=True)
        tools = send("tools/list")["result"]["tools"]
        print(f"tools/list: {len(tools)} tools: {' '.join(t['name'] for t in tools)}")
        for n, (name, arguments) in enumerate([("screenshot", {"max_dimension": 800}), ("describe_ui", {}),
                                               *((tool, json.loads(a)) for tool, a in args.call)], 1):
            start = time.monotonic()
            result = send("tools/call", {"name": name, "arguments": arguments})["result"]
            seconds = time.monotonic() - start
            texts = []
            for part in result["content"]:
                if part["type"] == "image":
                    path = args.out / f"{n:02d}-{name}.{part['mimeType'].split('/')[-1].replace('jpeg', 'jpg')}"
                    path.write_bytes(base64.b64decode(part["data"]))
                    texts.append(f"[image {part['mimeType']} -> {path}]")
                else:
                    texts.append(part["text"])
            (args.out / f"{n:02d}-{name}.txt").write_text("\n".join(texts) + "\n", encoding="utf-8")
            failed |= result.get("isError", False)
            print(f"tools/call {name} ({seconds:.1f} s){' ERROR' if result.get('isError') else ''}: "
                  f"{' | '.join(texts)[:300]}")
    finally:
        server.stdin.close()
        server.wait(30)
        transcript.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
