# The `vphone` commands

`vphone` starts and stops VMs and works on the running phone. Nothing needs root on this PC, and the
commands reach the phone over vsock, so it needs no network for them.

```sh
./vphone install        # puts `vphone` on your PATH (a link in ~/.local/bin)
vphone start            # boots the VM, unlocks it, opens the window
vphone COMMAND --help   # every option of a command
```

- To build and run an app: [APP-DEVELOPMENT.md](APP-DEVELOPMENT.md)
- Debugging, Frida, tracing, SSH, saved states: [RESEARCH.md](RESEARCH.md)
- To let a coding agent use the phone: [MCP.md](MCP.md)

## Apps

| Command | What it does |
|---|---|
| `run APP.ipa` | installs, opens and follows the app's log until Ctrl-C; prints the crash if it crashes. `--no-logs` returns at once, `--seconds N` stops after N seconds |
| `install-app APP.ipa` | installs only; unsigned `.ipa` files are fine |
| `apps [TEXT]` | the installed apps, or those containing TEXT |
| `launch BUNDLE`, `kill BUNDLE`, `uninstall BUNDLE` | open, end or remove an app |
| `applog PROCESS` | follows a process's log; `--subsystem NAME` keeps only your own `os.Logger` lines |
| `crash [PROCESS]` | lists crash reports, or reads the newest one of a process; `--raw`, `--save FILE` |

## Screen and input

| Command | What it does |
|---|---|
| `shot [FILE]` | saves a screenshot (JPEG, in pixels) |
| `ui` | the elements on the screen with their role, frame (in points) and text; `--ocr` reads the picture instead |
| `tap TEXT` or `tap X Y` | taps the element with this text, or a point |
| `wait TEXT` | waits for an element with this text; `--gone` waits until it is gone, `--timeout N` |
| `type TEXT` | types into the focused field |
| `button NAME` | `home`, `lock`, `volume-up` or `volume-down` |

**Points and pixels.** `tap`, `ui` and `rpc input.*` use points; screenshots are in pixels. Divide a
position in a screenshot by the phone's scale: 3 on a phone at its native resolution, 2 or 1 if you
created it with `--scale 2` or `--scale 1`.

**Alerts of the system**, such as "Allow … to use your location?", belong to iOS and not to the app: `ui`,
`tap TEXT` and `wait` do not see them. Take a `shot` and tap the button by its position.

## Inside the phone

| Command | What it does |
|---|---|
| `shell` | a terminal in the phone; a JavaScript console while the phone has no `sh` |
| `ssh [COMMAND]` | SSH; `ssh --setup` once installs the server, bash and apt ([details](RESEARCH.md#ssh-bash-and-apt)) |
| `exec PROGRAM [ARG…]` | runs one program as root, by its full path; its exit status is the command's |
| `js SOURCE` | runs JavaScript with Objective-C access: text, a file, or `-` for stdin |
| `procs [TEXT]` | the processes |
| `push FILE PATH`, `pull PATH [FILE]` | copy one file in or out |
| `forward [HOST:]GUEST…` | a TCP port of the phone on this PC, e.g. `forward 8080:80` |
| `capture` | captures network packets; `--seconds N`, `--filter 'tcp port 443'` |
| `rpc METHOD [JSON]` | any method of vphoned, for what has no command of its own |

A new phone has almost no programs: `/bin/ps` is there, but `ls`, `cat` or `sh` are not. Use
`js "fs.ls('/var/mobile')"` and `pull`, or install them with `ssh --setup`.

## Debugging

| Command | What it does |
|---|---|
| `debug APP` | lldb on an app or a daemon (bundle id, process name or pid) |
| `debug kernel` | lldb on the running kernel |
| `frida ARGS…` | runs a Frida tool against the phone; `frida --setup` installs the tools |
| `trace EVENTS…` | logs QEMU's trace events for a while; `--list`, `--log int,unimp` |

## Copies and saved states

| Command | What it does |
|---|---|
| `clone VM NEW` | an instant copy of a stopped VM (btrfs, XFS; `--full` elsewhere) |
| `reset NAME`, `delete NAME` | puts a copy back to its source's state, or deletes it; they refuse anything that is not a copy |
| `save NAME` | saves the whole running phone; x86 PCs only |
| `resume VM NAME` | goes back to a saved state in seconds; `--now` ends the running phone for it |
| `saves VM` | lists saved states; `--delete NAME` removes one |

## In scripts

- `--json` prints the result as one JSON value. An error is then `{"error": "…"}`.
- The exit status is 0 on success and 1 on an error or a timeout, so `&&` and `set -e` work. `run` ends with
  1 if the app crashed.
- With several VMs running, pass `--vm NAME` (a name from `vphone list`, or a path), or set `VPHONE_VM`.

A small UI test, from start to finish:

```sh
#!/bin/sh
set -e
vphone launch com.apple.Preferences
vphone wait General --timeout 20
vphone tap General
vphone wait About --timeout 20
vphone shot settings.jpg
vphone kill com.apple.Preferences
echo passed
```

And one value out of the JSON, here Settings' process ID:

```sh
vphone procs Preferences --json | python3 -c 'import json, sys; print(json.load(sys.stdin)[0]["pid"])'
```

## When something does not work

| Message | What to do |
|---|---|
| `no VM is running` | `vphone start` |
| `several VMs are running (…)` | pass `--vm NAME` |
| `this phone's vphoned does not know …` | the phone has an older vphoned: update it with `tools/vphoned-update.sh BINARY`, or create a new VM. `shell`, `js`, `exec` and `ssh` need this |
| `element not found` | look at `vphone ui`, and at `vphone shot` for a system alert in front of the app |
| `could not run …: No such file or directory` | the phone has no such program; see [Inside the phone](#inside-the-phone) |
