# A coding agent on the phone (MCP)

`vphone mcp` is an [MCP](https://modelcontextprotocol.io) server. With it, a coding agent such as Claude
Code can install your app, look at the screen, tap through it, read its log and crashes, and save the
phone before it tries something risky.

It runs on this PC, talks to the agent over stdin and stdout, and opens no network port. It works on
the VM that is running, and needs only Python.

## Set it up

1. Put `vphone` on your `PATH` and start a VM:

   ```sh
   ./vphone install
   vphone start
   ```

2. Add the server to your agent:

   ```sh
   claude mcp add vphone -- vphone mcp                  # Claude Code, this project only
   claude mcp add --scope user vphone -- vphone mcp     # Claude Code, all your projects
   codex mcp add vphone -- vphone mcp                   # Codex
   ```

   Other clients take the same command in their MCP settings, usually in this form (the name of the
   file and of the outer key are the client's):

   ```json
   { "mcpServers": { "vphone": { "command": "/home/you/.local/bin/vphone", "args": ["mcp"] } } }
   ```

   Apps started from the desktop often have no `~/.local/bin` in their `PATH`, so give the full path
   there.

3. Ask the agent something simple, such as "take a screenshot of the phone".

With several VMs running, name one: `vphone mcp --vm my-vm`. You can start the VM after the agent; every
call looks for the running VM again.

## Tools

| Tool | Arguments | What it does |
|---|---|---|
| `status` | | the running VMs, and whether iOS answers |
| **Screen** | | |
| `screenshot` | | a picture of the screen, in pixels |
| `ui` | `clickable_only` | the elements with their role, text and frame, in points |
| `tap` | `text`, or `x` and `y` | taps an element by its text, or a point |
| `swipe` | `x1`, `y1`, `x2`, `y2` | swipes between two points |
| `type_text` | `text` | types into the focused field |
| `button` | `name` | `home`, `lock`, `volume-up`, `volume-down` |
| `wait_for` | `text`, `gone`, `timeout` | waits until an element appears or is gone |
| **Apps** | | |
| `list_apps` | `filter` | the installed apps |
| `install_app` | `ipa_path`, `launch` | installs an `.ipa` from this PC and opens it |
| `launch_app`, `terminate_app` | `bundle_id` | opens or ends an app |
| `app_logs` | `process`, `seconds`, `subsystem` | collects a process's log for 1 to 60 s, from now on |
| `crashes` | `process` | lists crash reports, or reads the newest one of a process |
| **Inside the phone** | | |
| `exec` | `program`, `args`, `timeout` | runs a program as root |
| `javascript` | `source` | runs JavaScript with Objective-C access |
| `read_file` | `path` | reads a text file, up to 1 MiB |
| **Saved states** (x86 PCs) | | |
| `save_phone` | `name`, `replace` | saves the whole running phone |
| `saved_phones` | | lists the saved states |
| `go_back` | `name` | goes back to one; what the phone did since is lost |

## What to ask for

**Build, run and fix an app.** With an [xtool](APP-DEVELOPMENT.md) project open:

> Build the app with `xtool dev build --ipa`, install it on the phone, tap "Tap me" and check that the
> counter goes up. If it crashes, read the crash report and fix it.

**Try something risky.**

> Save the phone as "before", then change the setting. If the phone stops responding, go back to "before".

**Find out why an app misbehaves.**

> Open Settings, collect its log for 10 seconds while you open General, and tell me what looks wrong.

It helps to put the project's facts, such as the bundle ID, the process name and the build command, in
your agent's instructions file (`CLAUDE.md`, `AGENTS.md`).

## Good to know

- **Text is better than coordinates.** `tap` with `text` and `wait_for` are more reliable than a position read
  off a screenshot. Screenshots are in pixels and taps in points; on a phone at its native resolution,
  divide by 3.
- **System alerts** ("Allow … to use your location?") are not in `ui`. The agent has to look at a
  screenshot and tap the button by its position.
- **`app_logs` starts when it is called.** It does not show earlier lines, so the app has to log while it runs.
- **It can take a while.** On an x86 PC, `ui` can take several seconds, and `save_phone` 1 to 3 minutes. If your
  client has a time limit for tools, raise it for `save_phone`.
- **A new phone has few programs**: `exec` finds `/bin/ps`, but no `ls` or `sh`. `javascript` and `read_file`
  do most of it; `vphone ssh --setup` installs the rest.

## Safety

The agent is root in the phone: it can read and change everything there, so do not use a phone that
holds accounts or data you care about. `vphone clone my-vm agent` makes a copy to work on, and `vphone reset agent`
undoes everything. On this PC, the server only reads the `.ipa` it is given, writes saved states, and replaces the VM's
disks when it goes back to one.
`exec`, `javascript` and `go_back` are the ones to keep behind your client's approval prompt.

## When something does not work

| Problem | What to do |
|---|---|
| The client cannot start the server | use the full path of `vphone`, then test it with the command below |
| `no VM is running` | `vphone start` |
| `several VMs are running` | add `--vm NAME` to the arguments |
| `this phone's vphoned does not know script.eval` | `exec` and `javascript` need a newer vphoned: `tools/vphoned-update.sh BINARY` |
| `save_phone` fails | it needs an x86 PC and a file system with instant copies (btrfs, XFS); see [RESEARCH.md](RESEARCH.md#save-a-running-phone-and-go-back-to-it) |

This asks the server for its tools without any client:

```sh
echo '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | vphone mcp
```
