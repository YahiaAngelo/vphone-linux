# Create a Warwin phone on Windows

`setup/create-phone.py` creates a Warwin phone bundle and takes it through first boot on a native
Windows x64 host. It follows the [Linux flow](CREATE-ON-LINUX.md), but QEMU and the restore client
use loopback USB/IP and usbmuxd emulation. No administrator access, WSL, host USB driver, or
APFS mount is needed. Normal boot uses QEMU's userspace vsock device, not the restore USB stack.

## Before you start

This assumes the native builds described in [Windows host bring-up](TOOLS.md#windows-host-bring-up)
are staged. From the Warwin checkout at `D:\warwin\dev\warwin`, the default paths are:

- QEMU: `../build/qemu-pvg/qemu-system-aarch64.exe`; Swift CLI:
  `../build/swiftpm/out/Products/Debug-windows-x86_64/vphone-cli.exe` through
  `../toolchain/run-swift.py`.
- Native USB/IP exporter: `../build/vusb-usbip/release/vusb-usbip.exe`. Build it with
  `python tools/build-windows.py vusb` (`all` and `tools/package-app.py` also build it).
- `../build/windows-restore/idevicerestore.exe`, the staged CLANG64 and restore DLLs, and
  `../vendor/inferno-muxd` for restore. 7-Zip from CLANG64 is only needed on a GPU cache miss.
- `.build/windows-apfs/apfs-inject.exe` and `apfs-sftp-server.exe`, Windows OpenSSH and rcodesign
  for CFW. Pillow is used by the optional 1x boot-logo helper. Use Python 3.11 or newer.
- `../roms/pinned/OpenAVB.bin` and `OpenSEP.bin`: native CLANG64 builds for `aarch64-none-elf`,
  emitted by LLVM objcopy. The workspace's `logs/build-OpenAVB-aarch64elf.log`,
  `logs/build-OpenSEP-aarch64elf.log` and `logs/pinned-roms-sha256.txt` record their provenance.
  Creation verifies those pinned hashes rather than rebuilding the ROMs. `--rom-dir` can point
  to another copy of the pinned files.

Use an NTFS volume with about 60 GiB free if you need to cache firmware as well as create the VM.
The bundle's 64 GiB `Disk.img` is sparse. Keep at least 25 GiB free on the VM volume for restore.

`tools/package-app.py --trim-create` strips debug sections from the packaged Swift CLI without
touching the developer build. `--compress-create` applies transparent NTFS compression to
`runtime\create` on supported volumes. Both are opt-in and leave normal-boot files and user
data alone; the packaging summary still reports logical file sizes.

## Make, restore, and boot a new VM

In PowerShell, from the checkout:

```powershell
python setup/create-phone.py --name myphone --dry-run
python setup/create-phone.py --name myphone
python setup/create-phone.py --list
python setup/create-phone.py --name ios27 --device iPhone17,3 --ios 27.0.1
python setup/create-phone.py --name ios265 --device iPhone17,3 --ios 26.5
```

This defaults to **iPhone17,3 / iOS 26.6.2 (23G90)** with **cloudOS 26.4 (23E5207q)**, scale 1x,
and vsock CID 3. `--device ID --ios VERSION` picks another pairing from
`setup/data/compatibility.json`; `--list` shows the build, cloudOS and Windows test status.
The offered iPhone and iPad restores use the standard patch preset and a cloudOS that already
ships the virtual iPhone's boot firmware. Pinned restores are checked by SHA-256 and size;
other iOS restores come from `vphone-cli fw catalog` (Apple's CDN) and are checked by size and
BuildManifest. A bundle records its pairing in `.create-pairing`, so a resumed run keeps it
(Warwin.exe resumes without `--ios`). `--iphone PATH|URL` can supply a local or alternate copy.
`--scale` accepts 1, 2 or 3; iOS 27 is
raised to 2x and iPhone19,4 to 3x if less is requested. A restore whose SystemVolume root hash is
sha3_256_4k needs the restore ramdisk seal patch (`restoreramdisk-boot-apfs_sha3_hash`; iPhone17,3
27.0.1 does not: its root hash is SHA-256), which on Windows reads and replaces
`apfs_sealvolume` inside the ramdisk with `apfs-inject --get/--put` (no APFS mount, no admin).
Use `--no-window` to keep graphics attached without a
window, or `--trim` to apply the optional trimmed service profile at first boot.

### Earlier iOS versions

The following are **experimental on Windows** unless `--list` marks the exact pairing as tested.
The iOS version is the guest userland; the kernel, SEP and restore environment come from cloudOS.

| iOS restore | Device | cloudOS and evidence |
|---|---|---|
| 26.0, 26.0.1, 26.1 | iPhone 16 (`iPhone17,3`) | `26.1-23B85` ships `vphone600`. [Upstream historical pairings][upstream-compat]; the standard preset resizes the display swap structure on 26.0/26.0.1. |
| 26.2, 26.2.1 | iPhone 16 | `26.2-23C55` ships `vphone600`. Current upstream catalog; not an upstream end-to-end result. |
| 26.3, 26.3.1 | iPhone 16 | `26.3-23D129` ships `vphone600` and is in the current catalog. Upstream previously reported `23D128`; those boots do not prove `23D129`. |
| 26.4, 26.4.1, 26.4.2; 26.5, 26.5.2; 26.6, 26.6.1 | iPhone 16 | `26.4-23E5207q` uses the same kernel and driver as the 26.6.2 default. This is the beta, not the retail cloudOS 26.4 or 26.5. The catalog lists all of these; upstream reported historical boots of 26.4, 26.5, 26.5.2, 26.6 and 26.6.1. |
| 26.5.1 | iPhone 17 Pro (`iPhone18,1`) | Same cloudOS 26.4 beta. The catalog has an iPhone 17 Pro IPSW for this release, but no iPhone 16 IPSW. |
| 18.6, 18.6.1, 18.6.2 | iPhone 16 | Boots from `26.1-23B85`; uses the Metal driver from `18.6-22G86`. Upstream verified the [standard preset's GPU transport][ios18-gpu] on 18.6.2 (also on the [iPhone SE 3][ios18-se]). The earlier 18.6 builds match the same 18.6/26.1 patch gate and their erase manifests have the same component types; they have not been boot-tested here. |
| Other iOS 18; an iOS 18 kernel | Not offered | Upstream's iPhone XS Max (`iPhone11,6`) recipes use their release's research-board cloudOS kernel, rebuilt with virtual iPhone kexts. The GPU transport patch is specific to iOS 18.6 on cloudOS 26.1; it is not a general iOS 18 compatibility patch. |
| iOS 17.x | Not offered | iPhone 16 shipped with iOS 18 and has no iOS 17 IPSW. The [upstream iPhone 15 17.7 bring-up][ios17] gets to a desktop on cloudOS 26.1 with opt-in SpringBoard workarounds, uncompressed display preferences and networking off. It does not have compatible Metal graphics; that is not a supported Warwin phone. |

The Windows tools read the GPU bundles straight from Apple's cloudOS images. In the images
checked here, the driver versions were 63.2.2 (`23B85`), 63.3.4 (`23C55`), 63.4.3 (`23D129`),
and 40.5.10 (`22G86`). The 26.1 driver cannot load against iOS 18's IOGPU framework. For 18.6
the standard preset adapts the calls from the 18.6 driver to the 26.1 kernel. Each driver is
verified against the exact cloudOS build and cached separately from the 26.4 beta's driver.

**An iOS 18 kernel is a different route.** The PCC 18.6 research kernel already contains
`AppleParavirtGPUIOGPUFamily` and `AppleParavirtIOSurface`; the missing pieces include
touch, audio and FairPlay kexts. In the stock archives checked here, the iPhone 16
18.6.2 kernel has none of the virtual GPU or platform entries and targets a different
chip/board. It cannot replace the PCC kernel as-is.

The research-board patch rebuilds the installed **boot kernel collection**, not an AuxKC.
`fw kernelcache` can extract the base and donor KDK files in-process, but the collection
still has to be linked in Apple's kernel-first layout. Matching [macOS `kmutil`][kmutil]
links the recipe's kexts before `fw patch` can apply the ordinary kernel patches. An
[AuxKC][auxkc] is a separate macOS mechanism; the checked PCC restore manifest has no
such entry. An SSH builder still requires a Mac. There is no native replacement in
vphone-cli or vphone-linux; the standalone [xnulinux linker][kclink] is relevant research,
but it has not linked these cross-release donor binaries into a bootable iOS 18 collection.
Retail cloudOS 26.4–26.6 likewise omit `vphone600` and need their own collection rebuild.

**iOS 17.7 is a software desktop experiment.** The upstream iPhone 15 pairing boots the
cloudOS 26.1 iBoot and prelinked kernel with the standard boot-chain patches, plus
older-userland display and service patches. That is not a native iOS 17 kernel or a
compatible Metal driver. Public PCC
firmware starts in the [iOS 18 era][pcc-launch]; no iOS 17-era driver is known for this
virtual board. A port could first prove serial/vsock operation and then test software
frames and input through the virtual display transport. `--no-window` keeps the graphics
device attached; removing it is not a software-rendering switch.

Apple CDN availability and physical iPhone signing are different. For the earlier builds
above, the CDN can still serve the IPSWs even when [physical-device signing][ipsw] is closed.
No saved physical iPhone SHSH is needed: Warwin's merged restore manifest uses the virtual
`vresearch101ap` identity, and the default Windows erase restore [obtains a new TSS ticket][tss]
for its VM ECID and nonces. That virtual ticket still has to be issued by Apple; downloading
an IPSW does not establish that a restore will succeed.

[upstream-compat]: https://lakr233.github.io/vphone-cli/firmware/compatibility#earlier-reported-combinations
[ios18-gpu]: https://github.com/Lakr233/vphone-cli/blob/2.17.1/Research/Guest/ios18_gpu_transport.md
[ios18-se]: https://github.com/Lakr233/vphone-cli/blob/2.17.1/Research/Guest/iphone_se3_ios18.md
[ios17]: https://github.com/Lakr233/vphone-cli/blob/2.17.1/Research/Guest/ios17_bringup.md
[kmutil]: https://lakr233.github.io/vphone-cli/firmware/firmware-preparation#the-kmutil-that-links-the-mix
[ipsw]: https://ipsw.me/iPhone17,3/
[tss]: https://github.com/Lakr233/vphone-cli/blob/2.17.1/Research/Restore/native_restore_architecture.md
[auxkc]: https://support.apple.com/guide/security/securely-extending-the-kernel-sec8e454101b/web
[kclink]: https://github.com/AFK-surf/xnulinux/blob/main/docs/free-kc.md
[pcc-launch]: https://security.apple.com/blog/pcc-security-research/

### Display and setup steps

Boots with graphics use a 2 GiB QEMU translation cache and the TCG switches of the Linux launcher
(16 KiB target pages, checked cross-page links, return prefetch, barrier TLB flushes), keep the
NVIDIA GPU at working clocks while the window draws (`REIMS_VGPU_LOW_LATENCY_BOOST=1`, about 17 W
more; set it to `0` to save power), and record unsupported Metal corners in `VM/.windows-census`
instead of stopping the VM. Set `$env:TB_SIZE = '0'` before launching to use QEMU's automatic
cache sizing on hosts with less memory; set any switch before launching to override it. The
measured effect of each is in [PERFORMANCE.md](PERFORMANCE.md#windows-host-2026-11-27).

The display scale decides smoothness most: at 3x every frame moves a 28.9 MB surface across PCIe.
`python setup/warwin.py myphone --scale 1 --align32` (448x932, about 51 frames/s scrolling
Settings on a Ryzen 7 5800X with an RTX 3060) or `--scale 2` (860x1864, about 41) changes a running
or stopped VM; it restarts the guest once. `warwin.py` also raises FrontBoard's launch
watchdog to 10x once (cold launches under emulation can pass its 15 s limit), restarting
SpringBoard that one time.

To profile a run, set `$env:REIMS_VGPU_STATS = '1'` before starting it. Its `qemu.log` reports
guest frame rate, window frame rate, maximum frame gaps, and window GPU time separately;
`tools/warwin-bench.py` measures a fixed Settings and Home Screen workload from them.

`--name` selects a bundle in `D:\warwin\Warwin\phones`. Use `--library` or `WARWIN_PHONES` to change
the library, or `--vm-dir` for an exact path. If the app's `phones` folder is missing, the
developer checkout defaults to `D:\warwin\dev\vms`. `--cache` defaults to `D:\warwin\dev\cache`.
Keep paths short: Winsock limits the complete vsock socket path to 107 bytes. If you already have
both IPSWs, give their paths and avoid a second download:

```powershell
python setup/create-phone.py --name myphone --through patch `
  --iphone ../firmware/iPhone17,3_26.6.2_23G90_Restore.ipsw `
  --cloudos ../firmware/cloudOS-26.4-23E5207q.ipsw
```

Both options also accept HTTP(S) URLs. The defaults reuse `../firmware` or download into it from
Apple's CDN: the pinned restores (e.g. [iOS 26.6.2](https://updates.cdn-apple.com/2026SummerFCS/29d685ce-f70d-45a0-9823-b1cd115f3927/iPhone17,3_26.6.2_23G90_Restore.ipsw))
and [cloudOS](https://updates.cdn-apple.com/private-cloud-compute/c0ecdb4b310cf5239ab2b248dd3098eec297dc5aa3bbe6ada27273262b0b8b64),
or the URL `vphone-cli fw catalog` gives for another pairing. Downloads use resumable `.part` files and are checked for size and a
readable `BuildManifest.plist` before being promoted. On a cold release cache the creator
verifies the official [VPhone 2.17.1 release ZIP](https://github.com/Lakr233/vphone-cli/releases/tag/2.17.1)
against its published SHA-256 and extracts the guest resources, patch presets and recipes
under `VPhone.bundle/Contents/Resources`. The Mac executables in the ZIP are not run.
Windows setup passes that directory explicitly to `cfw install --resources`, so the
developer CLI and the bundled CLI both install guest helpers from the same verified release.

`--through STEP` stops after the named step. The creator writes each successful step to
`VM/.create-state`; repeat the original command (without `--through` to finish, and with the
same firmware and display options). An existing bundle's display scale must match `--scale`;
the creator refuses a mismatch. A dry run follows the recorded state and skips completed
steps, so use a new name for the full plan. It does not create the VM or start QEMU.

| Step | What it does |
|---|---|
| `sanity` | Checks staged host tools, pinned ROM hashes, and disk space. |
| `bundle` | Uses `setup/lib/make-bundle.py` to create the sparse disk, blank NVRAM and SEP storage, ROM copies, configuration, and random ECID. |
| `firmware` | Downloads or verifies the selected cloudOS IPSW and, if needed, the separate GPU source for iOS 18. Then it downloads or verifies iOS in the background while it reads the GPU driver and fetches the VPhone release resources. |
| `gpu-driver` | Verifies the exact `AppleParavirtGPUMetalIOGPUFamily.bundle` for the pairing by module SHA-1. `--gpu-driver-bundle` (or `GPU_DRIVER_BUNDLE`) supplies a known copy. Otherwise it reads the System image from the pinned cloudOS IPSW, authenticates and decrypts its AEA with the embedded key, and reads the bundle with 7-Zip on the host. If the image cannot be read directly, it falls back to a disposable stock cloudOS restore with the default Production identity; forcing Research panicked in AppleSEPXART. |
| `prepare` / `patch` | Calls `vphone-cli fw prepare` with both IPSWs, the verified GPU driver, and the release resources; then patches all boot-chain components. An interrupted patch re-prepares its input on resume. |
| `restore` | Starts DFU via `tools/windows_vm.py`, calls `tools/restore-windows.py` to **erase** the VM disk, and requires the guest's `Restore Finished` marker. An interrupted erase retry resets the bundle's sparse storage, NVRAM, and SEP storage; do not use an existing guest as a target. While the VM restores, `vphone-cli fw aea-decrypt` decrypts the iOS SystemOS cryptex (`Cryptex1,SystemOS`, which only `cfw install` reads; key from Apple's key service, as `cfw install` fetches it) beside the restore tree; a finished decryption replaces the encrypted image in place, as `restore --offline` leaves it, so `cfw install` skips its own decryption (about 10 minutes with the Debug vphone-cli). A failed or interrupted decryption is discarded and `cfw install` decrypts as before (`VM/.cryptex-decrypt.log`). |
| `cfw` | Stages and builds stock SSHRD, switches the tree to `ssh`, sets `auto-boot=false` and starts recovery. It boots the ramdisk with `restore-windows.py --boot-ramdisk` and waits for SSH over this VM's mux port. It repairs the gigalocker name if needed, mounts the guest volumes, calls the Windows `cfw install` SFTP backend, syncs and unmounts, and stops that recovery run. Offline, it flips the System snapshot, restores `auto-boot=true`, returns the tree to `full` mode and patches the LLB display scale. The full restore tree is removed by default after this; set `--keep-artifacts` to retain it. |
| `booted` | Starts normal mode with graphics and a per-run vsock socket. After vphoned is healthy and `setup.status` reports `data_migration_done`, it skips Setup Assistant, unlocks the screen and sets Auto-Lock to Never. For lower scales it checks the guest device tree and the running scale; when a restart is required it shuts down and waits for the supervisor to exit before restarting. At 1x it generates the boot logo using the guest's own images. |

Each finished step prints `[setup] STEP took N min` and appends `STEP<TAB>seconds<TAB>finish time` to
`VM/.create-times`, so a creation's step times can be compared across runs.

The following experiments are off by default:

| Environment variable | What changes |
|---|---|
| `WARWIN_SETUP_PROGRESS` | Warwin still shows the numbered steps and boot milestones. The active line puts measured download and file verification percentages and remaining times first, names live restore checkpoints, and shows the native filesystem upload's percentage and estimated time when the restore tool supports plain progress. CFW shows completed copy bytes and average throughput, not an invented percentage for the whole install. Full diagnostic output still goes to the session log. |
| `WARWIN_SETUP_PARALLEL` | Start the iOS IPSW download while cloudOS is still downloading, only when both inputs would fetch over the network and use distinct paths. Caches, hash checks, and resumable `.part` files stay the same. It helps when the connection has spare bandwidth for a second request. |
| `WARWIN_SETUP_APFS_LANES` | Set to `2`–`8` to read a staged cryptex through multiple independent, read-only APFS server processes during CFW copy and dyld mirroring. Unset or `1` uses the usual single host server. This changes neither guest SSH tuning nor what is installed. |
| `WARWIN_SETUP_EARLY_SKIP` | On the first setup boot, try writing Setup Assistant preferences during migration, and poll for migration completion every two seconds. Skip the later SpringBoard restart only when vphoned confirmed the early write took effect without a restart, and Setup Assistant is neither pending nor running at migration completion. Otherwise use the usual post-migration skip. This does not bypass migration and is disabled when `VPHONE_FIRST_BOOT_CHECK` is set. |

DFU, recovery and RestoreOS USB/IP traffic uses the native exporter by default. Normal boots
do not run either restore USB helper. Set `WARWIN_VUSB_USBIP=python` to use `tools/vusb-usbip.py`
instead, or give the absolute path to another exporter build. `VPHONE_USB_TRACE=1` selects the
Python exporter unless `WARWIN_VUSB_USBIP` is set, because only it writes the USB trace.

At first boot the Apple logo can show a progress bar for a long time while iOS migrates data.
`VPHONE_MIGRATION_TIMEOUT` is unlimited by default (`0`); boot and shutdown have separate limits
(`VPHONE_FIRST_BOOT_TIMEOUT`, `VPHONE_SHUTDOWN_TIMEOUT`). A caller may supply an absolute
executable in `VPHONE_FIRST_BOOT_CHECK`, which is called with the VM directory and CID only after
migration, before setup is skipped. It also receives `VSOCK_UDS`; a failure leaves the VM running
for inspection without recording `booted`.

A guest kernel panic (`panic(cpu …)` in `qemu.log`) ends the wait at once: the creator stops
the VM and reports the panic string. On a slow host the first boot can hit iOS's
`userspace panic: datamigrator plugin SpringBoard.migrator hang` watchdog; repeat the command,
and the next boot resumes the migration.

`panic-full-*.ips` timestamps are when DumpPanic saves the report, not necessarily when
the guest panicked. Compare `Boot session UUID` and `Epoch Time: Calendar` in `panicString`
with the serial log before treating a report as a new crash. Older Windows builds ignored
the AUX drive's discard request, so the same saved panic could be reported on every boot.
The updated launcher enables discard for AUX, and QEMU's Windows file backend zeros the
discarded range. The first boot after upgrading can report the old panic once more, then
later boots should stop copying it. Existing reports are preserved.

## Start, stop, and inspect

To start a phone from the app, open `D:\warwin\Warwin\Warwin.exe`. It opens in the Rio terminal
(`C:\Program Files\Rio\rio.exe`, or `$env:WARWIN_RIO`; this console with `--here` or without Rio),
checks the runtime, QEMU and GPU, and asks which phone and display to use (arrow keys or a number;
it takes the current choice after a few seconds). It then starts the phone, showing each step,
and keeps a status line: the guest's frames per second, QEMU's CPU share and memory, and uptime.
Keys: `s` saves a screenshot to `D:\warwin\Warwin\screenshots`, `r` restarts the phone, `d` leaves
it running and closes the window, `q` (or Ctrl+C) shuts it down and closes. Closing the window
also leaves the phone running; open Warwin again to reconnect. Each session's log goes to
`D:\warwin\Warwin\logs`. Rio cannot be made Windows' default terminal: that setting needs a
terminal that registers the console handoff COM server, which Rio does not.

From the developer checkout:

```powershell
python setup/warwin.py --list
python setup/warwin.py myphone
python setup/warwin.py myphone --stop
```

Pass a name or bundle path, or omit it to select a completed VM. `--no-window` runs headless,
`--no-unlock` returns as soon as QEMU starts, and `--trim`/`--untrim` apply the service profile
and restart. `--stop` asks the normal guest to shut down through vphoned; when vphoned does not
answer (its vsock handshake is refused) or iOS does not finish within two minutes,
it powers QEMU off instead and says so (`final-1: stopped (powered off: ...)`); iOS replays its
file system journal on the next start. The native Warwin launcher distinguishes a displayed phone
from the guest tools: if iOS has unlocked its data volume and drawn a frame, it keeps the phone
running even if vphoned never answers. Screenshots, restart and detach remain available; IPA
installation and MCP wait for the helper to connect. CLI setup still treats its 15-minute health
timeout as a failed boot. A run left behind by an unclean stop (its supervisor
ended by Task Manager, a logoff or a crash) is finished on the next start, stop or `--list`: its
QEMU is powered off if it still runs. Each supervisor keeps its QEMU in a kill-on-close job, so
QEMU cannot outlive it. To stop a recovery VM, use `python tools/windows_vm.py stop RUN` with
its exact run directory. These scripts do not stop other VMs or manage VMs launched in external
run directories.

`WARWIN_VPHONED_BOOT_RETRY=1` opts the Windows app and `setup/warwin.py` into one cold
retry for a newly launched phone. It retries no earlier than five minutes, and only
after the serial log records iOS's data-volume unlock and the vsock handshake has
been refused on every probe for at least two minutes. An HTTP error is not a
refusal. The first run is powered off (not a graceful guest shutdown), and its
logs remain in its run directory. The replacement uses the same VM options and
normal 15-minute health timeout. This does not change the daemon, and it does
not retry when reconnecting to an already-running phone.

To boot with another QEMU build, set `$env:WARWIN_QEMU` to the executable's absolute path
before starting the phone.

Look under `VM/.windows-runs/` for each launch's `qemu.log` and `supervisor.log`. A restore has
a `restore-*/restore.log` and a ramdisk run has `boot-ramdisk.log`. Only an active run has
`state.json`; the normal socket path is `RUN/v.sock`:

```powershell
$env:VSOCK_UDS = 'D:/warwin/Warwin/phones/myphone/.windows-runs/normal-1/v.sock'
python tools/vphoned_client.py health
python tools/install-ipa.py app.ipa --vsock $env:VSOCK_UDS
```

For manual DFU, SSH ramdisk, and recovery commands, see [Managed restore and SSH ramdisk](TOOLS.md#managed-restore-and-ssh-ramdisk).

### Guest network

A normal boot gives iOS internet access through QEMU's user-mode NAT (guest address
`10.0.2.15`, router `10.0.2.2`). The NIC is `vresearch-virtio-net-pci`: a standard modern
virtio NIC (`1af4:1041`, MSI-X, no option ROM), the device Virtualization.framework presents
and the guest's `AppleVirtIONetwork` driver binds. The launcher saves a random, locally
administered MAC in `config.plist` (`networkConfig.macAddress`) on first use, as vphone-cli does,
so the guest keeps one interface across launches; `networkConfig.mode = "off"` leaves the NIC
out. DFU, restore and SSH-ramdisk boots have no NIC.

The virtio NIC is marked built-in, and iOS creates network services on its own only for
non-built-in adapters. So after vphoned is up, `create-phone.py` (booted step) and
`warwin.py` check `device.network`; if no `en*` interface has an IPv4 address they run
the guest's `/usr/sbin/addNetworkInterface` once (through vphoned `script.eval`), which saves a
DHCP service, and wait for the address. Later boots find the address and skip this.

## Drive the VM like the Simulator

To build and run a UIKit IPA on Windows without Xcode or an Apple ID, see
[Developing Objective-C iOS apps on Windows](APP-DEVELOPMENT-WINDOWS.md).

`tools/warwin-sim.py` mirrors `xcrun simctl` over vphoned. It finds the only running phone in
`D:\warwin\Warwin\phones` unless `--vm NAME|PATH|RUN` or `$env:WARWIN_VM` selects one. Use
`--vsock` or `$env:VSOCK_UDS` to name a socket directly, and `--json` to print raw results:

```powershell
$sim = 'tools/warwin-sim.py'
python $sim list                                   # VMs, Booted/Shutdown, iOS version and build
python $sim status                                 # vphoned health, capabilities, foreground app
python $sim install app.ipa                        # tools/install-ipa.py: upload, sign in the guest
python $sim launch com.example.app --wait-for-foreground
python $sim terminate com.example.app
python $sim uninstall com.example.app
python $sim listapps --filter user
python $sim io screenshot shot.png --desktop       # guest screen, plus shot-desktop.png of Windows
python $sim openurl https://example.com
python $sim location services on                  # location set refuses while they are off
python $sim location set 47.3769 8.5417            # location get reads it back; clear stops it
python $sim pbcopy "hello"; python $sim pbpaste
python $sim ui tap 200 400                         # screen points
python $sim ui swipe 200 700 200 200 --seconds 0.4
python $sim ui type "hello"                        # into the focused field
python $sim ui button home                         # power, lock, volume-up, volume-down, mute, wake
python $sim logs VPhoneObjC --seconds 20           # --follow keeps capturing; --subsystem, --level
python $sim forward add 8080:80                    # host 127.0.0.1:8080 -> guest port 80
python $sim forward list; python $sim forward remove 8080
```

A guest screenshot arrives from vphoned as JPEG; a `.png` name converts it through
`tools/windows-screen-capture.ps1`, which also does the `--desktop` capture. `logs` collects
in windows of at most 60 s (`logs.syslog`), so `--follow` can miss lines between two windows.
`forward` adds QEMU user-mode (`hostfwd_add`) rules through the run's QMP; they need a slirp
netdev, are gone when the VM stops, and fail with an explicit error otherwise. `ui button lock`
presses power and fails unless vphoned then reports the screen locked or off; on the Windows
guest the press has opened Siri instead of locking. `push` always fails: vphoned cannot
simulate remote notifications (`notify.post` is a Darwin notification).
