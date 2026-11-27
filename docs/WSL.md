# Running vphone-linux on Windows (WSL2)

vphone-linux runs inside WSL2 on Windows 11 with the same two steps as on a Linux PC
(`./setup/setup.sh`, then `./setup/create-vm.sh`). The scripts detect WSL and adapt. This page lists
what is different and what to set up once.

To run Warwin natively on Windows without WSL, use the [Windows guide](CREATE-ON-WINDOWS.md) instead.

## What differs from a Linux PC

| | Linux PC | WSL2 |
|---|---|---|
| GPU path | the host GPU's Vulkan driver (NVIDIA tested) | **lavapipe** (Mesa's CPU Vulkan driver); see below |
| Window (`WINDOW=1`) | X11/Wayland | WSLg (built into WSL on Windows 11) |
| linux-apfs-rw | built against `linux-headers-$(uname -r)` | built against Microsoft's WSL kernel source, fetched and built once by `tools/wsl-kernel-tree.sh` (~10 min, ~6 GB) |
| `usbip` | distro package | Ubuntu's `linux-tools-*` copy, linked to `/usr/local/bin/usbip` by `setup.sh` |
| USB/IP, vhost-vsock, vhci-hcd | kernel modules | the same modules ship with the WSL kernel |
| USB access during a restore | libirecovery's `uaccess` rule (needs a logind seat) | `setup/data/70-vphone-apple-usb.rules`, installed by `setup.sh` (WSL has no seat) |
| CPU placement | `run-vphone.sh` pins QEMU to the P-cores (`/sys/devices/cpu_core`) | not possible: Windows schedules WSL's vCPUs |

**Why lavapipe.** WSL2 has no native Vulkan driver for the host GPU (NVIDIA's WSL driver ships
CUDA and Direct3D 12, not Vulkan). The only GPU-backed option is Mesa's `dzn` (Vulkan on
Direct3D 12; Ubuntu's Mesa does not build it). reims-vgpu imports guest RAM by pointer
(`VK_EXT_external_memory_host`) or, failing that, as dma-bufs from `/dev/udmabuf`, for every guest
surface. Tested with Mesa 26.0.8's dzn on an RTX 4080 SUPER: Vulkan 1.2, timeline semaphores,
swapchain and `VK_KHR_external_memory_fd` are there, but not `VK_EXT_external_memory_host` (dzn
offers it only with `ID3D12Device13::OpenExistingHeapFromAddress1`, which WSL's D3D12 does not
have) nor dma-buf import, and WSL has no udmabuf. lavapipe supports the pointer import, so it works,
but it draws on the CPU: expect lower frame rates than on a GPU, and fewer cores left for the
guest. `run-vphone.sh` picks lavapipe on WSL and keeps it to 4 threads (`LP_NUM_THREADS`). Set
`VK_DRIVER_FILES` yourself to try another ICD.

## One-time setup

1. **WSL itself** (PowerShell): `wsl --update`, and use WSL 2 with systemd (the default for new
   Ubuntu installs; otherwise add `[boot]` / `systemd=true` to `/etc/wsl.conf`).
2. **Memory and cores.** WSL gets half of the PC's RAM by default. The guest needs `MEM` (8 GB) in
   `/dev/shm` plus room for QEMU and lavapipe: give WSL 16 GB or more in
   `%UserProfile%\.wslconfig`:

   ```ini
   [wsl2]
   memory=24GB
   processors=24
   ```

   Then `wsl --shutdown` and reopen.
3. **Device access.** `./setup/setup.sh deps` installs, on WSL, the vhost-vsock rules from
   docs/SETUP.md and a udev rule that opens the guest's DFU/recovery/restore USB device to your
   user. A one-off `chmod 666 /dev/vhost-vsock` does not last: the next udev event on the device
   resets it and QEMU fails with `vhost-vsock: failed to open vhost device: Permission denied`.

4. **Keep everything on the Linux filesystem** (`~`), not under `/mnt/c`. Windows drives are
   mounted over 9P, which is far too slow for `Disk.img` and the build trees.

## IPSWs you already have on a Windows drive

`create-vm.sh` reuses files in `~/.cache/vphone`, by the catalog's file names. Copy them there
rather than downloading again. To use another Linux filesystem, set `VSETUP_CACHE` to the desired
directory; the creation preflight checks that directory's free space.

```sh
export VSETUP_CACHE="${VSETUP_CACHE:-$HOME/.cache/vphone}"
mkdir -p "$VSETUP_CACHE"
cp "/mnt/h/vphone-linux/ipsws/iPhone17,3_26.6.2_23G90_Restore.ipsw" \
   /mnt/h/vphone-linux/firmware/cloudOS-26.4-23E5207q.ipsw "$VSETUP_CACHE/"
```

A drive that was attached after WSL started (or a USB/network drive) may not be under `/mnt`
yet: `sudo mkdir -p /mnt/h && sudo mount -t drvfs H: /mnt/h`.

## Then

```sh
./tools/check-host.sh       # WSL-aware: lavapipe, WSLg, usbip
./setup/setup.sh
./setup/create-vm.sh --device "iPhone17,3" --ios 26.6.2 --scale 1
```

Scale 1 is the better choice on WSL: lavapipe's cost grows with the pixel count.

## Known problems on WSL

- **First boot: `userspace panic: datamigrator plugin SpringBoard.migrator hang`.** iOS's
  watchdog gives up on the first-boot data migration when the guest runs too slowly (WSL cannot
  keep QEMU on the P-cores). The guest stops in the panic and does not reboot: stop its QEMU and
  re-run `create-vm.sh`, which resumes at the first boot. Keep lavapipe small (`LP_NUM_THREADS`);
  `SMP=6` leaves Windows more room.
- **A restore or SSH-ramdisk boot waits forever for the next USB stage** (`waiting for the next
  stage's device` in the exporter log). Also seen on Linux (docs/CREATE-ON-LINUX.md §3): re-run
  `create-vm.sh`. It stops the VM first, and a restore starts again from a blank `Disk.img`,
  `nvram.bin` and `SEPStorage`.

- **`guest-1x-logo.py` warns that `/` stayed read-only** at the end of a scale-1 first boot: the
  system volume was still read-only 2 minutes after the tool's remount job. Only the boot logo's
  size is affected; the VM is usable and `create-vm.sh` goes on. Run
  `python3 tools/guest-1x-logo.py CID` again with the VM up to retry.

Status: the whole create flow, to an unlocked iOS 26.6.2 home screen at 1x (Metal on lavapipe in
a WSLg window), was run on WSL2 (Windows 11, Ubuntu 26.04, i7-14700K). The first boot's migration
needed one restart after the watchdog panic above.
