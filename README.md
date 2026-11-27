<div align="center">

# Warwin

**A virtual iPhone that runs on a Windows PC. No Mac, no WSL, no admin rights.**

</div>

<p align="center">
  <img src="docs/screenshots/windows-home.png" width="220" alt="iOS Home Screen running on Windows">
  <img src="docs/screenshots/windows-long-press.jpg" width="220" alt="Right-click opens the long-press menu">
  <img src="docs/screenshots/windows-swiftui.jpg" width="220" alt="A SwiftUI app built on Windows">
</p>
<p align="center"><i>iOS 26.6.2 (iPhone 16) running on a Windows 11 PC. Right: a SwiftUI app built on the same PC.</i></p>

## What is this?

Warwin runs a real copy of iOS in a window on your Windows PC. It is the actual iPhone
operating system, the same software Apple ships to phones, running inside a virtual machine.

It is built on [vphone-linux](https://github.com/YahiaAngelo/vphone-linux), which does the same on
Linux, and on [vphone-cli](https://github.com/Lakr233/vphone-cli), which does it on a Mac. This
fork makes the whole thing work natively on Windows: creating the virtual iPhone, starting it,
drawing it with your graphics card, and installing apps on it.

You can:

- **Use iOS in a window**: click to tap, scroll with the mouse wheel, right-click for long-press
  menus, and use keyboard shortcuts for Home, the app switcher, lock and screenshots.
- **Build iPhone apps on Windows**, including SwiftUI apps, and run them on the virtual iPhone with
  one command.
- **Let AI coding assistants use it**, like Claude Code or Codex. They can take screenshots, read
  what is on screen, tap buttons, type, install apps and read logs, the way you would use Xcode's
  Simulator.
- **Install apps you own or build yourself** (`.ipa` files).

## How is this different from Xcode's Simulator?

Xcode's Simulator runs a special version of iOS made for the Mac. This project runs the real iPhone
version of iOS, so apps behave more like they do on a phone. The cost is speed: your PC has to
translate every iPhone instruction for its own processor, so it is slower than a real iPhone or the
Simulator. On a recent PC it is smooth enough to use and test apps.

## What you need

- Windows 11, 64-bit (x64)
- A fast processor: 8 cores or more recommended (tested on an AMD Ryzen 7 5800X)
- 16 GB of RAM or more (the virtual iPhone uses 8 GB)
- An NVIDIA graphics card with up-to-date drivers (tested on an RTX 3060)
- About 100 GB of free disk space for the tools, firmware downloads and the virtual iPhone
- For building SwiftUI apps: your own copy of Xcode's `.xip` download from Apple

> **Early project.** Setting up a fresh PC currently means building the tools described in
> [docs/TOOLS.md](docs/TOOLS.md#windows-host-bring-up). A simpler installer is planned.

## Getting started

Warwin is not published yet.

To start a phone, open `D:\warwin\Warwin\Warwin.exe`. It opens in the Rio terminal, shows each
step as it runs, and starts the phone in its own window. Your phones are stored in
`D:\warwin\Warwin\phones`.

For developers, `D:\warwin\dev` holds the tools and builds. Run the commands below in PowerShell
from the source checkout, `D:\warwin\dev\warwin`.

**Create a virtual iPhone** (downloads iOS from Apple, sets everything up, and boots it once):

```powershell
python setup/create-phone.py --name myphone
```

**Start, stop, or list phones from the developer checkout:**

```powershell
python setup/warwin.py myphone
python setup/warwin.py myphone --stop
python setup/warwin.py --list
```

Starting takes about two minutes and leaves the phone unlocked on the Home Screen.

**Choose sharpness vs. smoothness:**

```powershell
python setup/warwin.py myphone --scale 1 --align32   # smoothest (recommended)
python setup/warwin.py myphone --scale 2             # sharper text, a bit slower
python setup/warwin.py myphone --scale 3             # like a real iPhone, slowest
```

Step-by-step details: [docs/CREATE-ON-WINDOWS.md](docs/CREATE-ON-WINDOWS.md).

## Controls

With the phone's window selected:

| Do this | To get |
|---|---|
| Click | Tap |
| Click and drag | Swipe |
| Mouse wheel | Scroll |
| Shift + wheel, or a sideways wheel | Scroll sideways |
| Right-click | Long press (context menus) |
| Middle-click or **Ctrl+Shift+H** | Home (also unlocks the phone) |
| **Ctrl+Shift+A** | App switcher |
| **Ctrl+L** | Lock the screen |
| **Ctrl+S** | Save a screenshot |
| Type on your keyboard | Type into the phone |

More controls and their current limits are in
[docs/APP-DEVELOPMENT-WINDOWS.md](docs/APP-DEVELOPMENT-WINDOWS.md#window-controls).

## Building apps

- **SwiftUI apps:** `tools/swift-ios-build.py` builds a Swift package into an app, installs it on the
  virtual iPhone, opens it and shows its logs. A sample app is in `examples/windows-swiftui-app/`.
  It needs the iPhone SDK, which `tools/ios-sdk-from-xip.py` takes from your own Xcode download.
- **Objective-C apps without an Apple account:** see `examples/windows-objc-app/`.
- **Simulator-style commands:** `tools/warwin-sim.py` installs and opens apps, takes screenshots,
  taps, types, reads the screen's buttons and labels, and shows logs, similar to Xcode's `simctl`.
- **Debugging:** attach a debugger to your app with `tools/warwin-debug.py`.

The full guide is [docs/APP-DEVELOPMENT-WINDOWS.md](docs/APP-DEVELOPMENT-WINDOWS.md).

## Using it with AI coding assistants

`tools/warwin-mcp.py` lets AI assistants such as Claude Code or Codex drive the virtual iPhone:
see the screen, tap, type, install and open apps, and read logs. Setup takes one command; see
[docs/MCP.md](docs/MCP.md).

## How fast is it?

Measured on a Ryzen 7 5800X with an RTX 3060, in frames per second (a real iPhone shows 60):

| | Scrolling Settings | Swiping Home Screen pages |
|---|---|---|
| Before the Windows performance work | 9 | 6 |
| Now, sharpest setting (3x) | 24 | 24 |
| Now, sharper text (2x) | 41 | 28 |
| Now, smoothest setting (1x) | **51** | **32** |

The full measurements and what changed are in
[docs/PERFORMANCE.md](docs/PERFORMANCE.md#windows-host-2026-11-27).

## What doesn't work (yet)

- **Apple accounts:** signing in to the App Store or iCloud doesn't work, so App Store apps can't be
  downloaded. Install apps you build or own as `.ipa` files.
- **Sound:** the virtual iPhone has no speaker yet, so the volume buttons do nothing.
- **Battery:** there is no virtual battery, so the status bar shows an empty one.
- **Speed:** heavy apps and games are slow, and apps that need special processor features (like
  some emulators) may not open.
- **Pinch to zoom** in the window is built but not yet fully tested.

## How the Windows port works

This section explains what happens under the hood and what had to change to make it run on
Windows. You don't need any of it to use the project.

### The main pieces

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

### Making a virtual iPhone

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

### What had to change for Windows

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

### Making it smooth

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

Things that were measured and didn't help, such as compiler settings tuned for the processor, are
documented too, in [docs/PERFORMANCE.md](docs/PERFORMANCE.md#windows-host-2026-11-27).

### Making it work like a simulator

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

### Where things live

| Folder | What's there |
|---|---|
| `setup/` | Create a phone with `create-phone.py`; start or stop it with `warwin.py` |
| `tools/` | The launcher, simulator commands, MCP server, app building, benchmarks and helpers |
| `docs/` | Detailed guides; start with `CREATE-ON-WINDOWS.md` and `APP-DEVELOPMENT-WINDOWS.md` |
| `examples/` | Sample apps (SwiftUI and Objective-C) |
| `linux-create/` | The Windows and Linux builds of vphone-cli's firmware tools |
| `qemu/`, `reims-vgpu/`, `metal2vulkan/` | The emulator and the graphics translator (submodules) |

## Credits

This project stands on a lot of other people's work:

- [vphone-linux](https://github.com/YahiaAngelo/vphone-linux) by Yahia: the Linux version this
  fork is based on. Its original README is kept as [README.vphone-linux.md](README.vphone-linux.md).
- [vphone-cli](https://github.com/Lakr233/vphone-cli) by Lakr233: the virtual iPhone tooling.
- [QEMUAppleSilicon](https://github.com/ChefKissInc/QEMUAppleSilicon) by ChefKiss: the iPhone
  hardware emulation in QEMU.
- [reims-vgpu](https://github.com/steelbrain/reims-vgpu) and
  [metal2vulkan](https://github.com/steelbrain/metal2vulkan) by steelbrain: the graphics, which
  turn the iPhone's drawing commands into ones your graphics card understands.
- [QEMU](https://www.qemu.org/), the emulator underneath it all.

## License and legal

The parts of this project have different licenses (MIT for the scripts and tools, GPL for the
emulator and graphics parts). See [docs/LICENSING.md](docs/LICENSING.md) and each folder's license
files.

This project contains no Apple software. iOS is downloaded from Apple's own servers when you create
a virtual iPhone, and the iPhone SDK comes from your own copy of Xcode. It does not bypass Apple
account checks or pretend to be a real device. Use it for development, testing and research, and
follow Apple's terms for the software you download.
