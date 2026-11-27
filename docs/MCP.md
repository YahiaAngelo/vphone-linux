# MCP server: let a coding agent drive the VM

`tools/vphone-mcp.py` is a [Model Context Protocol](https://modelcontextprotocol.io) server
over stdio (JSON-RPC 2.0, one message per line). It gives an agent such as Claude Code or
Codex the iOS Simulator loop: look at the screen, read the accessibility tree, tap, type,
install and launch builds, read logs and crash reports, move files. It uses only the Python
standard library and the same operations as [`tools/vphone-sim.py`](APP-DEVELOPMENT-WINDOWS.md#simulator-commands),
so anything it does can be repeated by hand.

```text
python -B tools/vphone-mcp.py [--vm NAME|PATH] [--vsock TARGET] [--cid CID]
```

The VM is found as `vphone-sim.py` finds it: `--vm`, else `$VPHONE_VM`, else the only running
VM in `D:/vphone-windows/vms` (`$VSETUP_DEVICES`). It is looked up on every call, so the
server may start before the VM; the `boot` tool starts it.

## Register it

Paths below are the Windows workspace defaults; use forward slashes or escaped backslashes.

### Claude Code

```powershell
claude mcp add vphone --scope user -- D:/vphone-windows/toolchain/python-3.14.10/python.exe -B `
  D:/vphone-windows/vphone-linux/tools/vphone-mcp.py --vm final-1
claude mcp list
```

`--scope project` instead writes `.mcp.json` in the current project, which can be checked in
with the app's sources:

```json
{
  "mcpServers": {
    "vphone": {
      "command": "D:/vphone-windows/toolchain/python-3.14.10/python.exe",
      "args": ["-B", "D:/vphone-windows/vphone-linux/tools/vphone-mcp.py", "--vm", "final-1"]
    }
  }
}
```

The guest emulates its CPU, so calls take seconds (launch 15–40 s on a busy guest). If Claude
Code reports tool timeouts, start it with a larger limit, e.g. `$env:MCP_TOOL_TIMEOUT = '300000'`
(milliseconds).

### Codex

```powershell
codex mcp add vphone -- D:/vphone-windows/toolchain/python-3.14.10/python.exe -B `
  D:/vphone-windows/vphone-linux/tools/vphone-mcp.py --vm final-1
```

or in `~/.codex/config.toml`:

```toml
[mcp_servers.vphone]
command = "D:/vphone-windows/toolchain/python-3.14.10/python.exe"
args = ["-B", "D:/vphone-windows/vphone-linux/tools/vphone-mcp.py", "--vm", "final-1"]
startup_timeout_sec = 30
tool_timeout_sec = 300
```

## Tools

| Tool | What it does | vphoned / QEMU |
| --- | --- | --- |
| `screenshot` | JPEG image block, scaled in the guest (`max_dimension`, default 1000 px), plus the screen size in points | `screen.screenshot` |
| `describe_ui` | Visible accessibility elements of the frontmost app: role, label, identifier, value, frame and tap point in points (`format` text or json) | `ui.tree` |
| `tap` | Tap `x`,`y` (points), or the element matching `text`/`identifier` (`role`, `match`, `index`); `kind` double or long | `input.tap`, `ui.tap_element`, … |
| `swipe` | One-finger drag between two points | `input.swipe` |
| `type_text` | Type into the focused field, key by key or `paste` | `input.type`, `input.paste` |
| `press_key` | return, tab, escape, arrows, letters, `cmd+a` … | `input.key` |
| `press_button` | home, lock (checked), power, volume-up/down, mute, wake, app-switcher | `input.button`; app switcher: bottom-edge `input.touch` |
| `wait_for_element` | Wait for an element to appear or (`gone`) disappear | `ui.wait`, `ui.wait_gone` |
| `list_apps`, `install_app`, `launch_app`, `terminate_app`, `uninstall_app` | App lifecycle; install signs the .ipa in the guest | `apps.*`, `tools/install-ipa.py` |
| `open_url` | Open a URL or URL scheme | `apps.open_url` |
| `logs` | `capture` the lines of the next N s, or `start` a background collector, then `read` (`tail`, `since` seconds) and `stop` | `logs.syslog` (≤60 s windows, chained in 10 s batches) |
| `crash_reports` | List crash reports, or summarize one (termination reason, crashed thread) | `logs.crashes`, `logs.crash` |
| `files` | `list`, `read`, `push`, `pull`, `remove`, `container`; with `bundle_id` paths are relative to the app's data container, pushed files are chowned to mobile | `files.*`, `PUT/GET /v1/files/content`, `apps.data_dir` |
| `status` | Run, QEMU PID, iOS version, lock state, screen metrics, foreground app | `/v1/health`, `device.snapshot`, `display.metrics` |
| `unlock` | Light the screen and dismiss the Lock Screen (falls back to a QMP touchscreen swipe) | `screen.unlock`, QMP `input-send-event` |
| `boot`, `shutdown` | `setup/start-vm-windows.py [--stop]` | supervisor, `system.shutdown` |

Errors come back as tool results with `isError: true` and vphoned's message, e.g.
`frontmost application could not be verified` when no app is in front, or `device_locked`.

Not offered because neither vphoned nor QEMU can do it: remote (APNs) notifications, privacy
(TCC) grants, light/dark appearance, log history before the call (the guest has no `log`
binary; start a collector first), and video (record with `vphone-sim.py io recordVideo`).

## Test it

`tools/test-vphone-mcp.py` is a small client: it starts the server, runs `initialize`,
`tools/list`, then `screenshot` and `describe_ui`, plus any `--call TOOL JSON`, and keeps the
transcript, image and text results:

```powershell
& $py -B tools/test-vphone-mcp.py D:/vphone-windows/logs/sim/mcp --vm final-1 `
  --call launch_app '{\"bundle_id\":\"com.vphone.windows.objc\"}' --call describe_ui '{}' `
  --call tap '{\"identifier\":\"tap-button\"}'
```
