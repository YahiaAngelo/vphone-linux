# Research on the running phone

Save the phone and go back to it, debug apps and the kernel, use Frida, SSH and tracing. Nothing here
needs root on this PC or a network connection into the phone, and only `ssh --setup` installs
something in it.

| I want to | Section |
|---|---|
| try something without risk | [Work on a copy](#work-on-a-copy), [Save a running phone](#save-a-running-phone-and-go-back-to-it) |
| stop in an app or a daemon | [Debug an app or a daemon](#debug-an-app-or-a-daemon) |
| stop in the kernel | [Debug the kernel](#debug-the-kernel) |
| hook functions | [Frida](#frida) |
| get a shell and Unix tools | [SSH, bash and apt](#ssh-bash-and-apt) |
| see what the hardware does | [Trace the hardware](#trace-the-hardware) |
| run scripts, copy files, capture packets | [Scripts, files and network](#scripts-files-and-network) |

[COMMANDS.md](COMMANDS.md) lists every command. To build and run your own app, see
[APP-DEVELOPMENT.md](APP-DEVELOPMENT.md); to let a coding agent do it, [MCP.md](MCP.md).

## Work on a copy

```sh
vphone clone my-vm lab        # instant on btrfs and XFS; the VM must be stopped
vphone start lab
vphone reset lab              # back to my-vm's state
vphone delete lab
```

`reset` and `delete` only accept copies made by `clone`.

## Save a running phone and go back to it

```sh
vphone save before-test             # the whole phone: memory, open apps, disks (add --stop to end it)
vphone resume my-vm before-test --now   # back to that moment in seconds, whatever happened since
vphone saves my-vm                  # list them; --delete NAME removes one
```

The phone pauses for some seconds while it is saved, then runs on while the 2 to 3 GB go to the disk.
Without `--now`, `resume` only takes a VM that is not running. Going back replaces the VM's disks with the saved ones, so
whatever happened after the save is gone. The state holds the phone's memory in the clear: treat it
like the phone. It works on x86 PCs, needs the same QEMU build and the same options (`MEM`, `SMP`, ...),
and takes instant disk copies (btrfs, XFS; `--full` elsewhere). Connections from the PC (`shell`, `ssh`,
`forward`) end at a resume; open them again.

## Debug an app or a daemon

```sh
vphone debug com.apple.Preferences      # a bundle id (launched if needed), a process name or a pid
```

This runs Apple's `debugserver` in the phone, tunnels its port and starts lldb on the process's own
binary. Your symbols, breakpoints and expressions work as usual. Three more lldb commands know the
system's libraries, which this PC has no files for:

| Command | Shows |
|---|---|
| `vbt [all]` | the backtrace, with library + offset where there is no symbol |
| `vimages [TEXT]` | the loaded libraries and their addresses |
| `vwhere ADDRESS` | the library and offset of an address |

`--symbols FILE` loads a Mach-O with symbols, `-c COMMAND --batch` runs commands and leaves, and
`--server` only opens the port for a debugger of your own. Set `VPHONE_LLDB` if lldb is not in `PATH`.

## Debug the kernel

```sh
vphone debug kernel
```

It opens QEMU's gdb stub on the phone that is already running and attaches lldb. Every CPU stands
still until you `continue` or leave; then the phone goes on. To stop at the very first instruction
instead, boot with `GDB=PORT` (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md)).

## Frida

```sh
vphone frida --setup                    # once, if this PC has no Frida tools
vphone frida frida-ps -a
vphone frida -n SpringBoard -l hook.js
```

The server of the same version as your Frida tools is downloaded from Frida's release, checked
against its SHA-256 and copied to the phone. It ends with the command. Without arguments the command
only keeps the server up and prints the address for `-H`.

## SSH, bash and apt

```sh
vphone ssh --setup                      # once per phone: installs the server, bash, apt and more
vphone ssh                              # a root shell
vphone ssh uname -a                     # one command; --user mobile for the other account
vphone ssh --config >> ~/.ssh/config    # then: scp file vphone:, sftp, editors
```

A new phone has no shell at all. `--setup` installs vphone-cli's RootHide package environment
(the Irisin package manager) and in it OwnGoal's `owngoal-bootstrap-vphone`. The phone needs internet
access and it takes several minutes; to keep a phone without it, do this in a `vphone clone`. The connection goes through vphoned, so
nothing listens on this PC. The key is `vphone`'s own, in `~/.local/share/vphone/ssh`.

## Trace the hardware

```sh
vphone trace --list 'virtio*'
vphone trace 'apple_*' --seconds 3 -o trace.log
vphone trace --log int,unimp --seconds 1        # QEMU's -d items: exceptions, unimplemented accesses
```

## Scripts, files and network

```sh
vphone shell                            # a terminal: the bootstrap's shell, or vphoned's JavaScript console
vphone js "fs.ls('/var/mobile')"        # ObjC, api, fs and proc are available
vphone exec /bin/ps aux
vphone pull /var/mobile/Library/Preferences/com.apple.springboard.plist .
vphone push payload.bin /var/root/
vphone forward 8080:80                  # a TCP port of the phone on this PC
vphone capture --seconds 10
vphone crash                            # crash reports and panics; name one to read it
```

`shell`, `js`, `exec` and `ssh` need a vphoned with `script.eval`. A phone set up with an older vphone-cli
says so: replace its vphoned with `tools/vphoned-update.sh BINARY` (a current build, signed), or set up a new VM.

## From a coding agent

`vphone mcp` gives a coding agent the same operations. [MCP.md](MCP.md) has the setup, the tools and what to
keep behind an approval.
