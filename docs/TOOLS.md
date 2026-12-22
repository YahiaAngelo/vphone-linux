# Tools

Scripts in `tools/`, plus the root-level `./vphone` launcher. Most change to the repository root
first, so you can run them from anywhere. They need Python 3 (some need `python3-pillow`), `socat`
and, for profiling, `perf`.

Common arguments:

- **`SOCK`**: a QMP Unix socket. Start the VM with `-qmp unix:$PWD/runs/qmp.sock,server,nowait`
  (`tools/boot-test.sh` does this for you, at `runs/RUN/qmp.sock`). QMP serves one client at a time.
- **`CID`**: the VM's vsock CID (`run-vphone.sh`'s `CID`, default 3). vphoned listens on port 1339.
- **`RUN`**: a run name. Output goes to `runs/RUN/` (`serial.log`, `stderr.log`, `qemu.log`,
  `qmp.sock`).
- **Coordinates** are guest pixels on the 1290x2796 grid, whatever `GFX_RES` is. QMP's absolute
  pointer is scaled to the display.

## Setup

| Script | Usage | What it does |
|---|---|---|
| `vphone` | `./vphone [start\|stop\|status\|list\|logs\|install\|help] [VM]`, `./vphone --fast` | Root-level launcher for an existing VM: finds a completed VM (or uses `$VPHONE_VM`) and calls `setup/start-vm.sh` with a window. `--fast` returns as soon as QEMU is up instead of waiting to unlock; other `start-vm.sh` options (`--no-window`, `--cid N`, `--trim`, `--untrim`) pass through; `install` symlinks the command into `~/.local/bin` so it works from any directory. `MEM`, `SMP` and `TOOLBAR` pass through; the CID comes from the VM's `cid` file. With several VMs, `start` shows `start-vm.sh`'s menu; other commands need a name. A half-created VM can still be started by explicit name/path. |
| `check-host.sh` | `tools/check-host.sh` | Checks this PC against the requirements in SETUP.md (CPU, RAM, `/dev/shm`, Vulkan GPU, `/dev/vhost-vsock`, `vm.max_map_count`, Rust, meson). Changes nothing. |
| `omarchy-window.sh` | `tools/omarchy-window.sh [--remove]` | Omarchy/Hyprland: adds a window rule (`~/.config/hypr/vphone-linux.lua`) so the iPhone window floats centred at its own shape instead of being tiled. `--remove` takes it out. |
| `import-vm.sh` | `tools/import-vm.sh SOURCE NAME` | Copies a vphone-cli VM (a local path or `user@mac:path` over ssh) into `vms/NAME`, sparse, writes its `ecid` file and keeps a `vms/NAME.pristine` copy. |

