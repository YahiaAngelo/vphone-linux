#!/bin/bash
# Boot a vphone-cli VM bundle (copied from a Mac) on Linux with QEMU's
# vresearch101 machine.
#
#   run-vphone.sh <vm-dir> [extra qemu args...]
#
# <vm-dir> holds the bundle's Disk.img, nvram.bin and the two ROMs
# (AVPBooter.vresearch1.bin, AVPSEPBooter.vresearch1.bin), plus a file
# "ecid" with the machine's ECID in hex (from its machineIdentifier).
#
# Env: QEMU, ACCEL (tcg, or kvm on an Apple Silicon host), SMP (AP cores, default 8),
#      MEM (default 8G), GFX=1 to attach the
#      reims-vgpu paravirtual GPU, WINDOW=1 for its own window (with a button bar;
#      TOOLBAR=0 for none), REIMS_VGPU_WINDOW_CONTROL to override its control socket, LOG (-D file),
#      DFLAGS (-d flags), TRACE (-trace pattern), GDB=<port> to wait for gdb,
#      CID (vsock context ID, default 3; unique per running VM; 0 = no vsock),
#      VSOCK (uds | vhost: vsock datapath, see below), VSOCK_DIR (uds sockets).
#
# vphoned listens on vsock port 1339 in the guest (vphone-cli's control
# channel); from the host: tools/vphoned.sh (either datapath), or with VSOCK=vhost
# socat - VSOCK-CONNECT:$CID:1339
set -euo pipefail

VM=${1:?usage: run-vphone.sh <vm-dir> [qemu args...]}
shift
QEMU=${QEMU:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/qemu/build/qemu-system-aarch64}   # this checkout's
SMP=${SMP:-8}
MEM=${MEM:-8G}

ecid=$(tr -d ' \n' < "$VM/ecid")

# The ROM files a machine boots: config.plist's romImages (OpenAVB/OpenSEP for
# machines made by vphone-cli 2.10+) or Apple's Virtualization.framework names.
rom_name=$(python3 -c "import plistlib,sys;print((plistlib.load(open(sys.argv[1],'rb')).get('romImages') or {}).get('avpBooter',''))" "$VM/config.plist" 2>/dev/null)
seprom_name=$(python3 -c "import plistlib,sys;print((plistlib.load(open(sys.argv[1],'rb')).get('romImages') or {}).get('avpSEPBooter',''))" "$VM/config.plist" 2>/dev/null)
[ -n "$rom_name" ] || rom_name=AVPBooter.vresearch1.bin
[ -n "$seprom_name" ] || seprom_name=AVPSEPBooter.vresearch1.bin
machine="vresearch101,ecid=$ecid,sep-rom=$VM/$seprom_name"
# the serial number Virtualization.framework reported for this machine, if known
[ -f "$VM/serial" ] && machine+=",serial=$(tr -d ' \n' < "$VM/serial")"
# TB_SIZE: the TCG code cache in MiB (default by this PC's RAM; a QEMU before v0.9 stops at 2048,
# x86-64's reach without its block arena, and takes any larger value as that). An iOS guest keeps ~1.3M
# translated blocks live at ~18x expansion: the default 1 GiB filled every ~3.5 minutes (14 full
# flushes in 49 minutes), and every flush retranslates everything the guest runs next.
# ACCEL=kvm: run the AP cores natively on an Apple Silicon host (Asahi/Omarchy-M) with the
# linux-aurora-kvm kernel (docs/KVM.md); QEMU keeps the guest's GICs (kernel-irqchip=off).
if [ -z "${TB_SIZE:-}" ]; then
  ram_gib=$(($(awk '/^MemTotal/ {print $2}' /proc/meminfo) >> 20))
  if [ "$ram_gib" -ge 60 ]; then TB_SIZE=8192; elif [ "$ram_gib" -ge 30 ]; then TB_SIZE=4096
  else TB_SIZE=2048; fi
fi
if [ "${ACCEL:-tcg}" = kvm ]; then
  accel=(-accel kvm,kernel-irqchip=off)
else
  accel=(-accel "tcg,tb-size=$TB_SIZE")
fi
# A VM dir with a Disk.qcow2 (an overlay over Disk.img, `qemu-img create -f qcow2 -F raw -b ...`)
# writes the guest's disk there and leaves Disk.img untouched: the firmware reads Disk.img
# read-only (a qcow2 may be opened once only), and the root disk is the overlay.
if [ -f "$VM/Disk.qcow2" ]; then
  disk_pflash=(-drive "file=$VM/Disk.img,if=pflash,format=raw,readonly=on,file.locking=off")
  disk_root=(-drive "file=$VM/Disk.qcow2,if=none,id=root-pci,format=qcow2")
