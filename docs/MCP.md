# Drive a Warwin phone over MCP

`tools/warwin-mcp.py` gives [MCP](https://modelcontextprotocol.io) clients the same iOS tools as [`warwin-sim.py`](APP-DEVELOPMENT-WINDOWS.md#simulator-commands): see the screen, find accessibility elements, tap and type, install local builds, read logs, move files, and boot or shut down the phone. It needs only Python and its standard library.

## Start the server

For a packaged Warwin install, run these PowerShell examples from the Warwin folder:

```powershell
$py = '.\runtime\python\python.exe'
$mcp = '.\runtime\warwin\tools\warwin-mcp.py'
```

For a development checkout, point `$py` at the workspace Python and `$mcp` at `tools/warwin-mcp.py` instead.

**Stdio (default):** The client launches the command and exchanges newline-delimited JSON-RPC. No port is opened; no Warwin terminal needs to be running.

```powershell
& $py -B $mcp --vm final-1
```

**HTTP:** In the Warwin terminal, press **`m`** to turn the MCP server on or off. Use the URL shown in the terminal. If running without the terminal, start Streamable HTTP yourself:

```powershell
& $py -B $mcp --http --host 127.0.0.1 --port 8765 --vm final-1
```

The default endpoint is `http://127.0.0.1:8765/mcp`. The process prints one readiness line; stop it with Ctrl+C or by terminating the MCP process. Stopping MCP does not shut down the phone. HTTP is unauthenticated and can control the guest and transfer files to or from the host: **keep it on loopback and do not expose it to untrusted users or networks**. Invalid `Host` or browser `Origin` headers are rejected; native clients need no `Origin`.

**Headless:** Add `--headless` to either command. The MCP `boot` tool then starts a normal iOS boot with the GPU attached but no phone window. Screenshots and inputs still work. It does not hide an already-open window or restart a running phone. You can use `boot` with `{"window": false}` for a headless boot from a server that was started without `--headless`.

**Choose a phone:** `--vm` accepts a library name, bundle path, or managed run directory. If omitted, Warwin uses `WARWIN_VM` or, on Windows, the only running phone. The server can start before the phone. Once resolved, it keeps the run cached; after a transport failure it resolves again on the next call without replaying the failed operation. `--vsock` and `--cid` are also available for explicit vphoned endpoints.

## Register a client

The installer writes a user-level server named `warwin`. By default clients launch stdio with the current Python executable and the resolved script path:

```powershell
& $py -B $mcp install claude codex omp opencode --vm final-1 --headless
# Or register all supported clients and point them at the already-running HTTP server:
& $py -B $mcp install all --http http://127.0.0.1:8765/mcp
```

Use `--dry-run` to preview changes without writing files. With `--http URL`, process settings like `--vm` and `--headless` belong on the running server, not in client config. Repeat `install` to change settings or refresh the paths if you move Warwin. Reload or restart the client after registering. To remove the entries:

```powershell
& $py -B $mcp uninstall claude codex omp opencode
```

Clients not found are skipped. On the first edit to an existing config, the original is saved once alongside it as `<file>.warwin-bak`. The installer changes only the Warwin entry and supports JSONC comments/trailing commas in OpenCode config.

| Client | Default user config | Inspect registration |
| --- | --- | --- |
| Claude Code | `~/.claude.json` → `mcpServers.warwin` | `claude mcp list` |
| Codex | `~/.codex/config.toml` → `[mcp_servers.warwin]` | `codex mcp list` |
| omp | `~/.omp/agent/mcp.json` → `mcpServers.warwin` (or the active named profile) | `/mcp reload`, then `/mcp list` |
| OpenCode | `~/.config/opencode/opencode.json` (or existing `.jsonc`) → `mcp.warwin` on V1, `mcp.servers.warwin` on V2 | `opencode mcp list` |

## Use the tools

Start with `status`, `screenshot`, or `describe_ui`. Coordinates are in **screen points**, not screenshot pixels. Prefer `tap` by accessibility identifier or text when an element is visible. Expensive guest operations can take seconds or minutes under CPU emulation; use a client tool timeout suitable for a boot or app install. For Claude Code, for example, set `$env:MCP_TOOL_TIMEOUT = '600000'` before starting the client.

| Tool | Use |
| --- | --- |
| `status` | Inspect the run, guest OS, lock state, screen and foreground app. |
| `screenshot` | JPEG image and geometry; adjust `max_dimension` (default 1000 px) and `quality`. |
| `describe_ui` | Visible accessibility elements, tap points, and frames; supports `format: "json"`. |
| `tap`, `swipe`, `type_text`, `press_key`, `press_button` | Drive touch and hardware controls. Use `press_button` with `button: "home"` for Home. |
| `wait_for_element`, `unlock` | Wait for accessibility matches or wake and unlock the guest. |
| `list_apps`, `install_app`, `launch_app`, `terminate_app`, `uninstall_app`, `open_url` | App lifecycle and URL opening. Install signs the IPA inside the guest. |
| `logs`, `crash_reports` | Capture new guest log lines, manage a background collector for the session, or inspect crash reports. |
| `files` | List/read paths, push/pull files, remove a path, or find an app container. With `bundle_id`, paths are relative to the app’s data container. |
| `liquid_glass` | Inspect or change Reduce Transparency. A change restarts SpringBoard. |
| `boot`, `shutdown` | Start or stop the managed Warwin phone. |

Tool failures contain `isError: true` and an explanation. Tools with machine-readable results expose `structuredContent`; the screenshot still arrives as an image block. HTTP sessions negotiate through `initialize`; send the returned `Mcp-Session-Id` header on later requests. POST requests return JSON and notifications return HTTP 202. An optional `GET /mcp` event stream (with `Accept: text/event-stream`) carries progress notifications for `boot` and `install_app` when a caller supplies `_meta.progressToken`. Stdio clients receive those notifications on stdout. `DELETE /mcp` closes the session.

## Optional host App Store downloads

The host-only [ipatool](https://github.com/majd/ipatool/releases) integration is **not an MCP
tool** and does not sign in to the App Store inside iOS.

Click **Install App** on the phone's right rail (or press **`i`** in Rio), then choose **Open the
App Store in Warwin**. First-time setup can install the verified upstream tool and walk you
through Apple Account sign-in in the same terminal. It reuses an existing ipatool session.
Downloads go to `downloads\apps`. Choose **Install on this phone** to queue the file, or
press Enter to keep the IPA only. The live panel tracks installation and iOS registration
separately. If iOS has accepted the install but hasn't listed the app yet, give it a moment
and check App Library. Warwin does not auto-open FairPlay-protected apps installed this way:
the IPA and the download license do not provide the guest's native App Store authorization.
If the phone has stopped, the downloaded file is still there.
If Apple says **license required** for a free app, Warwin can ask Apple to add the free license
to the signed-in account before downloading. It asks first, and never buys paid apps.
If the request fails, Warwin prints a `STORE-…` diagnosis without showing Apple account data
or cookies. For `STORE-REVIEW`, try [Apple's web account setup](https://support.apple.com/en-us/102251)
on this PC: sign in to `music.apple.com` or `tv.apple.com` and complete any prompts Apple shows.
For `STORE-REGION`, ipatool's [upstream storefront fix](https://github.com/majd/ipatool/issues/666)
can repair the client-side region without changing the account's country. Neither step can
guarantee that Apple will grant the license. You can download an IPA without installing it.

The Windows terms preview handles the specific App Store dialog that older ipatool builds
cannot open. If Apple requires updated terms during a free download, Warwin shows the account's
store country and links to Apple's published terms. Only typing `ACCEPT` submits acceptance
to Apple. Press Enter to leave the terms and license unchanged. This is separate from approving
the download or installing it on the phone.

To include the preview in a Windows package, run `python tools/build-ipatool-terms.py` before
`tools/package-app.py`. The build pins the upstream source and Go toolchain; the Store verifies
the resulting binary against its SHA-256 pin before using it. Without the preview, Warwin
uses the official ipatool release.

For existing sessions or scripting, the CLI is also available:

```powershell
& .\tools\ipatool\ipatool.exe auth login
.\Warwin.exe --ipatool search 'Example App'
.\Warwin.exe --ipatool download com.example.app --output 'C:\Downloads\Example.ipa'
```

Save a CLI download to a new file in an existing directory. Search returns app names and bundle IDs
as JSON. Downloads use your existing upstream session and do not acquire a license or change the
downloaded bytes. To install an authorized, compatible IPA, explicitly confirm in the window
workflow or select the saved file. Apps that require Apple's App Store installer still need it.

The **local keyring passphrase** is separate from the Apple Account password. Warwin can
remember the passphrase in Windows Credential Manager for your Windows user, only if you
choose to save it. You can forget it in the Store. The upstream ipatool app manages its own
encrypted sign-in data, which can include the Apple Account password for session renewal.
Warwin does not separately store the Apple Account password or a verification code and
does not pass credentials in command-line arguments.

The integrated Store uses only hash-verified builds. The direct CLI checks for
`ipatool.exe` beside `runtime\warwin\tools\warwin-ipatool.py`, then in
`tools\ipatool` under the Warwin installation, then in absolute directories on `PATH`. To override
lookup, use `.\Warwin.exe --ipatool --ipatool 'C:\Tools\ipatool.exe' search 'Example App'`;
the first flag selects the helper and the second selects the executable. Use the same upstream
executable for login. From a checkout, replace `.\Warwin.exe --ipatool` with
`python -B tools/warwin-ipatool.py`; the checkout checks beside the helper and on `PATH`,
unless overridden.

## Host-only verification

From a checkout, run `python -B tools/test-warwin-mcp.py` for tests or add `--benchmark` for a short loopback benchmark. Neither needs a real VM, and registration tests use isolated temporary configs.

Run `python -B tools/test-warwin-ipatool.py` for the Store workflow tests. On Windows,
`test-ipatool-terminal.py` exercises the private terminal with synthetic prompts and
`test-ipatool-credentials.py` uses disposable Windows Credential Manager entries.
None needs an Apple account or a phone.
