<div align="center">

# Warwin

**The iOS 26 Emulator for Windows.** Real iOS, in a window on your PC. No Mac, no WSL, no admin rights.

</div>

<p align="center">
  <img src="docs/screenshots/windows-home.png" width="220" alt="iOS Home Screen running in Warwin on Windows">
  <img src="docs/screenshots/windows-long-press.jpg" width="220" alt="Right-click opens the long-press menu">
  <img src="docs/screenshots/windows-swiftui.jpg" width="220" alt="A SwiftUI app built on Windows">
</p>
<p align="center"><i>iOS 26.6.2 (iPhone 16) running in Warwin on a Windows 11 PC. Right: a SwiftUI app built on the same PC.</i></p>

## What is Warwin?

Warwin is an iPhone emulator: it runs the real iPhone operating system, the same iOS Apple ships
to phones, inside a virtual iPhone on your Windows PC. You use it with your mouse and keyboard
like any other app.

- **Use iOS in a window:** click to tap, scroll with the mouse wheel, right-click for long-press
  menus, Ctrl+C / Ctrl+V to copy and paste, shortcuts for Home, the app switcher, lock and
  screenshots.
- **Build iPhone apps on Windows**, including SwiftUI apps, and run them on the emulator with one
  command.
- **Let AI coding assistants drive it** (Claude Code, Codex and others): screenshots, reading the
  screen, tapping, typing, installing apps and reading logs, like Xcode's Simulator.
- **Install apps you own or build yourself** (`.ipa` files).