else
  disk_pflash=(-drive "file=$VM/Disk.img,if=pflash,format=raw,file.locking=off")
  disk_root=(-drive "file=$VM/Disk.img,if=none,id=root-pci,format=raw,file.locking=off")
fi
args=(
  "${accel[@]}"
  -smp "$SMP,maxcpus=$((SMP + 1))" -m "$MEM"
  -bios "$VM/$rom_name"
  # nvram.bin is Virtualization.framework aux storage: a 16 KiB header, then
  # the firmware store (HUFA) AVPBooter reads through the backdoor device
  -drive "file=$VM/nvram.bin,if=pflash,format=raw,offset=16384,file.locking=off"
  "${disk_pflash[@]}"
  # The firmware backdoor reads this disk during boot; XNU also expects the
  # root APFS disk to be present as an Apple VirtIO PCI storage device.
  "${disk_root[@]}"
  # Virtualization.framework also exposes the auxiliary storage as an "aux"
  # virtio-blk device; the RestoreOS builds its IONVRAM service from it. Like the pflash, it
  # starts past the 16 KiB aux-storage header: without the offset the restore writes the
  # firmware store at byte 0 and AVPBooter, which reads it at 16 KiB, falls back to DFU.
  -drive "file=$VM/nvram.bin,if=none,id=aux-pci,format=raw,offset=16384,file.locking=off"
  -serial mon:stdio
)
# The SEP coprocessor's persistent storage (Virtualization.framework's
# _VZSEPCoprocessorConfiguration storageURL); sepOS's SEPD reads it at boot
if [ -f "$VM/SEPStorage" ]; then
  args+=(-drive "file=$VM/SEPStorage,if=none,id=sep-storage,format=raw,file.locking=off")
fi