`../build.sh` builds the submodules and QEMU (see [SETUP.md](SETUP.md#3-build)).

The commands for a running phone (`run`, `applog`, `crash`, `shot`, `ui`, `tap`, `shell`, `debug`, `frida`,
`trace`, `clone`, `mcp`, ...) are in `tools/vphone_*.py`; see [RESEARCH.md](RESEARCH.md),
[APP-DEVELOPMENT.md](APP-DEVELOPMENT.md) and `vphone help`. `tools/vphone_vsock.py` is the one place that
connects to a guest port.

## Running VMs for tests

| Tool | Usage | What it does |
|---|---|---|
| `boot-test.sh` | `VMDIR=vms/test tools/boot-test.sh RUN CID [qemu args]` | Boots `VMDIR/vm` with the GPU and a window (`WINDOW=0` for headless) and a QMP socket in `runs/RUN/`. Waits for vphoned, then retries `screen.unlock` until the guest unlocks. Prints `vphoned up t=...` and `unlocked t=...`, or `fatal`. First stops any VM a previous `boot-test.sh` started, and refuses to boot a `Disk.img` that another QEMU holds. Environment (`SMP`, `QEMU`, `VPHONE_*`, ...) passes through. Use a copy of your VM. |
| `stuck.sh` | `tools/stuck.sh VM_DIR SECONDS [qemu args]` | Boots with a gdb stub, waits, then prints every CPU's pc/sp/lr/cpsr, CPU 0's ELR/ESR/FAR and TTBRs, and the code around them. For boots that hang. |
| `firstfault.py` | `tools/firstfault.py VM_DIR [--after TEXT] [--n N] [--secs S] [--ctx L]` | Boots with `-d int,unimp` streamed through a FIFO and prints the exception log around the first N aborts or undefined instructions after a trigger line (default `Guarded Execution Enter`). Avoids multi-GB logs. |

## vphoned (guest daemon over vsock)

| Tool | Usage | What it does |
|---|---|---|
| `install-ipa.py` | `tools/install-ipa.py APP.ipa [--launch BUNDLE_ID] [--cid CID]` | Uploads an .ipa to the guest over vsock, installs it with `apps.install` (vphoned signs it in the guest) and optionally launches it. Works with an unsigned `xtool dev build --ipa`. |
| `app-logs.py` | `tools/app-logs.py PROCESS [--subsystem S] [--seconds N] [--cid CID] [--json]` | Prints an app's log lines from the running guest (vphoned `logs.syslog`), one per line; `--subsystem` keeps only the app's own `os.Logger` lines. See [APP-DEVELOPMENT.md](APP-DEVELOPMENT.md). |
| `vphoned.sh` | `tools/vphoned.sh [-c CID] METHOD PATH [JSON]` | One HTTP request to vphoned, e.g. `GET /v1/health`, or `POST /v1/rpc '{"method":"screen.unlock","params":{},"id":1}'`. Uses AF_VSOCK with a 4 MiB socket buffer, or the `uds` socket when `$VSOCK_DIR/$CID.sock` exists. Keeps its write side open, as vphoned requires. `VPHONED_TIMEOUT` (default 300 s). |
| `vphoned-update.sh` | `tools/vphoned-update.sh [-c CID] BINARY` | Replaces the guest's vphoned through its self-update: uploads to `/var/root/Library/Caches/vphoned.next`, then `agent.apply_update` with the SHA-256. The binary must be signed the way vphone-cli's `StageBundle.sh` signs it. Changes the VM's disk. |
| `guest-get.py` | `tools/guest-get.py CID GUEST_PATH LOCAL_PATH` | Downloads a file with `GET /v1/files/content`, streaming. On `VSOCK=vhost` this stops after 64 KiB. |
| `guest-read.py` | `tools/guest-read.py CID GUEST_PATH LOCAL_PATH [SIZE]` | Downloads a file with the `files.read` RPC (base64 in JSON). Works on vhost-vsock. Default limit 512 MiB. |

## Input and screen (QMP)

| Tool | Usage | What it does |
|---|---|---|
| `qmp.py` | `tools/qmp.py SOCK shot OUT.png` · `tap X Y` · `swipe X0 Y0 X1 Y1 [MS [STEPS]]` · `home` · `key QCODE...` | Screenshot, tap, swipe (default 300 ms, 20 steps), Home (a middle click, which the touchscreen turns into Cmd+H) and key presses. |
| `screen-changed.py` | `tools/screen-changed.py SOCK save PATH` · `tools/screen-changed.py SOCK BEFORE.ppm` | Saves a PPM screendump, or exits 0 if the screen now differs clearly from `BEFORE`, else 1. Needs Pillow. |
| `set-scale.sh` | `tools/set-scale.sh VM-DIR 1\|2\|3` | Changes the screen scale in one step, with the VM running: sets it in the guest's device tree (`guest-dt-scale.py`), clears iOS's cached scale through vphoned, shuts the guest down, patches LLB (`display-scale.py`) and writes `gfx-res` from the VM's 3x size. iOS 27 does not go below 2x. |
| `auto-lock-never.py` | `tools/auto-lock-never.py VM-DIR [CID]` | Sets the running guest's Auto-Lock to Never through ManagedConfiguration (`script.eval`), as Settings does. Where profiled ignores it (a vphoned without ManagedConfiguration's write entitlements, installed before `cfw install` added them), re-signs the VM's `.vphoned.signed` with them, installs it with `vphoned-update.sh` and tries again. The setting survives reboots. |
| `guest-dt-scale.py` | `tools/guest-dt-scale.py CID [SCALE]` | Shows or sets the screen scale in a running guest's own device tree (`/product` `artwork-scale-factor`, which iOS 27 reads too), through vphoned; keeps the original in the guest and in `runs/guest-dt-scale/`. Takes effect from the next boot. See [ADVANCED.md](ADVANCED.md#display-scale). |
| `display-scale.py` | `tools/display-scale.py NVRAM [SCALE]` | Shows or sets iOS's screen scale by patching LLB in `nvram.bin` (`0` restores). Use it with a matching `gfx-res`. See [ADVANCED.md](ADVANCED.md#display-scale). Run it on a stopped VM, and keep a backup. |
| `guest-1x-logo.py` | `tools/guest-1x-logo.py CID` | At 1x, gives the guest 1x copies of its boot Apple logo (halved from its own @2x images in ProgressUI.framework), which iOS otherwise lacks, leaving the boot screen black. Remounts `/` writable through a one-shot launchd job first. Takes effect from the next boot. |

## The VM window

With `WINDOW=1` (and `GFX=1`), reims-vgpu's window gets a button bar on its right: Home, Lock,
Volume up, Volume down, Screenshot, and Fold on a foldable guest (iPhone Duo). `run-vphone.sh`
starts `tools/window/vphone-window.py` next to QEMU, which does the work; `TOOLBAR=0` leaves the
window bare.

The companion also relays the host's wall clock after vphoned connects, every minute, and after
host clock changes or suspend. A separate worker first checks the guest's `clock` capability,
then offers only `time.clock`'s `time` value. vphoned preserves a clock set manually in Settings.
The relay does not change automatic-time or time-zone preferences. Requests share a bounded
deadline, retry sequentially after disconnection, and do not hold the button-action lock. A refusal from the guest waits for the next minute rather than the 5 s retry.
`VPHONE_CLOCK_SYNC=0` turns the relay off, for a guest run at a deliberate clock offset.

| Tool | Usage | What it does |
|---|---|---|
| `window/vphone-window.py` | started by `run-vphone.sh`; by hand: `tools/window/vphone-window.py SOCKET [--cid CID] [--px 48]` | Talks to the window over its control socket (`REIMS_VGPU_WINDOW_CONTROL`, `$XDG_RUNTIME_DIR/vphone-window-$CID.sock`) and to vphoned over vsock. Sends the bar; turns clicks into `input.button` (home, lock, volume-up, volume-down), `screen.screenshot` (saved to `~/Pictures/vphone/`, with a desktop notification) and `display.posture` (the fold). On a foldable guest it follows the hinge (`display.orientation`'s `fold_angle`) and turns the window a quarter clockwise while the Duo is open, where iOS draws the inner display sideways on the one panel. It ends with QEMU. |
| `window/make-icons.py` | `tools/window/make-icons.py [PX]` | Draws the bar's icons into `tools/window/toolbar-PX.rgba` (needs Pillow; the 48 and 96 px atlases are committed). |

The control socket's messages, one per line: `toolbar ATLAS PX id,id,...` (an RGBA8 atlas, `2*PX` wide
and `PX` high per button: normal, then lit), `toolbar off`, `rotate 0|90|180|270` (clockwise, the
pointer mapping follows); the window answers `button ID` on a click.

Closing the Duo goes open → book → closed: straight from open flat, SpringBoard on this guest takes
the closed hinge but stays on the inner display.

## Latency and frame-rate benchmarks

| Tool | Usage | What it does |
|---|---|---|
| `tap-latency.py` | `tools/tap-latency.py SOCK NAME X Y [NAME X Y ...]` | From the home screen, taps each icon and reports the seconds to the first screen change and to a settled screen, then goes Home. QMP only (no vphoned). Example apps on the default home screen: `Calendar 497 1015 Settings 1089 1953 Maps 200 1953 Photos 794 1015`. |
| `switch-latency.sh` | `tools/switch-latency.sh RUN CID BUNDLE_ID [URL]` | Asks vphoned to `apps.launch` a bundle and reports the time to the first screen change and when vphoned answered. Pass a URL (e.g. `calshow://`) to skip vphoned's slow running-apps listing. Screenshots go to `runs/RUN/sw-BUNDLE/`. |
| `scroll-bench.sh` | `tools/scroll-bench.sh RUN CID [boot-test args]` | Boots with `REIMS_VGPU_STATS=1`, waits, then runs `scroll-measure.sh`. |
| `scroll-measure.sh` | `tools/scroll-measure.sh RUN CID` | On a running VM (booted with `REIMS_VGPU_STATS=1` and `-name vphone,debug-threads=on`): opens Settings, warms it, scrolls for about 15 s, and prints frames/s per second, the average, the worst gap and the vCPU load. |
| `swipe-film.py` | `tools/swipe-film.py SOCK OUTDIR X0 Y0 X1 Y1 [SECONDS]` | Swipes and takes a PPM screendump every ~35-50 ms. Saves downscaled PNG frames and prints how much each differs from the previous and the last. Pair it with `VPHONE_TOUCH_TRACE=1`. |
| `perf-apps.sh` | `tools/perf-apps.sh RUN CID [boot-test args]` | Boots, records `perf` on QEMU for 40 s while opening four apps (Home after each), shuts down, and prints the DSO and symbol breakdown of vCPU threads. Output in `$PERF_OUT` (default `$TMPDIR/perf-apps`). |

## Profiling helpers

| Tool | Usage | What it does |
|---|---|---|
| `thread-cpu.py` | `tools/thread-cpu.py PID SECONDS [INTERVAL]` | Per-thread CPU (% of a core) every interval: total, each vCPU (`CPU n/TCG`), the busiest other threads. Needs `-name ...,debug-threads=on` for named vCPU threads. |
| `cpu-sample.py` | `tools/cpu-sample.py SOCK SECONDS [INTERVAL]` | Samples each AP vCPU's PC and exception level over QMP (`info registers -a`). Prints `I` (idle), `K<pc>` (kernel) or `U<pc>` (user) per CPU. Set `IDLE_PC` to this boot's idle-loop PC (the default is from one test boot; the kernel slides every boot). Biased: TCG updates the PC only at helper calls. |
| `dsc-symbolize.py` | `tools/dsc-symbolize.py SAMPLES CACHE_BASE [TOP]` | Attributes user-mode PCs (tokens `U<pc>`, as `cpu-sample.py` writes them) to shared-cache images and functions, using the guest's dyld shared cache copied to `dsc/` (its main file, subcaches and `.symbols` file: function names come from each image's exported symbols and the local symbols Apple keeps in `.symbols`). `CACHE_BASE` is the cache's load address in this boot (`sharedCache.base` of a crash report, e.g. after `processes.kill` with `signal: QUIT, force: true` on a widget). Some frameworks (SwiftUI) ship almost no local names. |
| `guestbench/` | `tools/guestbench/build.sh`, then `tools/guestbench/run.py [--cid CID] [--runs N] [--settle S]` | A fixed workload run inside the guest (indirect branches, malloc, memcpy, syscalls, file I/O, page faults, CoreFoundation, float, a 4-thread lock), for comparing QEMU builds. `run.py` uploads it through vphoned, runs it as one-shot launchd jobs (one uncounted warm-up run first) and prints each run's phase times and the medians. Building needs the iOS SDK and `ld64.lld` from `xtool sdk install`, and `rcodesign` (iOS kills unsigned code). Phase times vary 2-5% within a boot and more between boots: compare several fresh boots of each build. |
| `guest-top.py` | `tools/guest-top.py [SECONDS] [--cid CID] [--top N]` | Which guest processes use the CPU: reads vphoned's process list twice, SECONDS apart, and prints the largest CPU-time increases. |
| `service-profile.py` | `tools/service-profile.py CID trimmed\|none [--allow LABEL ...]` | Applies vphoned's service profile: `trimmed` turns off about 137 background daemons (always keeping `com.apple.generativeexperiencesd`, which older vphoned builds turn off and an idle iOS 27 guest then spins without), `none` turns them on again. Takes effect at the next boot; `setup/start-vm.sh --trim`/`--untrim` and `create-vm.sh --trim` do the restart. |
| `pin-threads.sh` | `tools/pin-threads.sh PID [show]` | Pins a running QEMU's threads: each vCPU thread (`CPU n/TCG`) alone on its own physical P-core, the GPU threads (`reims-vgpu.*`, `metal2vulkan*`) and QEMU's main thread on those cores' hyper-thread siblings, everything else on the E-cores. `show` prints the placement without applying it. The defaults are for an i7-14700K; override them with `VCPU_CORES` (space-separated, default `0 2 4 6 8 10 12 14`), `GPU_CPUS` (default `1,3,5,7,9,11,13,15`) and `OTHER_CPUS` (default `16-27`). Needs `-name ...,debug-threads=on`. Measured no difference on the Settings scroll; provided for experiments. |
| `jit-stats.py` | `tools/jit-stats.py SOCK SECONDS` | QEMU's JIT counters (`info jit`: code size, TBs, flushes, invalidations, partial TLB flushes) and their rates over an interval. |
| `perf-tlb-share.sh` | `tools/perf-tlb-share.sh PERF.DATA [TOP]` | Share of samples in softmmu TLB fill/page walk, TLB flush and memory slow-path symbols, plus the top symbols. Sums both PMUs of a hybrid CPU. |
| `validate-run.sh` | `tools/validate-run.sh RUN CID BUNDLE_ID` | Boots under the Khronos Vulkan validation layer (errors only, to `runs/RUN/validation.log`, with backtraces through `M2V_VALIDATION_BACKTRACE`), launches an app, and reports validation errors and NVIDIA Xid faults (`journalctl -k`). |