It is built on [vphone-linux](https://github.com/YahiaAngelo/vphone-linux) (the same idea on
Linux) and [vphone-cli](https://github.com/Lakr233/vphone-cli) (on a Mac), ported to run natively
on Windows.

### How is it different from Xcode's Simulator?

Xcode's Simulator runs a Mac version of iOS. Warwin runs the real iPhone version, so apps behave
more like they do on a phone. The cost is speed: your PC translates every iPhone instruction for
its own processor, so it is slower than a real iPhone. On a recent PC it is smooth enough to use
and test apps (about 57 frames per second scrolling Settings; a real iPhone shows 60).

## What you need

- Windows 11, 64-bit (x64)
- A fast processor: 8 cores or more recommended (tested on an AMD Ryzen 7 5800X)
- 16 GB of RAM or more (the emulated iPhone uses 8 GB)
- A graphics card with Vulkan support and up-to-date drivers (tested on an NVIDIA RTX 3060)
- About 60 GB of free disk space (iOS downloads plus the virtual iPhone's disk)
- An internet connection for the first start (iOS is downloaded from Apple)

## Getting started

1. Download **`Warwin-windows-x64.zip`** from this repository's
   [Releases](../../releases/latest) page and unzip it where you want it (for example `D:\Warwin`).
2. Double-click **`Warwin.exe`**.

The first time, Warwin sets everything up for you and shows each step as it goes:

- **Rio.** Warwin runs in the [Rio](https://rioterm.com) terminal. If you don't have it, Warwin
  downloads Rio's official portable build (checked against a pinned SHA-256) into `runtime\rio\`,
  just for your user, no admin rights, and reopens itself there. If that fails, it carries on in
  the normal Windows terminal.
- **Checks.** A graphics card with a Vulkan driver (it stops with a plain explanation if there is
  none), about 60 GB of free disk space, and whether Apple's and GitHub's servers answer.
- **Your first iPhone.** With no phone yet, it asks **which iOS** to set up and takes the default,
  iOS 26.6.2 on an iPhone 16, by itself after 15 seconds. It downloads the chosen iOS and its
  cloudOS pairing from Apple into `downloads\` (12–14 GB, resumable, checked by size and, for
  pinned images, SHA-256), reads Apple's graphics driver out of the cloudOS image, prepares and
  patches the firmware, installs iOS, adds Warwin's helpers and boots it.
  That takes 2–3 hours, mostly installing iOS inside the emulated iPhone (measured on a Ryzen 7
  5800X: installing iOS 31 min, adding Warwin's helpers 75 min). Press `q` or close the window at any time: the next start continues
  from the last finished step.

Tip: if you already have Apple's two `.ipsw` files, copy them into `downloads\` first to skip the
download (they are still checked).

### iOS versions

| iOS | Device | On Windows |
|---|---|---|
| **26.6.2** (default) | iPhone 16 (iPhone17,3) | tested |
| 26.6, 26.6.1 | iPhone 16 (iPhone17,3) | experimental on Windows |
| 26.0, 26.0.1, 26.1, 26.2, 26.2.1, 26.3, 26.3.1, 26.4, 26.4.1, 26.4.2, 26.5, 26.5.2 | iPhone 16 (iPhone17,3) | experimental on Windows |
| 26.5.1 | iPhone 17 Pro (iPhone18,1) | experimental on Windows |
| 18.6, 18.6.1, 18.6.2 | iPhone 16 (iPhone17,3) | experimental on Windows; uses a cloudOS 26.1 kernel |
| 27.0.1 | iPhone 16 (iPhone17,3) | tested on Linux |
| 27.0 | iPhone 16 (iPhone17,3) | tested on macOS |
| 27.0.1, 26.6.2 | iPhone 17 Pro (iPhone18,1), iPad mini A17 Pro (iPad16,1) | tested on macOS |
| 27.0.1 | iPhone 17 Pro Max (iPhone18,2), iPhone 18 Pro (iPhone19,2) | tested on macOS |
| 27.1 | iPhone Duo (iPhone19,4) | tested on Linux; 3x display only |

iOS 27 runs at 2x or 3x (it does not go below 2x). The full list, with builds, is
`python setup\create-phone.py --list`. To add another phone later, pick **New phone…** at the
end of the Display menu; each phone keeps its own iOS, shown in the phone list.
Other iOS 18 builds and iOS 17 are not offered; see [earlier iOS versions](docs/CREATE-ON-WINDOWS.md#earlier-ios-versions).

After that, `Warwin.exe` starts your iPhone in about two minutes and leaves it unlocked on the
Home Screen. The terminal keeps a compact numeric status panel and clears boot details when iOS is ready.
The startup Waves animation plays in the same Rio terminal, then clears itself. Set `WARWIN_SPLASH=0`
to skip it. Waves is adapted from [ascii-splash](https://github.com/reowens/ascii-splash).

| Key | Does |
|---|---|
| `s` | save a screenshot (into `screenshots\`) |
| `i` | open Install App: choose local `.ipa` files or open the App Store in Warwin |
| `h` | restart without the phone window, or restart with it again |
| `m` | turn the local MCP HTTP server on or off; the terminal shows its URL |
| `c` | register Warwin with installed MCP clients (Claude Code, Codex, omp, and OpenCode) |
| `r` | restart the iPhone |
| `d` | close this window and leave the iPhone running (open `Warwin.exe` again to come back) |
| `q` | shut the iPhone down |

Your iPhones live in the `phones\` folder next to `Warwin.exe`. Minimizing the iPhone's window
pauses it, so it uses almost no CPU until you bring it back.
Use `Warwin.exe --headless` to start a stopped phone without its window. The GPU stays attached,
so MCP and screenshots still work. The [ipatool workflow](docs/MCP.md#optional-host-app-store-downloads)
handles host setup, sign-in and downloads in the Warwin terminal. Installing a downloaded IPA is optional.

## Controls

The right edge of the iPhone window has Home, App Switcher, Lock, and Screenshot. Install App,
Restart, and Quit use the Warwin terminal session, so keep it open to use those buttons.
With the iPhone's window selected, the keyboard and mouse shortcuts also work:

| Do this | To get |
|---|---|
| Click | Tap |
| Click and drag | Swipe |
| Mouse wheel | Scroll (one notch moves about one line) |
| Touchpad two-finger scroll | Scroll, with iOS's own momentum |
| Shift + wheel, or a sideways wheel | Scroll sideways |
| Right-click | Long press (context menus) |
| Ctrl + wheel | Pinch to zoom |
| Middle-click or **Ctrl+Shift+H** | Home (also unlocks the phone) |
| **Ctrl+Shift+A** | App switcher |
| **Ctrl+L** | Lock the screen |
| **Ctrl+S** | Save a screenshot |
| **Ctrl+C / V / X / Z / A** | Copy, paste, cut, undo, select all (Ctrl works as the iPhone keyboard's Command key) |
| Type on your keyboard | Type into the phone |

More controls and their measured behaviour are in
[docs/APP-DEVELOPMENT-WINDOWS.md](docs/APP-DEVELOPMENT-WINDOWS.md#window-controls).

## Sharp or smooth

The emulated iPhone can draw at three sizes. Smaller is smoother; it still fills a phone-sized
window. Measured on a Ryzen 7 5800X with an RTX 3060, in frames per second:

| Setting | Scrolling Settings | Swiping Home Screen pages |
|---|---|---|
| 1x, smoothest (the default) | **57** | **40** |
| 2x, sharper text | 47 | 45 |
| 3x, like a real iPhone's screen | 40 | 27 |
| The first working Windows version (3x) | 9 | 6 |

To change it, from the developer checkout: `python setup/warwin.py myphone --scale 2` (or
`--scale 1 --align32`, or `--scale 3`). The full measurements are in
[docs/PERFORMANCE.md](docs/PERFORMANCE.md#windows-host-2026-11-27).

## For developers

Everything is in this one repository: the launcher (`app/`), the setup and simulator tools, the
emulator (`qemu/`) and the graphics translator (`reims-vgpu/`, `metal2vulkan/`). The toolchains a
Windows build needs (MSYS2 CLANG64, Rust nightly, Python, Swift for the firmware tools) are listed in
[docs/TOOLS.md](docs/TOOLS.md#windows-host-bring-up). With them, in PowerShell from the checkout:

```powershell
python tools/build-windows.py all            # build the graphics library and the emulator
python tools/package-app.py --app D:\Warwin  # make the Warwin folder (Warwin.exe + runtime)
python setup/create-phone.py --name myphone  # create a virtual iPhone from the command line
python setup/warwin.py myphone               # start it (--stop, --list, --scale 1|2|3)
```

Step-by-step details: [docs/CREATE-ON-WINDOWS.md](docs/CREATE-ON-WINDOWS.md). The release zip is
exactly what `tools/package-app.py` produces.

Testing a GPU or platform the maintainers don’t have? Follow the
[hardware validation and implementation guide](docs/IMPLEMENTATION-INSTRUCTIONS.md) and open a PR
with your results, including what you could not test.

### Building apps

- **SwiftUI apps:** `tools/swift-ios-build.py` builds a Swift package into an app, installs it on
  the emulator, opens it and shows its logs. A sample app is in `examples/windows-swiftui-app/`.
  It needs the iPhone SDK, which `tools/ios-sdk-from-xip.py` takes from your own Xcode download.
- **Objective-C apps without an Apple account:** see `examples/windows-objc-app/`.
- **Simulator-style commands:** `tools/warwin-sim.py` installs and opens apps, takes screenshots,
  taps, types, reads the screen's buttons and labels, and shows logs, similar to Xcode's `simctl`.
- **Debugging:** attach a debugger to your app with `tools/warwin-debug.py`.

The full guide is [docs/APP-DEVELOPMENT-WINDOWS.md](docs/APP-DEVELOPMENT-WINDOWS.md).

### Using it with AI coding assistants

`tools/warwin-mcp.py` lets AI assistants such as Claude Code or Codex drive the emulator: see the
screen, tap, type, install and open apps, and read logs. Setup takes one command; see
[docs/MCP.md](docs/MCP.md).

## What doesn't work (yet)

- **Native Apple services:** signing in and downloading apps inside the emulated iPhone are not
  supported. Warwin's host ipatool integration is separate.
  See [App Store diagnostics](docs/APP-DEVELOPMENT-WINDOWS.md#diagnose-app-store-connectivity).
- **Sound:** the emulated iPhone has no speaker yet, so the volume buttons do nothing.
- **Battery:** there is no virtual battery, so the status bar shows an empty one.
- **Speed:** heavy apps and games are slow, and apps that need special processor features (like
  some emulators) may not open.
- **Pinch, two-finger pan and Shift+wheel** in the window are built but not fully tested.

## How it works (for technical users)

The whole process, start to finish, is in **[docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md)**: what
`Warwin.exe` does on a brand-new PC, how the virtual iPhone is created from Apple's firmware, how
QEMU, the graphics translator and the helper inside the phone fit together, what had to change for
Windows, and how it was made smooth.

## Credits

Warwin stands on a lot of other people's work. Their code is included in this repository under
their own licenses, or downloaded or used as listed:

| Project | What Warwin uses it for |
|---|---|
| [vphone-linux](https://github.com/YahiaAngelo/vphone-linux) by Yahia | The Linux version Warwin is ported from (its README: [README.vphone-linux.md](README.vphone-linux.md)) |
| [vphone-cli](https://github.com/Lakr233/vphone-cli) by Lakr233 | Virtual iPhone tooling: firmware patching, restore, CFW, vphoned, OpenAVB/OpenSEP boot ROMs |
| [QEMUAppleSilicon](https://github.com/ChefKissInc/QEMUAppleSilicon) by ChefKiss, via [qemu-vphone](https://github.com/YahiaAngelo/qemu-vphone) | The iPhone hardware emulation (`qemu/`) |
| [Inferno](https://github.com/MakrSas/Inferno-iOS) | Native A64 FP/NEON in QEMU, and the usbmuxd stand-in (`inferno-muxd`) |
| [QEMU](https://www.qemu.org/) | The emulator underneath it all |
| [reims-vgpu](https://github.com/steelbrain/reims-vgpu) and [metal2vulkan](https://github.com/steelbrain/metal2vulkan) by steelbrain, via [YahiaAngelo's forks](https://github.com/YahiaAngelo/reims-vgpu) | Turning the iPhone's Metal drawing into Vulkan for your graphics card (`reims-vgpu/`, `metal2vulkan/`) |
| [libimobiledevice](https://github.com/libimobiledevice/libimobiledevice), [idevicerestore](https://github.com/libimobiledevice/idevicerestore), [libtatsu](https://github.com/libimobiledevice/libtatsu), [usbmuxd](https://github.com/libimobiledevice/usbmuxd) | Installing iOS onto the virtual iPhone |
| [winapfs](https://github.com/christofilojohn/winapfs) | Reading and editing the iPhone's APFS disk on Windows |
| [MachOKit](https://github.com/p-x9/MachOKit), [lzfse](https://github.com/lzfse/lzfse) | Firmware parsing and decompression |
| [apple-platform-rs (rcodesign)](https://github.com/indygreg/apple-platform-rs) | Code signing on Windows |
| [7-Zip](https://www.7-zip.org/) | Reading Apple's disk images |
| [SDL](https://github.com/libsdl-org/SDL) | The iPhone window and its input |
| [Rio](https://github.com/raphamorim/rio) | The terminal Warwin runs in |
| [MSYS2](https://www.msys2.org/) / [LLVM](https://llvm.org/), [Rust](https://www.rust-lang.org/), [Swift](https://www.swift.org/), [Python](https://www.python.org/) | Building and running it all on Windows |
| [resvg](https://github.com/linebender/resvg) | Rendering Warwin's icon |

## License and legal

The parts of this project have different licenses (MIT for the scripts and tools, GPL for the
emulator and graphics parts). See [docs/LICENSING.md](docs/LICENSING.md) and each folder's license
files.

This project contains no Apple software. iOS is downloaded from Apple's own servers when you create
a virtual iPhone, and the iPhone SDK comes from your own copy of Xcode. It does not bypass Apple
account checks or pretend to be a real device. Use it for development, testing and research, and
follow Apple's terms for the software you download.