if [ "${GFX:-0}" = 1 ]; then
  # apple-gfx needs guest RAM as a shared file mapping
  # The bundle's screenConfig (1290x2796, 460 ppi), not the host screen's modes.
  # GFX_RES=860x1864 with LLB patched to 2x (tools/display-scale.py VM/nvram.bin 2), or 430x932
  # at 1x: the same 430x932-point screen with 2.25x / 9x fewer pixels for iOS to draw.
  # A VM folder's gfx-res file (e.g. 448x932 for 1x) sets its default. Keep the width a
  # multiple of 32 at 1x (rows a multiple of 128 bytes): NVIDIA's linear images need 128-byte
  # rows, so a 430-wide screen's surfaces were shadow-copied in and out on every pass (~10
  # screens per frame); at 448 the runtime aliases them instead.
  GFX_RES=${GFX_RES:-$(cat "$VM/gfx-res" 2>/dev/null || echo 1290x2796)}
  machine+=",gfx-device=apple-gfx-mmio,memory-backend=ram0,gfx-modes=${GFX_MODES:-$GFX_RES@60}"
  # Older QEMU builds reject unknown device globals. Forward density only when
  # the caller opts in and the selected QEMU supports pixels-per-inch.
  if [ -n "${GFX_PPI:-}" ]; then
    gfx_ppi=$(python3 - "${GFX_PPI}" <<'PY'
import sys

value = sys.argv[1]
if not value.isascii() or not value.isdecimal():
    sys.exit("run-vphone.sh: GFX_PPI must be an integer from 1 to 65535")
digits = value.lstrip("0") or "0"
if len(digits) > 5 or not 1 <= int(digits) <= 65535:
    sys.exit("run-vphone.sh: GFX_PPI must be an integer from 1 to 65535")
print(int(digits))
PY
    )
    args+=(-global "apple-gfx-mmio.pixels-per-inch=$gfx_ppi")
  fi
  # RADV (AMD) imports shared memory only as dma-bufs (no VK_EXT_external_memory_host), and
  # udmabuf's UDMABUF_CREATE_LIST accepts only a memfd sealed with F_SEAL_SHRINK: QEMU's seal=on. A
  # /dev/shm file fails with EINVAL, and memfd also imports on NVIDIA and Apple Silicon, so use it
  # everywhere. reims-vgpu needs the mapping on whole guest pages (iOS's 16 KiB), so align to 2 MiB:
  # a multiple of the guest page, and what the kernel needs for transparent huge pages.
  guest_page=$(( 1 << ${VPHONE_TARGET_PAGE_BITS:-14} ))
  ram_align=$(( 1 << 21 ))
  [ "$guest_page" -gt "$ram_align" ] && ram_align=$guest_page
  ram_backend="memory-backend-memfd,id=ram0,size=$MEM,share=on,seal=on,align=$ram_align"
  args+=(-object "$ram_backend"
         -global "apple-gfx-mmio.resolution=$GFX_RES"
         -global "apple-gfx-mmio.process-isolation=${GFX_ISOLATION:-on}")
  export REIMS_VGPU_WINDOW=${WINDOW:-0}
  export REIMS_VGPU_WINDOW_TITLE=${REIMS_VGPU_WINDOW_TITLE:-vphone-linux}
  # Every GPU task process must pick the same Vulkan device as QEMU (a task
  # process left to the loader picked llvmpipe). NVIDIA's manifest is nvidia_icd.x86_64.json on
  # Fedora and nvidia_icd.json on Arch/Omarchy and Debian.
  if [ -z "${VK_DRIVER_FILES:-}" ]; then
    for icd in /usr/share/vulkan/icd.d/nvidia_icd.x86_64.json /usr/share/vulkan/icd.d/nvidia_icd.json; do
      [ -f "$icd" ] && { export VK_DRIVER_FILES=$icd; break; }
    done
  fi
  if [ -z "${VK_DRIVER_FILES:-}" ] && grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; then
    # WSL2 has no native Vulkan driver for the host GPU, only Mesa's dzn (Vulkan on D3D12),
    # which cannot import guest RAM by pointer (VK_EXT_external_memory_host) and has no udmabuf
    # fallback. lavapipe can: it renders on the CPU, slower but complete. Present goes through
    # WSLg's Wayland/X server. Set VK_DRIVER_FILES to try another ICD. (A VM's virtio-gpu Venus
    # lacks the same extension: there too, VK_DRIVER_FILES=.../lvp_icd.json.)
    for icd in /usr/share/vulkan/icd.d/lvp_icd.json /usr/share/vulkan/icd.d/lvp_icd.x86_64.json; do
      [ -f "$icd" ] && { export VK_DRIVER_FILES=$icd; break; }
    done
    # lavapipe's rasterizer threads compete with the vCPUs, and WSL cannot keep QEMU on the
    # performance cores (no /sys/devices/cpu_core): a guest starved of CPU trips iOS's first-boot
    # watchdog ("datamigrator plugin SpringBoard.migrator hang"). Keep lavapipe to a few threads.
    export LP_NUM_THREADS=${LP_NUM_THREADS:-4}
  fi
  # A degradation reims-vgpu would die at (its DIES list) is recorded and relayed instead, so
  # one app's use of an unmodelled Metal corner costs an inexact frame, not the VM. The census
  # (census-<pid>.json) lists every kind met. REIMS_VGPU_CENSUS_DIR= (empty) restores deaths.
  export REIMS_VGPU_CENSUS_DIR=${REIMS_VGPU_CENSUS_DIR-$PWD/runs/census}
  if [ -n "$REIMS_VGPU_CENSUS_DIR" ]; then mkdir -p "$REIMS_VGPU_CENSUS_DIR"; else unset REIMS_VGPU_CENSUS_DIR; fi