## vsock diagnostics

| Tool | Usage | What it does |
|---|---|---|
| `vsock-rings.py` | `tools/vsock-rings.py SOCK` | The vhost-vsock device's virtqueue layout (QEMU's view) and each ring's avail/used index from guest memory. Diagnoses a vsock that times out on every port (overlapping rings). |
| `vsock-boot-check.sh` | `tools/vsock-boot-check.sh N CID0` | N headless boots (`VMDIR` as for `boot-test.sh`). For each, whether vphoned answers, plus the ring layout. Uses CIDs `CID0`, `CID0+1`, ... |

## Firmware and recovery-mode USB (research)

| Tool | Usage | What it does |
|---|---|---|
| `im4p_payload.py` | `tools/im4p_payload.py IN.im4p OUT.bin` | Extracts an IM4P payload and LZFSE-decompresses it (needs `liblzfse`). For looking at firmware you extracted yourself. |
| `vusb-host.py` | `tools/vusb-host.py SOCK STEP...` | Talks to QEMU's `vresearch-vusb` device (the guest's USB device side in recovery/DFU mode) over its chardev, as the USB host would. Steps: `reset`, `setup:<8 hex bytes>`, `xfer:<ep>[:hex]`, `abort:<ep>`, `wait:<s>`. Experimental. |
| `vusb-usbip.py` | `tools/vusb-usbip.py SOCK` | Exports that device as a USB/IP server on 127.0.0.1:3240 (`usbip list -r 127.0.0.1`). Used by the Linux restore: DFU/recovery transfers are split into 512 bytes, the RestoreOS and SSH-ramdisk stages (05ac:12a8, 12ac) forward each URB whole with its zero-length packet. Experimental. |

