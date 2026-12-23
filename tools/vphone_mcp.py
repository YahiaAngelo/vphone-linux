#!/usr/bin/env python3
"""An MCP server for the running phone, on stdin/stdout (`vphone mcp`).

Lets a coding agent install an app, look at the screen, tap, read logs and crashes. Add it to a
client with the command `vphone` and the argument `mcp`, e.g.

    claude mcp add vphone -- vphone mcp

It acts on the running VM; with several, `vphone mcp --vm NAME`. Tools that change the phone work
only on that VM. Standard library only.
"""
import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vphone_dev as dev  # noqa: E402
from vphone_guest import GuestError, running_vms  # noqa: E402

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LIMIT = 60000                           # characters of one text answer


def S(description):
    return {"type": "string", "description": description}


def N(description):
    return {"type": "number", "description": description}


def text(value):
    s = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(s) > LIMIT:
        s = s[:LIMIT] + f"\n(cut: {len(s)} characters in all)"
    return [{"type": "text", "text": s}]


def t_status(g, a):
    return text({"vms": running_vms(), "health": g.health()})


def t_screenshot(g, a):
    return [{"type": "image", "mimeType": "image/jpeg", "data": g.rpc("screen.screenshot")["data"]}]


def t_ui(g, a):
    return text(g.rpc("ui.tree", 90, **({"clickable_only": True} if a.get("clickable_only") else {})))


def t_tap(g, a):
    if "x" in a and "y" in a:
        return text(g.rpc("input.tap", x=a["x"], y=a["y"]))
    if not a.get("text"):
        raise GuestError("give x and y, or text")
    return text(g.rpc("ui.tap_element", text=a["text"]))


def t_swipe(g, a):
    return text(g.rpc("input.swipe", **a))


def t_type(g, a):
    return text(g.rpc("input.type", 120, text=a["text"]))


def t_button(g, a):
    return text(dev.button(g, a["name"]))


def t_wait(g, a):
    seconds = a.get("timeout", 20)
    return text(g.rpc("ui.wait_gone" if a.get("gone") else "ui.wait", seconds + 30, text=a["text"], timeout=seconds))


def t_apps(g, a):
    apps = g.rpc("apps.list").get("apps", [])
    want = a.get("filter", "").lower()
    return text([x for x in apps if want in json.dumps(x).lower()])


def t_install(g, a):
    info = dev.install(g, a["ipa_path"])
    out = {"bundle_id": info["CFBundleIdentifier"], "executable": info["CFBundleExecutable"]}
    if a.get("launch", True):
        out["pid"] = g.rpc("apps.launch", 180, bundle_id=out["bundle_id"]).get("pid")
    return text(out)


def t_launch(g, a):
    return text(g.rpc("apps.launch", 180, bundle_id=a["bundle_id"]))


def t_terminate(g, a):
    return text(g.rpc("apps.terminate", bundle_id=a["bundle_id"]))


def t_logs(g, a):
    seconds = min(max(a.get("seconds", 5), 1), 60)
    r = g.rpc("logs.syslog", seconds + 60, seconds=seconds, process=a["process"], max_lines=2000)
    lines = [dev.log_line(e) for e in r.get("entries") or []
             if not a.get("subsystem") or e.get("subsystem") == a["subsystem"]]
    return text("\n".join(lines) or "(no log lines in that time)")


def t_crashes(g, a):
    crashes = sorted(g.rpc("logs.crashes")["crashes"], key=lambda c: c["mtime"], reverse=True)
    if not a.get("process"):
        return text([c["name"] for c in crashes[:30]])
    match = [c for c in crashes if a["process"] in (c["process"], c["name"])]
    if not match:
        raise GuestError(f"no crash report of {a['process']}")
    return text(dev.crash_text(g.download(match[0]["path"]).decode(errors="replace")))


def t_exec(g, a):
    return text(g.run([a["program"], *a.get("args", [])], timeout=min(a.get("timeout", 60), 600)))


def t_js(g, a):
    return text(g.rpc("script.eval", 130, source=a["source"], timeout=120))


def t_read_file(g, a):
    return text(g.download(a["path"], limit=1 << 20).decode(errors="replace"))


def vphone(a, *command):
    """`vphone COMMAND`, in a process of its own: this one's stdout is the protocol's."""
    r = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vphone_dev.py"),
                        *command], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1200)
    if r.returncode:
        raise GuestError(r.stderr.strip().splitlines()[-1] if r.stderr.strip() else f"exit {r.returncode}")
    return text(r.stdout.strip())


def this_vm(g):
    return next(v["vm"] for v in running_vms() if v["cid"] == g.cid)


def t_save(g, a):
    return vphone(a, "save", a["name"], "--vm", this_vm(g), *(["--replace"] if a.get("replace") else []))


def t_go_back(g, a):
    return vphone(a, "resume", this_vm(g), a["name"], "--now")


def t_saves(g, a):
    return vphone(a, "saves", this_vm(g), "--json")