fi
# 16 KiB target pages (iOS's granule) plus a page-count range-flush check in cputlb.c: together
# they halve the time spent refilling the softmmu TLB (HANDOFF.md, "16 KiB target pages").
# VPHONE_TARGET_PAGE_BITS=12 / VPHONE_TLB_RANGE_PAGES=0 restore QEMU's defaults.
export VPHONE_TARGET_PAGE_BITS=${VPHONE_TARGET_PAGE_BITS:-14}
export VPHONE_TLB_RANGE_PAGES=${VPHONE_TLB_RANGE_PAGES:-1}
# Direct branches to another page chain through a TLB-checked link instead of a TB lookup
# (qemu target/arm/tcg/translate-a64.c gen_goto_tb_checked). VPHONE_XPAGE_LINKS=0 disables.
export VPHONE_XPAGE_LINKS=${VPHONE_XPAGE_LINKS:-1}
# At each call, load the return address's TB jump cache entry ahead of the return's lookup
# (qemu translate-a64.c vphone_gen_prefetch_ret): 2 inline, 1 through a helper, 0 (default) off.
# It lowers QEMU's share of vCPU time but makes every block longer: apps open about 2% faster without.
export VPHONE_RET_PREFETCH=${VPHONE_RET_PREFETCH:-0}
# Blocks that go on past a forward branch (qemu target/arm/tcg, VPHONE_LONG_TB): 3 all kinds,
# 0 (default) off: apps did not open faster with them here.
export VPHONE_LONG_TB=${VPHONE_LONG_TB:-0}
# Broadcast TLB flushes (XNU's TLBI ...IS, thousands a second) as a barrier: every vCPU flushes its
# own TLB and the source waits for them, falling back on QEMU's exclusive section (which stops
# every vCPU) only when one is late (qemu accel/tcg/cputlb.c, QEMU_TLB_UNSYNCED). 0 restores the
# exclusive section for every flush. Measured: boot to unlock 189-197 s -> 171-187 s.
export QEMU_TLB_UNSYNCED=${QEMU_TLB_UNSYNCED:-2}
# Touch: iOS accepts the USB touchscreen (hub port 2.1) as the built-in main-screen digitizer only
# when its xHCI root port reports the device non-removable (PORTSC Device Removable, hcd-xhci.c).
# Bit n = xHCI port n; 0x1fe = every port. VPHONE_XHCI_NONREMOVABLE=0 restores QEMU's default.
export VPHONE_XHCI_NONREMOVABLE=${VPHONE_XHCI_NONREMOVABLE:-0x1fe}
args+=(-display none)

# Virtualization.framework's VZVirtioSocketDevice is virtio-vsock. Two datapaths:
#  VSOCK=uds   QEMU's own (virtio-vsock-uds-pci). Host side: a Unix socket $VSOCK_DIR/$CID.sock
#              speaking "CONNECT <port>\n" -> "OK <n>\n" (tools/vphoned.sh, vphoned-update.sh).
#              It asks the guest for credit and never caps it, so any host client can stream.
#  VSOCK=vhost the kernel's vhost-vsock; host side AF_VSOCK (socat VSOCK-CONNECT:$CID:1339).
#              Linux caps a socket's send credit at its own buffer (256 KiB by default) and iOS
#              only sends a credit update once its 512 KiB window is nearly full, so a
#              host-to-guest stream stalls after 256 KiB unless the host socket's
#              SO_VM_SOCKETS_BUFFER_SIZE is >= 512 KiB (vphoned-update.sh sets it).
#              It also drops every packet over 64 KiB that iOS sends and never returns its
#              buffer: large replies lose bytes, and after enough of them vsock is dead.
# Default: auto, uds when this QEMU has the device (v0.9 on), else vhost.
CID=${CID:-3}
export SO_VM_SOCKETS_BUFFER_SIZE=${SO_VM_SOCKETS_BUFFER_SIZE:-524288}
VSOCK=${VSOCK:-auto}
VSOCK_DIR=${VSOCK_DIR:-/tmp/vphone-vsock}
if [ "$VSOCK" = auto ]; then
  case $("$QEMU" -device help 2>/dev/null || true) in
    *'"virtio-vsock-uds-pci"'*) VSOCK=uds ;;
    *) VSOCK=vhost ;;
  esac
fi
if [ "$CID" != 0 ]; then
  if [ "$VSOCK" = uds ]; then
    mkdir -p "$VSOCK_DIR"
    args+=(-device "virtio-vsock-uds-pci,guest-cid=$CID,uds-path=$VSOCK_DIR/$CID.sock")
  else
    rm -f "$VSOCK_DIR/$CID.sock"  # tools prefer the socket when it exists
    args+=(-device "vhost-vsock-pci,guest-cid=$CID")
  fi
fi

# The window's button bar (Home, Lock, volume, screenshot, and Fold on an iPhone Duo) and, on a
# foldable guest, its rotation: tools/window/vphone-window.py talks to the window over its control
# socket and to vphoned over vsock, and ends with QEMU. TOOLBAR=0 leaves the window bare.
if [ "${GFX:-0}" = 1 ] && [ "${WINDOW:-0}" = 1 ] && [ "${TOOLBAR:-1}" = 1 ] && [ "$CID" != 0 ]; then
  export REIMS_VGPU_WINDOW_CONTROL=${REIMS_VGPU_WINDOW_CONTROL:-${XDG_RUNTIME_DIR:-/tmp}/vphone-window-$CID.sock}
  python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tools/window/vphone-window.py" \
    "$REIMS_VGPU_WINDOW_CONTROL" --cid "$CID" --config "$VM/config.plist" &
