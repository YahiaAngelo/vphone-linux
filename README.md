<div align="center">

# vphone for Windows

**A virtual iPhone that runs on a Windows PC. No Mac, no WSL, no admin rights.**

</div>

<p align="center">
  <img src="docs/screenshots/windows-home.png" width="220" alt="iOS Home Screen running on Windows">
  <img src="docs/screenshots/windows-long-press.jpg" width="220" alt="Right-click opens the long-press menu">
  <img src="docs/screenshots/windows-swiftui.jpg" width="220" alt="A SwiftUI app built on Windows">
</p>
<p align="center"><i>iOS 26.6.2 (iPhone 16) running on a Windows 11 PC. Right: a SwiftUI app built on the same PC.</i></p>

## What is this?

This project runs a real copy of iOS in a window on your Windows PC. It is the actual iPhone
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

Get the code (the emulator and graphics parts come in as submodules):

```powershell
git clone https://github.com/jprocks101/vphone-windows.git
cd vphone-windows
git submodule update --init
```

All other commands run in PowerShell from this folder.

**Create a virtual iPhone** (downloads iOS from Apple, sets everything up, and boots it once):

```powershell
python setup/create-vm-windows.py --name myphone
```

**Start it, stop it, list your phones:**

```powershell
python setup/start-vm-windows.py myphone
python setup/start-vm-windows.py myphone --stop
python setup/start-vm-windows.py --list
```

Starting takes about two minutes and leaves the phone unlocked on the Home Screen.

**Choose sharpness vs. smoothness:**

```powershell
python setup/start-vm-windows.py myphone --scale 1 --align32   # smoothest (recommended)
python setup/start-vm-windows.py myphone --scale 2             # sharper text, a bit slower
python setup/start-vm-windows.py myphone --scale 3             # like a real iPhone, slowest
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
- **Simulator-style commands:** `tools/vphone-sim.py` installs and opens apps, takes screenshots,
  taps, types, reads the screen's buttons and labels, and shows logs, similar to Xcode's `simctl`.
- **Debugging:** attach a debugger to your app with `tools/vphone-debug.py`.

The full guide is [docs/APP-DEVELOPMENT-WINDOWS.md](docs/APP-DEVELOPMENT-WINDOWS.md).

## Using it with AI coding assistants

`tools/vphone-mcp.py` lets AI assistants such as Claude Code or Codex drive the virtual iPhone:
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
