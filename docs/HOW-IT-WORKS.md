# How Warwin works

For technical users: the whole process, from double-clicking `Warwin.exe` on a new PC to a running
iPhone, what each piece does, and what had to change to make an iPhone emulator run natively on
Windows. You don't need any of it to use Warwin. For the low-level machine model (boot chain, SEP,
devices), see [ARCHITECTURE.md](ARCHITECTURE.md).

## From double-click to a running iPhone

`Warwin.exe` (the Rust program in `app/`) is all a new user starts. On the first start it:

1. **Opens in Rio.** If the [Rio](https://rioterm.com) terminal isn't found (Program Files,
   `%LOCALAPPDATA%\Programs`, `PATH` or `runtime\rio\`), it downloads Rio's official portable build
   (pinned v0.5.32, checked against a pinned SHA-256) into `runtime\rio\` (nothing is installed
   system-wide) and reopens itself there. If that fails it stays in the normal Windows terminal;
   `WARWIN_RIO=none` always does.
2. **Checks the PC:** a graphics card with a Vulkan driver (stops with an explanation if there is
   none), enough free disk space, and whether Apple's and GitHub's servers answer (a warning only:
   the downloads may already be there).
3. **Creates your first iPhone** if `phones\` is empty (offered, and started by itself after 15
   seconds), running the steps in [Making a virtual iPhone](#making-a-virtual-iphone) with the
   tools packaged in `runtime\`, each one a `[*]` line with progress. Apple's firmware is
   downloaded into `downloads\`, resumably, and checked against a pinned size and SHA-256 (Apple
   publishes no SHA-256 for iPhone firmware; the pins are of verified downloads). Quitting with
   `q` or closing the window is safe: the next start continues from the last finished step.
4. **Starts the iPhone:** QEMU and the iPhone's window, waits for iOS and its helper (vphoned) to
   come up, unlocks the screen, then shows live stats (frames per second, CPU, memory) and the
   keys: `s` screenshot, `i` install an `.ipa`, `g` Liquid Glass off/on, `r` restart, `d` detach,
   `q` quit.

Everything Warwin keeps lives next to `Warwin.exe`: `runtime\` (QEMU, Python and the scripts),
`phones\`, `downloads\` (Apple's firmware), `cache\` (the graphics cache and phone-creation work
files), `screenshots\` and `logs\`.

## The main pieces

```mermaid
flowchart LR
    subgraph PC["Your Windows PC"]
        Q["QEMU<br/>pretends to be iPhone hardware"]
        G["Graphics translator<br/>(reims-vgpu + metal2vulkan)"]
        GPU["Your graphics card"]
        T["Tools and scripts<br/>(setup, warwin-sim, MCP)"]
    end
    subgraph Phone["Virtual iPhone"]
        iOS["iOS 26"]
        V["vphoned<br/>helper inside the phone"]
    end
    iOS -- "runs on" --> Q
    iOS -- "drawing commands" --> G
    G -- "Vulkan" --> GPU
    T -- "commands" --> V
    V --> iOS
```

- **QEMU** is an emulator: a program that pretends to be a computer. Here it pretends to be the
  same virtual iPhone hardware Apple uses for its own security research. Your PC's processor
  (x86) can't run iPhone code (ARM) directly, so QEMU translates it on the fly.
- **The graphics translator** takes the drawing commands iOS sends to its graphics chip (Apple's
  "Metal") and turns them into commands your graphics card understands ("Vulkan"). This is what
  lets iOS's animations and apps draw on an NVIDIA card.
- **vphoned** is a small helper program that runs inside the virtual iPhone. The tools on Windows
  talk to it to install apps, tap the screen, take screenshots, read logs and so on.
- **The setup tools** download iOS, prepare it to run in a virtual machine, install it onto a
  virtual disk and boot it for the first time.

## Making a virtual iPhone

`setup/create-phone.py` goes through these steps, and can pick up where it left off if it
is interrupted:

1. **Check the PC** for the tools, disk space and the small startup programs (boot ROMs) the
   virtual iPhone needs.
2. **Create an empty virtual iPhone:** a 64 GB virtual disk (which only uses space as it fills
   up), settings storage, and a unique device ID.
3. **Download iOS** and Apple's cloudOS (the system Apple runs on its own servers) from Apple.
4. **Get the graphics driver.** iOS for phones doesn't include a driver for a virtual graphics
   chip, but cloudOS does. The first time, the tool installs cloudOS into a throwaway virtual
   machine, copies the driver out, and deletes the rest.
5. **Prepare and patch the firmware** with vphone-cli's tools, so iOS starts up inside a virtual
   machine instead of refusing to run.
6. **Install iOS onto the virtual disk** ("restore"), the same way iTunes or Finder restores a
   real iPhone. That normally needs a USB cable; here the cable is simulated inside the PC.
7. **Add the extras:** boot a small maintenance system, copy vphoned and the graphics driver onto
   the iPhone's disk, and switch the phone to the modified system.
8. **First boot:** wait for iOS to set itself up, skip the welcome screens, unlock the phone and
   turn off auto-lock.

## What had to change for Windows

The Linux and Mac versions rely on features of those systems. Each one needed a Windows
replacement, built so that no administrator rights, drivers or WSL are needed:

| The job | On Linux | On Windows (this port) |
|---|---|---|
| Building the emulator | Linux compilers | QEMU built with Clang from MSYS2, as a normal Windows program |
| Running the firmware tools | Swift on Linux or a Mac | vphone-cli's tools built with Swift for Windows, plus Windows versions of the parts that assumed a Unix system (files, processes, permissions) |
| The USB cable for installing iOS | Linux's built-in USB-over-network support | A simulated USB connection over the PC's own network loopback, and a stand-in for Apple's device-connection service (usbmuxd) |
| Reading and writing the iPhone's disk (Apple's APFS format) | Mounting the disk | A program that edits APFS disk images directly, and a file server that reads them, without ever mounting a drive |
| Talking to vphoned inside the phone | A Linux kernel feature (vsock) | QEMU's own version of that connection, exposed as a Windows socket file |
| Internet in the phone | Linux networking | A new virtual network card in QEMU, connected through QEMU's built-in network sharing |
| Sharing the phone's memory with the graphics card | Linux shared memory | Windows shared memory sections |
| The phone's window | Linux windowing | An SDL window drawn with Vulkan |

Along the way, a few Windows-only bugs turned up and were fixed:

- A QEMU thread kept re-reading an empty input forever and wasted most of a CPU core.
- QEMU's main thread could be delayed by 10 ms or more on a busy PC; it now runs at a higher
  priority and is excluded from Windows' power throttling.
- iOS tells its storage to erase a crash report once it has saved it, and Windows ignored that
  request, so one old crash report reappeared on every start. QEMU now carries the request out.
- The graphics translator always made extra copies of the phone's images on Windows, because one
  of its checks had only been written for Linux.

## Making it smooth

The first working version scrolled at about 9 frames per second (measured with background
services already turned off, item 2 below). What changed:

1. **Turning on the speed settings the Linux version already used.** They had never reached QEMU
   on Windows. This alone took scrolling from 9 to about 30 frames per second.
2. **Turning off background services** the virtual iPhone doesn't need (Siri, Find My, analytics
   and about 130 others), so the emulated processor isn't busy with them. This one wasn't measured
   on its own here; on Linux it cut idle CPU use by about two-thirds.
3. **Fixing the Windows bugs above.** The CPU work got about 26% faster, and an idle phone went
   from using about 3 CPU cores to about 0.3.
4. **Keeping the graphics card awake.** NVIDIA cards drop to low speed between the phone's
   frames. The graphics translator now asks the driver to keep its speed up while the window is
   drawing.
5. **Finding the real limit by recording a detailed timeline of the graphics work.** At iPhone
   resolution, every frame moves about 29 MB of image data between the PC's memory and the
   graphics card, and that was the bottleneck. Lowering the phone's internal resolution (it looks
   about the same in a phone-sized window) took scrolling to about 51 frames per second.
6. **Keeping the phone's images on the graphics card** at the sharper settings. QEMU now tells the
   graphics translator exactly which memory pages iOS wrote, so only those are copied again,
   instead of the whole screen every frame. 3x scrolling went from 24 to 40 frames per second, 2x
   from 41 to 47. (At 1x it didn't pay off, so it stays off there.)
7. **Smoother input.** A mouse event reaches iOS in under a third of a millisecond; the remaining
   delay is iOS drawing its next frame. One wheel notch now scrolls one line, fast typing no longer
   drops keys, and Ctrl works as the iPhone keyboard's Command key.

Things that were measured and didn't help, such as compiler settings tuned for the processor and a
profile-guided build (faster CPU work but no smoother scrolling), are documented too, in
[PERFORMANCE.md](PERFORMANCE.md#windows-host-2026-11-27).

## Making it work like a simulator

- **`tools/warwin-sim.py`** gives Xcode-Simulator-style commands: install, open and close apps,
  screenshots, taps, swipes, typing, reading the on-screen buttons and labels, logs, crash
  reports and file transfer.
- **`tools/warwin-mcp.py`** offers the same abilities to AI coding assistants through the Model
  Context Protocol (MCP), the standard way those assistants connect to tools.
- **`tools/swift-ios-build.py`** builds a SwiftUI app with Apple's iPhone SDK (taken from your
  Xcode download), packages and signs it, installs it and opens it.
- **Window controls** turn mouse and keyboard input into touches and button presses: the mouse
  wheel becomes a smooth finger swipe, right-click a long press, and shortcuts press the phone's
  Home and lock buttons.

## Where things live

| Folder | What's there |
|---|---|
| `app/` | `Warwin.exe`: the launcher you double-click (first-time setup, loading steps, live stats) |
| `setup/` | Create a phone with `create-phone.py`; start or stop it with `warwin.py` |
| `tools/` | The launcher, simulator commands, MCP server, app building, benchmarks and helpers |
| `docs/` | Detailed guides; start with `CREATE-ON-WINDOWS.md` and `APP-DEVELOPMENT-WINDOWS.md` |
| `examples/` | Sample apps (SwiftUI and Objective-C) |
| `linux-create/` | The Windows and Linux builds of vphone-cli's firmware tools |
| `qemu/`, `reims-vgpu/`, `metal2vulkan/` | The emulator and the graphics translator (folders from the forks credited in the README) |

