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

`tools/package-app.py` leaves the developer's Swift CLI build intact and strips its debug sections
from the packaged copy. `--compress-create` additionally applies transparent NTFS compression to
`runtime\create` on supported volumes. It leaves normal-boot files and user data alone; the
packaging summary still reports logical file sizes.

## Make, restore, and boot a new VM

In PowerShell, from the checkout:

```powershell
python setup/create-phone.py --name myphone --dry-run
python setup/create-phone.py --name myphone
python setup/create-phone.py --list
python setup/create-phone.py --name ios27 --device iPhone17,3 --ios 27.0.1
```

This defaults to **iPhone17,3 / iOS 26.6.2 (23G90)** with **cloudOS 26.4 (23E5207q)**, scale 1x,
and vsock CID 3. `--device ID --ios VERSION` picks another pairing from
`setup/data/compatibility.json`; `--list` prints the ones Windows creates: iPhone and iPad
restores with the standard patch preset over cloudOS 26.4 (23E5207q), whose GPU driver creation
verifies (`windowsTested` marks the pairings proven end to end on Windows). Restores Windows has
verified are pinned by size and SHA-256 in `create-phone.py`; the others are looked up in
`vphone-cli fw catalog` (Apple's CDN URLs) and checked by size and BuildManifest. A bundle records
its pairing in `.create-pairing`, so a resumed run keeps it (Warwin.exe resumes without
`--ios`). `--iphone PATH|URL` still forces any restore. `--scale` accepts 1, 2 or 3; iOS 27 is
raised to 2x and iPhone19,4 to 3x if less is requested. A restore whose SystemVolume root hash is
sha3_256_4k needs the restore ramdisk seal patch (`restoreramdisk-boot-apfs_sha3_hash`; iPhone17,3
27.0.1 does not: its root hash is SHA-256), which on Windows reads and replaces
`apfs_sealvolume` inside the ramdisk with `apfs-inject --get/--put` (no APFS mount, no admin).
Use `--no-window` to keep graphics attached without a
window, or `--trim` to apply the optional trimmed service profile at first boot.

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

`--through STEP` stops after the named step. The creator writes each successful step to
`VM/.create-state`; repeat the original command (without `--through` to finish, and with the
same firmware and display options). An existing bundle's display scale must match `--scale`;
the creator refuses a mismatch. A dry run follows the recorded state and skips completed
steps, so use a new name for the full plan. It does not create the VM or start QEMU.

| Step | What it does |
|---|---|
| `sanity` | Checks staged host tools, pinned ROM hashes, and disk space. |
| `bundle` | Uses `setup/lib/make-bundle.py` to create the sparse disk, blank NVRAM and SEP storage, ROM copies, configuration, and random ECID. |
| `firmware` | Downloads or verifies the cloudOS IPSW first, then the iOS IPSW in the background (its SHA-256 is computed as the bytes arrive, so a fresh download is not read twice). Meanwhile it reads the GPU driver from the cloudOS image (see `gpu-driver`) and fetches the VPhone release resources for `prepare`; a failure there is left to that step. |
| `gpu-driver` | Verifies the cached `AppleParavirtGPUMetalIOGPUFamily.bundle` by module SHA-1 (`b5d95b38…`). Use `--gpu-driver-bundle` or `GPU_DRIVER_BUNDLE` for a known copy. On a cache miss it reads the driver straight from the cloudOS IPSW, no VM: the System volume image (the BuildManifest's `OS`, `094-39278-029.dmg.aea`) is an AEA archive that carries its own key (`encryption_key` in its authenticated prologue, as PCC images do), so `vphone-cli fw aea-decrypt` checks and decrypts it into a raw APFS container and 7-Zip reads the bundle (about 3 minutes with the Debug vphone-cli; all three files are byte-identical to a stock restore's). Only if the image carries no key or that fails does it restore stock cloudOS in a disposable VM **using the default Production identity**, read the driver from APFS with 7-Zip, and delete the temporary restore after caching the driver. Research panics in AppleSEPXART; do not force that identity. Apple's key service (`fcs-key-url`) no longer serves this build's key (HTTP 403), so the embedded key is the only static route. |
| `prepare` / `patch` | Calls `vphone-cli fw prepare` with both IPSWs, the verified GPU driver, and the release resources; then patches all boot-chain components. An interrupted patch re-prepares its input on resume. |
| `restore` | Starts DFU via `tools/windows_vm.py`, calls `tools/restore-windows.py` to **erase** the VM disk, and requires the guest's `Restore Finished` marker. An interrupted erase retry resets the bundle's sparse storage, NVRAM, and SEP storage; do not use an existing guest as a target. While the VM restores, `vphone-cli fw aea-decrypt` decrypts the iOS SystemOS cryptex (`Cryptex1,SystemOS`, which only `cfw install` reads; key from Apple's key service, as `cfw install` fetches it) beside the restore tree; a finished decryption replaces the encrypted image in place, as `restore --offline` leaves it, so `cfw install` skips its own decryption (about 10 minutes with the Debug vphone-cli). A failed or interrupted decryption is discarded and `cfw install` decrypts as before (`VM/.cryptex-decrypt.log`). |
| `cfw` | Stages and builds stock SSHRD, switches the tree to `ssh`, sets `auto-boot=false` and starts recovery. It boots the ramdisk with `restore-windows.py --boot-ramdisk` and waits for SSH over this VM's mux port. It repairs the gigalocker name if needed, mounts the guest volumes, calls the Windows `cfw install` SFTP backend, syncs and unmounts, and stops that recovery run. Offline, it flips the System snapshot, restores `auto-boot=true`, returns the tree to `full` mode and patches the LLB display scale. The full restore tree is removed by default after this; set `--keep-artifacts` to retain it. |
| `booted` | Starts normal mode with graphics and a per-run vsock socket. After vphoned is healthy and `setup.status` reports `data_migration_done`, it skips Setup Assistant, unlocks the screen and sets Auto-Lock to Never. For lower scales it checks the guest device tree and the running scale; when a restart is required it shuts down and waits for the supervisor to exit before restarting. At 1x it generates the boot logo using the guest's own images. |

Each finished step prints `[setup] STEP took N min` and appends `STEP<TAB>seconds<TAB>finish time` to
`VM/.create-times`, so a creation's step times can be compared across runs.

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
and restart. `--stop` asks the normal guest to shut down through vphoned. If an unresponsive
VM or recovery VM must be stopped, use `python tools/windows_vm.py stop RUN` with its exact
run directory. These scripts do not stop other VMs or manage VMs launched in external run
directories.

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
