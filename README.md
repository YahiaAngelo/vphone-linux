<div align="center">

# vphone-linux

**Run a virtual iPhone on Linux — no Mac required.**

[![CI validation](https://github.com/YahiaAngelo/vphone-linux/actions/workflows/validate.yml/badge.svg?branch=main)](https://github.com/YahiaAngelo/vphone-linux/actions/workflows/validate.yml)
[![Follow @YahiaDev on X](https://img.shields.io/badge/Follow-%40YahiaDev-000000?logo=x&logoColor=white)](https://x.com/YahiaDev)
[![GitHub stars](https://img.shields.io/github/stars/YahiaAngelo/vphone-linux?style=flat&logo=github)](https://github.com/YahiaAngelo/vphone-linux/stargazers)

[Quick start](#quick-start) · [Documentation](#documentation) · [What works](#status) · [Known limits](#known-limits)

</div>

Run [vphone-cli](https://github.com/Lakr233/vphone-cli)'s virtual iPhone on a **Linux x86_64 host**, on an **Apple Silicon Mac running Linux** with KVM ([docs/KVM.md](docs/KVM.md)), or on Windows 11 under WSL2 ([docs/WSL.md](docs/WSL.md)).

<p align="center">
  <img src="docs/screenshots/duo-lock.jpg" width="200" alt="Lock screen">
  <img src="docs/screenshots/duo-home.jpg" width="200" alt="Home screen with widgets">
  <img src="docs/screenshots/duo-safari.jpg" width="200" alt="Safari">
  <img src="docs/screenshots/duo-weather.jpg" width="200" alt="Weather">
</p>
<p align="center"><i>iOS 27.1 (iPhone Duo) running on a Linux PC (NVIDIA GPU) in vphone-linux, created with <code>setup/create-vm.sh</code>.</i></p>

vphone-cli runs iOS on an Apple Silicon Mac with Apple's Virtualization.framework, on the
`vresearch101` virtual platform that Apple's Private Cloud Compute (PCC) research VMs use. vphone-linux
boots the **same VM bundle** on Linux, with no Apple code at run time, and can also **create it on
Linux with no Mac at all** (see [docs/CREATE-ON-LINUX.md](docs/CREATE-ON-LINUX.md)):

- **QEMU** (a fork of [ChefKissInc/QEMUAppleSilicon](https://github.com/ChefKissInc/QEMUAppleSilicon)) gains a
  `-M vresearch101` machine and an `apple-gxf` CPU (GXF/SPRR for SPTM and TXM). It runs the guest
  under TCG with 8 vCPUs (or natively under KVM on Apple Silicon) and models the SEP coprocessor, the GIC wiring, a USB touchscreen, vsock and
  the paravirtual GPU's MMIO device.
- **[reims-vgpu](https://github.com/steelbrain/reims-vgpu)** implements Apple's ParavirtualizedGraphics
  protocol on the host. It is statically linked into QEMU.
- **[metal2vulkan](https://github.com/steelbrain/metal2vulkan)** translates the guest's Metal work to
  Vulkan.

This repository is the glue: the launcher (`run-vphone.sh`), the test and profiling tools (`tools/`),
the Linux build of vphone-cli's firmware tooling (`linux-create/`) and the documentation. The three forks are git submodules (see [Repository layout](#repository-layout)).

## Status

So far tested on one PC: Fedora 44, Intel i7-14700K, 62 GB RAM, NVIDIA RTX 4080 SUPER (driver
615.71.09).

**Apple Silicon (KVM):** tested on one M1 Pro MacBook Pro (16 GB RAM) running Omarchy-M, with a
patched kernel (`linux-aurora-kvm`). The VM boots to the home screen in about a minute, and apps,
Safari and its JIT run. It was tested with a VM created on a Mac
([docs/CREATE-ON-MAC.md](docs/CREATE-ON-MAC.md)); creating one on an Apple Silicon Linux host is
untested. Setup and known issues: [docs/KVM.md](docs/KVM.md).

Linux distributions `setup/setup.sh` supports, and how far each was tested:

| Distribution | Tested |
|---|---|
| Fedora 43/44 | end to end (the home screen) on the PC above; setup + vphone-cli build in a clean Fedora 44 container |
| Arch Linux, Omarchy | setup, the whole build, and a VM created through the CFW install (Omarchy 4.0.4 in a VM); `tools/omarchy-window.sh` floats the iPhone window under Hyprland |
| Debian 13, Ubuntu 25.04+ | setup + vphone-cli build in clean Debian 13 and Ubuntu 26.04 containers |
| Windows 11 (WSL2, Ubuntu) | the iPhone boots, rendered on lavapipe ([docs/WSL.md](docs/WSL.md)) |

Every list of packages is checked against Fedora 43/44, Debian 13, Ubuntu 25.10/26.04 and Arch by
CI. Ubuntu 24.04 is too old (no libimobiledevice-glue or libtatsu).

Tested guest pairings on Linux:

| Device | iOS | cloudOS | State |
|---|---|---|---|
| iPhone17,3 (iPhone 16 Pro) | 26.6.2 (23G90) | 26.4 (23E5207q) | end-to-end: the home screen, created with no Mac |
| iPhone17,3 (iPhone 16 Pro) | 27.0.1 (24A446) | 26.4 (23E5207q) | end-to-end with `setup/create-vm.sh`: the home screen at 2x, Auto-Lock Never |
| iPhone19,4 (iPhone Duo) | 27.1 (24A94425) | 26.4 (23E5207q) | the home screen: display, wallpaper, touch (keep it at 3x); needs this repo's QEMU (native X1 and CSSC) |

**Works**

- A full boot: AVPBooter, iBoot, SPTM/TXM, XNU, sepOS on the emulated SEP, the encrypted Data volume,
  the user's lock screen. In test boots, vphoned answered 1-2 minutes after start and the device
  unlocked after 3-5 minutes.
- Home screen, wallpaper, widgets, Control Center and built-in apps (Settings, Calendar, Maps, Photos,
  Weather and others), drawn by the guest's Metal through reims-vgpu and metal2vulkan on the host GPU.
- Touch: QEMU's `usb-touchscreen`, which iOS accepts as the built-in main-screen digitizer. Taps,
  scrolling and drags work from the window (`WINDOW=1`) and over QMP (`tools/qmp.py`).
- Home: a swipe up from the bottom edge, or a middle click. QEMU turns these into Cmd+H, iOS's Home
  shortcut (the guest does not start its own home gesture from this touchscreen).
- The window's button bar: Home, Lock, Volume up/down, Screenshot (saved to `~/Pictures/vphone/`),
  and Fold on an iPhone Duo. `run-vphone.sh` starts it with the window; `TOOLBAR=0` turns it off
  ([docs/TOOLS.md](docs/TOOLS.md#the-vm-window)).
- iPhone Duo (iPhone19,4, iOS 27.1): its cover and its unfolded inner display, through vphone-cli
  2.14's fold patches. The Fold button opens and closes it, and the window turns landscape while it
  is open.

<p align="center">
  <img src="docs/screenshots/duo-maps.jpg" height="300" alt="Maps on the iPhone Duo's cover display">
  <img src="docs/screenshots/duo-open-maps.jpg" height="300" alt="Maps on the unfolded inner display">
</p>
- vphoned, vphone-cli's guest daemon, over vsock (port 1339): health, `screen.unlock`, `apps.launch`,
  services, file upload, self-update (`tools/vphoned.sh`, `tools/vphoned-update.sh`).
- One command for the running phone, `vphone`: run an app with its log, read crashes, a shell or SSH,
  lldb on apps and the kernel, Frida, tracing, copies of a VM, and an [MCP server for coding agents](docs/MCP.md)
  ([all commands](docs/COMMANDS.md)). On x86, `vphone save` keeps the whole running phone and
  `vphone resume` goes back to it in under 10 seconds.
- Your own apps: an iOS app built on Linux with [xtool](https://github.com/xtool-org/xtool) installs
  and runs with `vphone run APP.ipa`, no Apple ID or signing needed
  ([docs/APP-DEVELOPMENT.md](docs/APP-DEVELOPMENT.md): build, run, logs, the edit–build–run loop).

**Creating the VM on Linux, with no Mac**

- Done end to end on the test PC (2026-10-24), from an empty bundle: vphone-cli 2.12.1's
  `fw prepare` and `fw patch` built for Linux, a full restore through OpenAVB's DFU mode over USB/IP,
  vphone-cli's custom firmware installed through an SSH ramdisk, then a boot to the home screen
  (vphoned answered after 49 s, unlocked after 89 s; the first boot's data migration took about 20
  minutes more).
- The boot ROMs are **OpenAVB** and **OpenSEP**, the open-source ROMs vphone-cli ships, in place of
  Apple's `AVPBooter`/`AVPSEPBooter`. Everything else comes from Apple's published IPSWs and
  vphone-cli's release zip.

### Known limits

- **Speed.** On x86 the guest's arm64e code runs under TCG (there is no hardware virtualization of
  arm64 on x86); on Apple Silicon it runs natively under KVM ([docs/KVM.md](docs/KVM.md)). A cold app launch took about 19-20 s and a warm one 4-8 s in an earlier measurement
  (2026-10-19); later TCG work made indirect-branch lookups and TLB refills much cheaper.
  Scrolling Settings now runs at about 60-68 frames/s on average, with occasional 50-110 ms stalls
  (guest CPU work at emulated speed).
- Creating the VM needs root for several steps, about 60 GB free disk, and about an hour plus the
  downloads ([docs/CREATE-ON-LINUX.md](docs/CREATE-ON-LINUX.md)).
- Only the NVIDIA host GPU has been tested. reims-vgpu documents what AMD GPUs need (`/dev/udmabuf`).
- reims-vgpu runs in **census mode** by default: a Metal feature it cannot model costs an inexact frame
  instead of killing the VM (see [docs/PERFORMANCE.md](docs/PERFORMANCE.md)).
- Untested: networking, audio, multiple VMs at once.
- Never boot two VMs on one `Disk.img`: the drives are opened with `file.locking=off`, and a second
  VM corrupts the APFS image.

## Quick start

You need a Linux x86_64 PC with a Vulkan GPU (NVIDIA is the only vendor tested so far), at least
16 GB RAM, about 100 GB of free disk space, and `sudo` access. No Mac is required. See
[What you need](docs/SETUP.md#1-what-you-need) for supported distributions and more detail.
On an Apple Silicon Mac running Linux, install the patched kernel and host settings from
[docs/KVM.md](docs/KVM.md) first, and run the VM with `ACCEL=kvm`.

Run these commands from a terminal:

```sh
git clone https://github.com/YahiaAngelo/vphone-linux.git && cd vphone-linux
./setup/setup.sh       # Install dependencies and build the tools (safe to re-run)
./setup/create-vm.sh   # Choose a device and iOS version, then create and start the VM
```

The setup scripts guide you through the process. `create-vm.sh` leaves the new VM running and
unlocked. To start it again later, use the `./vphone` launcher:

```sh
./vphone                     # Start the VM (or set VPHONE_VM=NAME), wait until unlocked
./vphone start --fast        # Return as soon as QEMU is up, without the unlock wait
./vphone stop                # Shut down iOS
./vphone list                # List your VMs and their running state
./vphone logs                # Follow the VM's serial log
```

To run it as `vphone` from any directory, install the symlink once:

```sh
./vphone install             # links into ~/.local/bin (override with VPHONE_BIN_DIR)
vphone list
```

The launcher resolves symlinks, so the link picks up this checkout's `setup/start-vm.sh`. If
`~/.local/bin` is not on your `PATH`, `install` warns you instead of failing.

`./vphone` is a thin wrapper around `setup/start-vm.sh`: it discovers completed VMs, forwards its
environment and start options (`--no-window`, `--cid N`, `--trim`, `--untrim`), and keeps the same
window and unlock behaviour. Run `./vphone help` for all commands. Auto-selection sees a VM once
`create-vm.sh` has written its final `booted` step; a half-created VM can still be started by name.
With several VMs, `./vphone start` leaves the choice to `start-vm.sh`'s menu (needs a terminal),
while the other commands need a name or `VPHONE_VM`:

```sh
./vphone --trim              # Reduce background services and resource use
./vphone --cid 4 my-vm       # Override the recorded vsock CID
```

`--trim` (also available on `create-vm.sh`) applies vphoned's `trimmed` service profile: Siri and
intelligence, Find My, Wallet, Watch, Home, health coaching, telemetry, ads, the App Store and
sign-in follow-ups stay off, so the guest runs about a third fewer processes and uses less memory
and disk. It does not make the guest itself faster, but it keeps it steadier. The first boot after
trimming is busy for about ten minutes while widgets settle. The Weather widget then reads "Weather
Unavailable"; `tools/service-profile.py CID trimmed --allow com.apple.weatherd` keeps it.

`create-vm.sh` menus down to a tested device/iOS pairing, runs the whole create flow
(`fw prepare` + `fw patch`, the DFU restore, the SSH-ramdisk CFW install, the snapshot flip),
keeps one state file per VM so a re-run resumes after a failed step, and starts QEMU exactly once
at the end (never killed by the scripts). Non-interactive:

```sh
./setup/create-vm.sh --device "iPhone17,3" --ios 26.6.2 --scale 1
./setup/create-vm.sh --list         # every device and its tested pairings
```

The pairings tested here: iPhone17,3 + iOS 26.6.2 and + iOS 27.0.1 (end to end with these scripts:
the home screen), and iPhone19,4 (the iPhone Duo) + iOS 27.1 (the home screen; keep it at 3x). Other
pairings are macOS-tested and offered as "under test" with a confirmation. Already have a VM made
with vphone-cli on a Mac? [docs/CREATE-ON-MAC.md](docs/CREATE-ON-MAC.md) shows how to bring it over
instead. The step-by-step manual path, with the packages and every command, is
[docs/SETUP.md](docs/SETUP.md).

## Documentation

| Document | Contents |
|---|---|
| [setup/](setup/README.md) | The two-step setup in this repo: build everything, then pick a device and an iOS version and create the VM |
| [docs/SETUP.md](docs/SETUP.md) | The manual step-by-step: what you need, dependencies, building, creating the VM, first boot, your own apps |
| [docs/CREATE-ON-LINUX.md](docs/CREATE-ON-LINUX.md) | The create flow in detail: firmware, restore over USB/IP, custom firmware, first boot |
| [docs/APP-DEVELOPMENT.md](docs/APP-DEVELOPMENT.md) | Developing iOS apps on Linux with xtool: build, run in the VM, read the log, iterate |
| [docs/COMMANDS.md](docs/COMMANDS.md) | Every `vphone` command, with its use in scripts |
| [docs/MCP.md](docs/MCP.md) | Letting a coding agent use the phone: setup, tools, safety |
| [docs/RESEARCH.md](docs/RESEARCH.md) | Research on the running phone: save and resume, SSH, debug apps and the kernel, Frida, tracing, copies of a VM |
| [docs/CREATE-ON-MAC.md](docs/CREATE-ON-MAC.md) | Optional: creating the VM with vphone-cli on a Mac and copying it over |
| [docs/KVM.md](docs/KVM.md) | Running on an Apple Silicon Mac under Linux with KVM: the patched kernel, host settings, known issues |
| [docs/WSL.md](docs/WSL.md) | Running on Windows 11 under WSL2: what differs (lavapipe, the kernel tree for APFS) and the one-time setup |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Known problems and fixes |
| [docs/ADVANCED.md](docs/ADVANCED.md) | Building by hand, display scale, services, GPU clocks |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How the machine model, SEP, GIC, USB touch, vsock and the GPU path fit together |
| [docs/PERFORMANCE.md](docs/PERFORMANCE.md) | The TCG performance work, every tuning switch, and how to profile |
| [docs/TOOLS.md](docs/TOOLS.md) | Each script in `tools/` |
| [docs/LICENSING.md](docs/LICENSING.md) | Licenses of the parts |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to contribute |

## Repository layout

```text
vphone-linux/
├── build.sh               builds the submodules and QEMU
├── run-vphone.sh          the launcher: a vphone-cli VM bundle -> QEMU command line
├── tools/                 test, input, vphoned and profiling scripts (docs/TOOLS.md)
├── linux-create/          vphone-cli's firmware tooling built for Linux (fw, restore, cfw)
├── patches/               small patches for vphone-cli (Mac side)
├── kvm/                   Apple Silicon hosts: the linux-aurora-kvm package and KVM test tools
├── examples/              sample iOS apps (PerfTest: a benchmark of the VM)
├── docs/
├── qemu/                  submodule: qemu-vphone, branch vphone-kvm
├── reims-vgpu/            submodule: reims-vgpu fork, branch vphone-kvm-up
├── metal2vulkan/          submodule: metal2vulkan fork, branch vphone-kvm-up3
├── vms/                   your VM bundles (ignored by git)
└── runs/                  test-run output (ignored by git)
```

The submodules are [qemu-vphone](https://github.com/YahiaAngelo/qemu-vphone),
[reims-vgpu](https://github.com/YahiaAngelo/reims-vgpu) and
[metal2vulkan](https://github.com/YahiaAngelo/metal2vulkan), on the branches above (`.gitmodules`).
reims-vgpu's `Cargo.toml` takes metal2vulkan from `../metal2vulkan`, so the submodules must stay side by
side as above. vphone-cli is not a submodule: on a Mac it
runs from its own releases, and `linux-create/sync-sources.sh` builds its firmware tooling from a
vphone-cli 3.1.1 checkout without changing its files.

## Credits

- [QEMU](https://www.qemu.org/) and [ChefKissInc/QEMUAppleSilicon](https://github.com/ChefKissInc/QEMUAppleSilicon)
  (Apple Silicon machines, GXF/SPRR, the A13-era CPU work this builds on).
- [reims-vgpu](https://github.com/steelbrain/reims-vgpu), [metal2vulkan](https://github.com/steelbrain/metal2vulkan)
  and [qemu-reims-vgpu](https://github.com/steelbrain/qemu-reims-vgpu) (the C `apple-gfx` device ported here)
  by steelbrain (Anees Iqbal).
- [vphone-cli](https://github.com/Lakr233/vphone-cli) by Lakr233 and contributors (VM creation, firmware
  patches, the CFW and vphoned), and the [super-tart-vphone-writeup](https://github.com/wh1te4ever/super-tart-vphone-writeup)
  it acknowledges.
- The Asahi Linux project's documentation of Apple's GXF.

## Legal

This project contains **no Apple software**. It does not ship firmware, IPSWs, ROMs,
kernelcaches or VM images, and the emulator uses no code from Virtualization.framework. You create
your own VM from firmware Apple publishes, on Linux or with vphone-cli on your own Mac. On Linux,
vphone-cli's tooling downloads the IPSWs you name from Apple's servers, and the VM boots on the
open-source OpenAVB/OpenSEP ROMs from vphone-cli's release.

Apple's software licenses restrict where and how its operating systems may run. Running an iOS or
PCC guest outside Virtualization.framework on a Mac may not be permitted by those terms. vphone-cli
describes its purpose as security research, reverse engineering and debugging; this project has the
same purpose. You are responsible for complying with the licenses of the software you run.

"Apple", "iPhone", "iOS" and "Metal" are trademarks of Apple Inc. This project is not affiliated with or
endorsed by Apple, ChefKiss, or the authors of the upstream projects.

The glue in this repository is MIT-licensed ([LICENSE](LICENSE)). The submodules have their own
licenses: see [docs/LICENSING.md](docs/LICENSING.md).