Recovery mode: boot a scratch copy of the VM whose `Disk.img` is blank (`truncate -s 1G Disk.img`) with
`CID=0 ./run-vphone.sh DIR -chardev socket,id=vusb,path=$PWD/vusb.sock,server=on,wait=off -global vresearch-vusb.chardev=vusb`.
LLB then enters recovery mode and presents the USB device.

## Creating the VM on Linux

Used by [CREATE-ON-LINUX.md](CREATE-ON-LINUX.md). The ones marked "root" need sudo.

| Tool | Usage | What it does |
|---|---|---|
| `gpu-driver-from-cloudos.sh` | `tools/gpu-driver-from-cloudos.sh CLOUDOS.ipsw OUT-DIR` | Gets the GPU driver for `fw prepare --gpu-driver-bundle`: restores the stock cloudOS into a temporary VM over USB/IP, reads `AppleParavirtGPUMetalIOGPUFamily.bundle` from its System volume with 7-Zip (or, where 7-Zip cannot open the disk, through `apfs-copy-out.sh`), deletes the VM. |
| `apfs-copy-out.sh` | `tools/apfs-copy-out.sh DISK.img VOLUME PATH DEST-DIR` | Copies a file or folder out of an APFS volume of a VM disk (volume 0 is the System volume), read-only, through this checkout's linux-apfs-rw module. Needs sudo. For hosts whose 7-Zip cannot open iOS disks (7-Zip 26.04: "Cannot open the file as [APFS] archive"). |
| `new-vm.sh` | `tools/new-vm.sh VM-DIR [ECID]` | Makes an empty VM bundle for a Linux restore: `config.plist` (OpenAVB/OpenSEP, a machine identifier with a random or given ECID), `ecid`, `udid-prediction.txt`, the ROMs and empty sparse disk, NVRAM and SEP storage. |
| `dfu-up.sh` | `tools/dfu-up.sh VM-DIR RUN-DIR` | Starts the VM with QEMU (`qemu/build`, or `QEMU=`) and `vusb-usbip.py`: in DFU when `nvram.bin` holds no firmware, at iBoot's recovery prompt when it does and `auto-boot=false`. Stops any older exporter first. `GFX=1 WINDOW=1` opens the display window. Logs to `RUN-DIR`; refuses a disk another QEMU holds. QEMU and the exporter run under `timeout ${DFU_TIMEOUT:-43200}` (12 h): a first `cfw` on a fresh disk can outlast 4 h on a slow host, so raise it (e.g. `DFU_TIMEOUT=86400`) before starting rather than killing the `timeout` wrapper, which stops QEMU. |
| `build-usbsock.sh` | `tools/build-usbsock.sh [VPHONE-CLI-DIR]` | Builds `.build/vphone-usbsock` from `tools/usbsock/vusb-socket.c` and vphone-cli's `VPhoneHypervisor` USB files: it serves vphone-cli's `vphone-usb.sock` (VPUS RPC for libirecovery) and `vphone-usbmuxd.sock` (a user-space usbmuxd) from QEMU's vusb chardev. `dfu-up.sh` runs it instead of `vusb-usbip.py` when `VPHONE_USB_TRANSPORT=socket`; no root, vhci or usbmuxd. |
| `dfu-stop.sh` | `tools/dfu-stop.sh VM-DIR` | Stops the VM that runs this VM directory's disk and its USB/IP exporter, between the creation steps. |
| `restore-tree-mode.sh` | `tools/restore-tree-mode.sh LIB VM ssh\|full` | Switches the restore tree between a full restore and the SSH ramdisk: ramdisk, trust cache, TXM pre-check patch, research restore kernel, and manifest digests over the retyped images. `full` puts the saved files back. No root. |
| `nvram-autoboot.py` | `tools/nvram-autoboot.py NVRAM [--auto-boot true\|false] [--dry-run]` | Edits the guest's NVRAM banks in `nvram.bin` (stopped VM): sets `auto-boot` and drops the restore's `boot-args`. `false` makes iBoot stop at recovery for the SSH ramdisk; `true` boots the installed system. |
| `build-usbmuxd-32k.sh` | `tools/build-usbmuxd-32k.sh` | Builds stock usbmuxd with a 32 KiB USB MTU into `.build/usbmuxd-32k/` (no autotools needed). |
| `usbmuxd-32k.sh` | `sudo tools/usbmuxd-32k.sh` | Root. Stops and runtime-masks the system usbmuxd and runs the 32 KiB one (pidfile `/run/usbmuxd-32k.pid`). |
| `usbip-autoattach.sh` | `sudo tools/usbip-autoattach.sh` | Root. Attaches whatever the local exporter offers whenever nothing is attached, so each restore stage is picked up. Also installs a runtime udev rule so the user can open the device in DFU/recovery mode. Ctrl-C to stop. |
| `dfu-diagnose.sh` | `tools/dfu-diagnose.sh [RUN-DIR]` | Read-only. When `recovery-probe` finds nothing: checks QEMU, the exporter, the attach loop, the attached Apple device and whether this user can open it. |
| `ssh-ramdisk-stage.sh` | `tools/ssh-ramdisk-stage.sh [--bootstrap-only] [OUT]` | Downloads pinned, checksummed SSHRD tools. Stock staging requires no Darwin SDK. `VPHONE_SSHRD_BOOTSTRAP` selects a validated prebuilt ECID bootstrap. `VPHONE_SSHRD_BOOTSTRAP_BUILD=1` opts into a source build with clang, a Darwin SDK and rcodesign. `--bootstrap-only` upgrades an existing tree only when requested. No root. |
| `sshramdisk-bootstrap/build.sh` | `tools/sshramdisk-bootstrap/build.sh OUT` | Cross-builds and ad-hoc signs the arm64 iOS bootstrap. It preserves watchdog disable, `standardMuxOnly`, and Dropbear's inetd interface while advertising the guest's own ECID. `check.py OUT` verifies the artifact's architecture, code hashes and signed entitlements. |
| `ssh-ramdisk-inject.sh` | `sudo tools/ssh-ramdisk-inject.sh` | Root. Adds the SSH tools (dropbear and friends) to the extracted cloudOS restore ramdisk. |
| `ssh-ramdisk-repack.sh` | `tools/ssh-ramdisk-repack.sh [STOCK.dmg] [PAYLOAD] [OUT.dmg]` | Puts the modified APFS payload back into the stock `rdsk` IM4P wrapper. |
| `ssh-ramdisk-rebuild-signed.sh` | `tools/ssh-ramdisk-rebuild-signed.sh LIB VM` | Builds the SSH ramdisk: the VM's stock restore ramdisk with the staging tree injected (`ssh-ramdisk-inject.sh`, root, once) and repacked (`ssh-ramdisk-repack.sh`), into `runs/sshramdisk/out/`. |
| `ssh-ramdisk-trustcache.py` | `tools/ssh-ramdisk-trustcache.py STOCK.rtsc SSH-TREE OUT.rtsc` | Builds the ramdisk's trust cache: the stock entries plus the cdhash of every Mach-O in the SSH tree, sorted. |
| `ssh-ramdisk.sh` | `tools/ssh-ramdisk.sh 'CMD'` | Runs a command on the booted SSH ramdisk as root, through usbmuxd. |
| `usbmux-connect.py` | `tools/usbmux-connect.py proxy PORT` | A small iproxy through usbmuxd (the SSH ProxyCommand). Set `VPHONE_ECID` to select exactly one vphone by its ECID; the value is hex with an optional `0x`. A malformed ECID, missing match, or ambiguous match fails closed. `USBMUX_DEVICE` can further pin the handle if it agrees with that match. Without `VPHONE_ECID`, the generic device fallback remains available. |
| `sshfs-remote-sftp.sh` | sshfs `-o ssh_command=tools/sshfs-remote-sftp.sh` | Runs `/usr/libexec/sftp-server` as a command, because the ramdisk's dropbear has no SFTP subsystem. `cfw install` uses it. |