# name: (function, description, properties, required, changes the phone)
TOOLS = {
    "status": (t_status, "The running VMs and whether iOS answers.", {}, [], False),
    "screenshot": (t_screenshot, "A picture of the phone's screen, in pixels; taps are in points (pixels / 3 at the "
                   "phone's native resolution). System alerts show only here, not in ui.", {}, [], False),
    "ui": (t_ui, "The elements on the screen, with roles, texts and frames in screen points.",
           {"clickable_only": {"type": "boolean"}}, [], False),
    "tap": (t_tap, "Tap a point (x, y in screen points) or the element with this text.",
            {"x": N("points"), "y": N("points"), "text": S("part of the element's text")}, [], True),
    "swipe": (t_swipe, "Swipe between two points, in screen points.",
              {"x1": N("from"), "y1": N("from"), "x2": N("to"), "y2": N("to")}, ["x1", "y1", "x2", "y2"], True),
    "type_text": (t_type, "Type into the focused field.", {"text": S("what to type")}, ["text"], True),
    "button": (t_button, "Press a hardware button.",
               {"name": {"type": "string", "enum": ["home", "lock", "volume-up", "volume-down"]}}, ["name"], True),
    "wait_for": (t_wait, "Wait until an element with this text appears (or, with gone, disappears).",
                 {"text": S("part of the element's text"), "gone": {"type": "boolean"}, "timeout": N("seconds")},
                 ["text"], False),
    "list_apps": (t_apps, "The installed apps.", {"filter": S("only apps containing this")}, [], False),
    "install_app": (t_install, "Install an .ipa from this PC (unsigned is fine) and launch it.",
                    {"ipa_path": S("absolute path on this PC"), "launch": {"type": "boolean"}}, ["ipa_path"], True),
    "launch_app": (t_launch, "Open an app.", {"bundle_id": S("e.g. com.apple.Preferences")}, ["bundle_id"], True),
    "terminate_app": (t_terminate, "End an app.", {"bundle_id": S("bundle id")}, ["bundle_id"], True),
    "app_logs": (t_logs, "Collect a process's log for some seconds, starting now.",
                 {"process": S("the executable's name"), "seconds": N("1 to 60, default 5"),
                  "subsystem": S("only this os.Logger subsystem")}, ["process"], False),
    "crashes": (t_crashes, "List crash reports, or read the newest one of a process.",
                {"process": S("process or report name")}, [], False),
    "exec": (t_exec, "Run a program in the phone as root. A new phone has /bin/ps but no sh, ls or cat: use "
             "javascript (fs.ls) and read_file for files.",
             {"program": S("absolute path in the phone"), "args": {"type": "array", "items": {"type": "string"}},
              "timeout": N("seconds")}, ["program"], True),
    "javascript": (t_js, "Run JavaScript with Objective-C access in the phone (globals: ObjC, api, fs, proc).",
                   {"source": S("the script")}, ["source"], True),
    "read_file": (t_read_file, "Read a text file of the phone (up to 1 MiB).", {"path": S("path in the phone")},
                  ["path"], False),
    "save_phone": (t_save, "Save the whole running phone (memory, open apps, disks), to go back to it later. Do this "
                   "before something risky. It pauses for some seconds; the call takes 1 to 3 minutes.",
                   {"name": S("letters, digits, '.', '_' and '-'"), "replace": {"type": "boolean"}}, ["name"], False),
    "saved_phones": (t_saves, "List the saved states of this phone.", {}, [], False),
    "go_back": (t_go_back, "Go back to a saved state, in seconds. Everything the phone did since then is lost.",
                {"name": S("the saved state")}, ["name"], True),
}


def describe():
    return [{"name": n, "description": d,
             "inputSchema": {"type": "object", "properties": p, "required": r, "additionalProperties": False},
             "annotations": {"readOnlyHint": not changes}}
            for n, (_, d, p, r, changes) in TOOLS.items()]


def handle(args, m):
    """The reply to one message, or None for a notification."""
    method, params = m.get("method"), m.get("params") or {}
    if "id" not in m:
        return None
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "vphone", "version": "0.9.1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": describe()}
    elif method == "tools/call":
        name, given = params.get("name"), params.get("arguments") or {}
        if name not in TOOLS:
            return {"error": {"code": -32602, "message": f"unknown tool {name}"}}
        missing = [k for k in TOOLS[name][3] if k not in given]
        try:
            if missing:
                raise GuestError(f"missing: {', '.join(missing)}")
            result = {"content": TOOLS[name][0](dev.pick_guest(args), given)}
        except (GuestError, OSError, KeyError, ValueError, TypeError) as e:
            result = {"content": text(f"{type(e).__name__}: {e}" if not isinstance(e, GuestError) else str(e)),
                      "isError": True}
    else:
        return {"error": {"code": -32601, "message": f"no method {method}"}}
    return {"result": result}


def main():
    ap = argparse.ArgumentParser(prog="vphone mcp", description=__doc__.splitlines()[0])
    ap.add_argument("--vm")
    ap.add_argument("--cid", type=int)
    args = ap.parse_args()
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            m = json.loads(line)
        except ValueError:
            r, i = {"error": {"code": -32700, "message": "not JSON"}}, None
        else:
            if not isinstance(m, dict):
                r, i = {"error": {"code": -32600, "message": "one message a line"}}, None
            else:
                r, i = handle(args, m), m.get("id")
        if r is not None:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": i, **r}) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