fi

[ -n "${LOG:-}" ] && args+=(-D "$LOG")
[ -n "${DFLAGS:-}" ] && args+=(-d "$DFLAGS")
[ -n "${TRACE:-}" ] && args+=(-trace "$TRACE")
# A stored kernel panic goes to $VM/panic-DATE.txt; without this iOS reports it at every boot.
# (A phone resumed from a saved state gets its nvram.bin as it was.)
case " $* " in *" -incoming "*) resuming=1 ;; *) resuming= ;; esac
if [ -z "$resuming" ] && [ -w "$VM/nvram.bin" ] && command -v python3 >/dev/null 2>&1; then
  python3 "$(dirname "${BASH_SOURCE[0]}")/tools/panic-record.py" "$VM" || true
fi

# A control socket for 'vphone trace' and 'vphone debug kernel', unless the caller has its own
# ($$ becomes QEMU's pid; QEMU removes the socket when it ends).
case " $* " in
  *" -qmp "*) ;;
  *) args+=(-qmp "unix:${XDG_RUNTIME_DIR:-/tmp}/vphone-$$.qmp,server=on,wait=off") ;;
esac
[ -n "${GDB:-}" ] && args+=(-gdb "tcp:127.0.0.1:$GDB" -S)

detect_vcache_cpus() {
  local dir raw val kb min_kb="" max_kb=0 list
  local -A seen_max=()
  local max_lists=()
  for dir in /sys/devices/system/cpu/cpu[0-9]*/cache/index3; do
    if [ ! -r "$dir/size" ] || [ ! -r "$dir/shared_cpu_list" ]; then
      continue
    fi
    read -r raw < "$dir/size" || continue
    case "$raw" in
      *K) val=${raw%K}; [[ "$val" =~ ^[0-9]+$ ]] || continue; kb=$val ;;
      *M) val=${raw%M}; [[ "$val" =~ ^[0-9]+$ ]] || continue; kb=$((val * 1024)) ;;
      *G) val=${raw%G}; [[ "$val" =~ ^[0-9]+$ ]] || continue; kb=$((val * 1024 * 1024)) ;;
      *)  [[ "$raw" =~ ^[0-9]+$ ]] || continue; kb=$((raw / 1024)) ;;
    esac
    read -r list < "$dir/shared_cpu_list" || continue
    [ -n "$list" ] || continue
    if [ -z "$min_kb" ] || [ "$kb" -lt "$min_kb" ]; then min_kb=$kb; fi
    if [ "$kb" -gt "$max_kb" ]; then
      max_kb=$kb
      seen_max=()
      max_lists=()
    fi
    if [ "$kb" -eq "$max_kb" ] && [ -z "${seen_max[$list]+x}" ]; then
      seen_max[$list]=1
      max_lists+=("$list")
    fi
  done
  if [ -n "$min_kb" ] && [ "$max_kb" -gt "$min_kb" ] && [ ${#max_lists[@]} -gt 0 ]; then
    local IFS=,
    printf '%s\n' "${max_lists[*]}"
  fi
}

# Hybrid Intel hosts (P-cores vs E-cores) and asymmetric AMD 3D V-Cache hosts (e.g. Ryzen 9
# 9950X3D: 96 MiB L3 CCD 0-7,16-23 vs 32 MiB L3 CCD 8-15,24-31): keep QEMU on the fast/large-L3
# cores where TCG translated blocks stay hot. VPHONE_CPUS= (empty) leaves placement to the
# scheduler; any taskset list overrides.
if [ -z "${VPHONE_CPUS+x}" ]; then
  if [ -r /sys/devices/cpu_core/cpus ]; then
    VPHONE_CPUS=$(cat /sys/devices/cpu_core/cpus)
  else
    VPHONE_CPUS=$(detect_vcache_cpus)
  fi
fi
if [ -n "${VPHONE_CPUS:-}" ]; then
  if command -v taskset >/dev/null 2>&1 && taskset -c "$VPHONE_CPUS" true >/dev/null 2>&1; then
    exec taskset -c "$VPHONE_CPUS" "$QEMU" -M "$machine" "${args[@]}" "$@"
  fi
  echo "run-vphone.sh: warning: cannot pin to VPHONE_CPUS=$VPHONE_CPUS, running unpinned" >&2
fi
exec "$QEMU" -M "$machine" "${args[@]}" "$@"
