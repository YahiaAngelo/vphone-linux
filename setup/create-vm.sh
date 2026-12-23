#!/usr/bin/env bash
# vphone-setup, step 2: pick a device and iOS version and create the VM.
#
#   ./create-vm.sh                                 # interactive menus
#   ./create-vm.sh --device "iPhone17,3" --ios 26.6.2
#   ./create-vm.sh --list                          # devices + tested pairings
#   ./create-vm.sh --trim ...                      # also turn off ~137 background daemons (see below)
#   ./create-vm.sh --dry-run --device ... --ios ... # print the pipeline, run nothing
#
# DISK_GIB sizes a newly created Disk.img in GiB (default 64, range 1..2048);
# an existing VM keeps its current disk size.
#
# The pipeline is vphone-cli's Linux firmware flow (docs/SETUP.md §5) with one
# state file per VM, so a re-run resumes after an interrupted step. QEMU is
# only ever STARTED here (the last step, once); this script never stops a VM.
set -Eeuo pipefail
# shellcheck disable=SC1091  # this checkout's own lib/common.sh, resolved at run time
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/common.sh"

# Timeouts (seconds) and helper readiness are configurable by vphone-linux callers. The defaults
# leave room for slow hosts (WSL, software rendering): the first-boot data migration has taken over
# 2 h there (#17), so it has no limit unless VPHONE_MIGRATION_TIMEOUT sets one (0 = none).
VPHONE_CREATOR_USB_READY=${VPHONE_CREATOR_USB_READY:-0}
# How the host reaches the guest's USB device during the restore and the SSH ramdisk (tools/dfu-up.sh):
# usbip (the default: USB/IP + vhci, the 32 KiB usbmuxd, root) or socket (vphone-cli's own USB
# sockets in the VM bundle, served by .build/vphone-usbsock: no root, vhci or system usbmuxd).
VPHONE_USB_TRANSPORT=${VPHONE_USB_TRANSPORT:-usbip}
case $VPHONE_USB_TRANSPORT in
  usbip|socket) export VPHONE_USB_TRANSPORT ;;
  *) die "VPHONE_USB_TRANSPORT must be usbip or socket, not $VPHONE_USB_TRANSPORT" ;;
esac
VPHONE_FIRST_BOOT_TIMEOUT=${VPHONE_FIRST_BOOT_TIMEOUT:-1800}
VPHONE_SHUTDOWN_TIMEOUT=${VPHONE_SHUTDOWN_TIMEOUT:-600}
VPHONE_MIGRATION_TIMEOUT=${VPHONE_MIGRATION_TIMEOUT:-0}

DEVICE=${DEVICE:-} IOS=${IOS:-} CLOUDOS_PICK=${CLOUDOS_PICK:-}
SCALE=${SCALE:-1} NAME=${NAME:-} DRY=0 LIST=0 CID=${CID:-3} TRIM=${TRIM:-0}
while [ $# -gt 0 ]; do
  case $1 in
    --device)  DEVICE=$2; shift ;;
    --ios)     IOS=$2; shift ;;
    --cloudos) CLOUDOS_PICK=$2; shift ;;
    --name)    NAME=$2; shift ;;
    --scale)   SCALE=$2; shift ;;   # display scale: 1 (default; 2 on iOS 27) | 2 | 3
    --cid)     CID=$2; shift ;;     # the VM's vsock CID (default 3; another VM may hold it)
    --dry-run) DRY=1 ;;
    --trim)    TRIM=1 ;;            # vphoned's trimmed service profile (tools/service-profile.py)
    --list)    LIST=1 ;;
    -y)        export VSETUP_ASSUME_YES=1 ;;
    *) die "unknown option: $1" ;;
  esac; shift
done

J="$VSETUP_ROOT/lib/json_query.py"

if [ "$LIST" = 1 ]; then
  echo "Available devices (tested pairings, from vphone-cli's compatibility list):"
  while IFS=$'\t' read -r id nm; do
    printf '  %-20s %s\n' "$id" "$nm"
    while IFS=$'\t' read -r v b c pr flags; do
      printf '      iOS %-10s build %-9s cloudOS %-14s preset %-12s %s\n' \
        "$v" "$b" "$c" "$pr" "$flags"
    done < <(python3 "$J" choices "$id")
  done < <(python3 "$J" devices)
  exit 0
fi

# Fail before the menus, downloads or VM directory creation. Exporting the
# canonical value also makes the inheritance to make-bundle.py explicit.
DISK_GIB=$(python3 "$VSETUP_ROOT/lib/disk_size.py") || exit 1
export DISK_GIB

check_first_boot_caller() {
  local check=${VPHONE_FIRST_BOOT_CHECK:-}
  [ -n "$check" ] || return 0
  [[ $check = /* && -f $check && -x $check ]] ||
    die "VPHONE_FIRST_BOOT_CHECK must name an absolute executable regular file"
}
check_first_boot_caller

# ------------------------------------------------------------- pick device --
device_menu() {
  local i choice
  mapfile -t devs < <(python3 "$J" devices)
  echo >&2; echo "Choose the device:" >&2
  for ((i = 0; i < ${#devs[@]}; i++)); do
    printf ' %2d) %s\n' $((i + 1)) "${devs[$i]//$'\t'/' — '}" >&2
  done
  read -rp "Choice: " choice
  [[ $choice =~ ^[0-9]+$ ]] || die "not a number"
  if [ "$choice" -lt 1 ] || [ "$choice" -gt "${#devs[@]}" ]; then die "no such choice"; fi
  printf '%s\n' "${devs[choice - 1]%%	*}"
}
[ -n "$DEVICE" ] || DEVICE=$(device_menu)
python3 "$J" devices | grep -q "^$DEVICE"$'\t' || die "unknown device: $DEVICE"

# ------------------------------------------------------------ pick iOS ver --
choices() { python3 "$J" choices "$DEVICE"; }
ios_menu() {
  local i choice
  mapfile -t opts < <(choices)
  echo >&2; echo "Choose the iOS version for $DEVICE:" >&2
  for ((i = 0; i < ${#opts[@]}; i++)); do
    printf '  %2d) %s\n' $((i + 1)) "${opts[$i]//$'\t'/'  |  '}" >&2
  done
  read -rp "Choice: " choice
  [[ $choice =~ ^[0-9]+$ ]] || die "not a number"
  if [ "$choice" -lt 1 ] || [ "$choice" -gt "${#opts[@]}" ]; then die "no such choice"; fi
  printf '%s\n' "${opts[choice - 1]%%	*}"
}
[ -n "$IOS" ] || IOS=$(ios_menu)

PAIR_JSON=$(python3 "$J" find "$DEVICE" "$IOS") ||
  die "no tested pairing for $DEVICE + $IOS — try --list (source: Lakr233/vphone-cli compatibility.md)"

DEVICE_NAME=$(python3 "$J" devname "$DEVICE")
IFS=$'\t' read -r PAIR_IPSW PAIR_CLOUDOS PAIR_PRESET PAIR_BUILD PAIR_LINUX \
  PAIR_MAC PAIR_MACBUILDER PAIR_NOTE <<< "$PAIR_JSON"
export PAIR_IPSW PAIR_MAC   # both flags render in the menus

if [ "$PAIR_MACBUILDER" = 1 ]; then
  die "$DEVICE $IOS (cloudOS $PAIR_CLOUDOS) is kernel-first iOS 18: the kernelcache mix
     must be linked by a macOS kmutil (VPHONE_KMUTIL_SSH) before Linux can boot it.
     Run that step on a macOS host per vphone-cli's create-and-run.md."
fi
if [ "$PAIR_LINUX" = 0 ] && [ "$DRY" = 0 ]; then
  warn "This pairing is macOS-tested but NOT yet verified on Linux: it is under test."
  warn "The Linux-verified pairings are the TESTED-ON-LINUX ones in --list."
  warn "Expect a first run to need manual attention (extra patches, CPU/RAM, restore retries)."
  confirm "Continue anyway?" || { echo "aborted."; exit 1; }
fi
[ -n "$CLOUDOS_PICK" ] && PAIR_CLOUDOS=$CLOUDOS_PICK

# ------------------------------------------------------------ the pipeline --
NAME=${NAME:-vphone-${DEVICE//,/-}-${IOS//./}}
VM=$VSETUP_DEVICES/$NAME
STATE=$VM/.create-state
[ "$DRY" = 1 ] || { mkdir -p "$VM"; printf '%s\n' "$CID" > "$VM/cid"; }   # for start-vm.sh

# iOS 27 does not go below 2x (docs/ADVANCED.md "Display scale").
case $IOS in
  27.*) if [ "$SCALE" = 1 ]; then warn "iOS 27 does not go below 2x: using --scale 2"; SCALE=2; fi ;;
esac

reprepare_dry_run=0
done_step() {
  if [ "$1" = prepare ] && [ "$reprepare_dry_run" = 1 ]; then return 1; fi
  # The images can be others than those an earlier run fetched, or gone: until prepare has used them, look again.
  if [ "$1" = firmware ] && ! grep -qxs prepare "$STATE" &&
     { [ ! -s "$IOS_LOCAL" ] || { [ -n "$CLOUDOS_LOCAL" ] && [ ! -s "$CLOUDOS_LOCAL" ]; }; }; then return 1; fi
  grep -qxs "$1" "$STATE"
}
# Run a command, or only print it in a dry run.
dry() {
  if [ "$DRY" = 1 ]; then printf '   \033[2m[dry-run]\033[0m %s\n' "$*"
  else printf '\033[2m+ %s\033[0m\n' "$*" >&2; "$@"; fi
}
mark() { [ "$DRY" = 1 ] || printf '%s\n' "$1" >> "$STATE"; }
# step KEY FUNCTION: run FUNCTION unless KEY is recorded, then record KEY. Not run as an `if`
# condition, so `set -e` stays in force inside FUNCTION: a failing command ends the run before
# the step is recorded, and the ERR trap names the step to resume from.
CURRENT_STEP=
trap '[ -n "$CURRENT_STEP" ] && printf "\033[1;31mERROR\033[0m step %s failed (fix it, then re-run to resume)\n" "$CURRENT_STEP" >&2' ERR
step() {
  local key=$1; shift
  if done_step "$key"; then log "  • $key  (already done)"; return 0; fi
  log "▶ $key"
  CURRENT_STEP=$key
  "$@"
  CURRENT_STEP=
  mark "$key"
}

log "Device:  $DEVICE ($DEVICE_NAME)"
log "iOS:     $IOS (build $PAIR_BUILD)   cloudOS: $PAIR_CLOUDOS   preset: $PAIR_PRESET"
[ -n "${PAIR_NOTE:-}" ] && log "Note:    $PAIR_NOTE"
log "VM:      $VM   (scale ${SCALE}x, vsock CID $CID)"
[ "$DRY" = 1 ] && log "DRY RUN: nothing below executes."

cli_products=$VSETUP_SRC/linux-create/.build/out/out/Products
cli_arch=$(uname -m)
export VC=$cli_products/Release-linux-$cli_arch/vphone-cli
if [ ! -x "$VC" ] && [ -x "$cli_products/Debug-linux-$cli_arch/vphone-cli" ]; then
  VC=$cli_products/Debug-linux-$cli_arch/vphone-cli
  warn "Release vphone-cli is not built. This invocation is using the existing Debug product: $VC"
fi
QEMU_RUN=$VSETUP_SRC/run-vphone.sh
T=$VSETUP_SRC/tools
ECID=$(cat "$VM/ecid" 2>/dev/null || true)
CACHE=$VSETUP_CACHE

check_sshrd_bootstrap() {
  SSHRD_BOOTSTRAP_MODE=$("$T/sshramdisk-bootstrap/build.sh" --mode)
  if [ "$SSHRD_BOOTSTRAP_MODE" = prebuilt ]; then
    python3 "$T/sshramdisk-bootstrap/check.py" "$VPHONE_SSHRD_BOOTSTRAP"
  elif [ "$SSHRD_BOOTSTRAP_MODE" = source ]; then
    "$T/sshramdisk-bootstrap/build.sh" --check
  elif [ "${VPHONE_ECID+x}" = x ]; then
    die "VPHONE_ECID requires VPHONE_SSHRD_BOOTSTRAP or VPHONE_SSHRD_BOOTSTRAP_BUILD=1 during VM creation"
  fi
}

do_sanity() {
  if [ "$DRY" = 1 ]; then
    log "   (dry-run: binaries appear when ./setup.sh has run — skipping checks)"; return 0
  fi
  local one missing=0
  for one in "$VC" "$QEMU_RUN"; do
    [ -e "$one" ] || { warn "missing: $one — run ./setup.sh first"; missing=1; }
  done
  for one in "$VSETUP_SRC/OpenAVB/OpenAVB.bin" "$VSETUP_SRC/OpenSEP/OpenSEP.bin"; do
    [ -e "$one" ] || {
      warn "missing: $one — run ./setup.sh release to download the VPhone ROM bundle"
      missing=1
    }
  done
  [ "$missing" = 0 ] || return 1
  # Check before downloading firmware or restoring a VM, rather than at CFW.
  check_sshrd_bootstrap
  # The VM grows to 20-25 GB, firmware takes ~11 GB in the cache, and the restore tree
  # needs ~15 GB more while the VM is made: about 60 GB in all.
  check_vm_disk_space
}

do_bundle() {
  if [ "$DRY" = 0 ] && [ -e "$VM/Disk.img" ]; then
    local file
    for file in config.plist ecid nvram.bin SEPStorage OpenAVB.bin OpenSEP.bin gfx-res gfx-res.3x; do
      [ -s "$VM/$file" ] || die "existing Disk.img has an incomplete VM bundle ($file missing); preserve and inspect $VM"
    done
    ECID=$(cat "$VM/ecid")
    log "  keeping the existing VM bundle and disk: $VM"
    return 0
  fi
  if [ "$DRY" = 0 ]; then
    local file
    for file in config.plist ecid nvram.bin SEPStorage; do
      [ ! -e "$VM/$file" ] || die "refusing to replace the partial VM bundle: $VM/$file"
    done
  fi
  log "  creating a sparse ${DISK_GIB} GiB Disk.img (DISK_GIB; existing disks keep their size)"
  dry python3 "$VSETUP_ROOT/lib/make-bundle.py" "$VM" "$DEVICE" "$SCALE"
  dry cp "$VSETUP_SRC/OpenAVB/OpenAVB.bin" "$VM/OpenAVB.bin"
  dry cp "$VSETUP_SRC/OpenSEP/OpenSEP.bin" "$VM/OpenSEP.bin"
  ECID=$(cat "$VM/ecid" 2>/dev/null || true)
}

# Bind only the explicitly selected ECID-aware bootstrap. Stock staging retains
# its legacy serial and does not gain a Darwin SDK dependency.
bind_vm_ecid() {
  [ "$DRY" = 1 ] && return 0
  [ -s "$VM/ecid" ] || die "missing ECID in VM bundle: $VM/ecid"
  ECID=$(cat "$VM/ecid")
  local selected requested
  selected=${ECID,,}
  selected=${selected#0x}
  [[ "$selected" =~ ^[[:xdigit:]]{1,16}$ ]] || die "invalid ECID in VM bundle: $ECID"
  while [[ ${#selected} -gt 1 && ${selected:0:1} == 0 ]]; do selected=${selected:1}; done
  [ "$selected" != 0 ] || die "zero ECID in VM bundle: $VM/ecid"
  if [ "${VPHONE_ECID+x}" = x ]; then
    requested=${VPHONE_ECID,,}
    requested=${requested#0x}
    [[ "$requested" =~ ^[[:xdigit:]]{1,16}$ ]] || die "VPHONE_ECID must be 1-16 hexadecimal digits, optionally prefixed with 0x"
    while [[ ${#requested} -gt 1 && ${requested:0:1} == 0 ]]; do requested=${requested:1}; done
    [ "$requested" = "$selected" ] || die "VPHONE_ECID does not match the selected VM bundle"
  fi
  # A resumed run can have recorded sanity checks from a different bootstrap mode.
  check_sshrd_bootstrap
  if [ "$SSHRD_BOOTSTRAP_MODE" != stock ]; then
    export VPHONE_ECID=$ECID
  fi
}

# The firmware the pairing names: the iOS restore and the cloudOS image, resolved by
# vphone-cli's fw catalog (IPSW_URL=/CLOUDOS_IPSW_URL= override it). Files land in
# $VSETUP_CACHE and are reused. Resolved on every run (prepare needs the paths); a download
# happens only for a file that is not there yet.
resolve_firmware() {
  IOS_LOCAL='' CLOUDOS_LOCAL='' IOS_SIZE='' CLOUD_SIZE=''
  local ios_file='' ios_url='' cloud_file='' cloud_url='' resolved
  if [ -n "${IPSW_URL:-}" ]; then
    ios_url=$IPSW_URL ios_file=$(basename "$IPSW_URL")
  elif [ -x "$VC" ]; then
    resolved=$(python3 "$VSETUP_ROOT/lib/get-firmware.py" "$VC" "$DEVICE" "$IOS" "$PAIR_CLOUDOS") ||
      die "fw catalog has no pairing for $DEVICE $IOS — pass IPSW_URL= and CLOUDOS_IPSW_URL="
    IFS=$'\t' read -r ios_file ios_url IOS_SIZE <<< "$(printf '%s\n' "$resolved" | sed -n 1p)"
    IFS=$'\t' read -r cloud_file cloud_url CLOUD_SIZE <<< "$(printf '%s\n' "$resolved" | sed -n 2p)"
  else
    log "  (vphone-cli not built: firmware resolution skipped)"
    ios_file=$PAIR_IPSW
  fi
  if [ -n "${CLOUDOS_IPSW_URL:-}" ]; then
    cloud_url=$CLOUDOS_IPSW_URL cloud_file=$(basename "$CLOUDOS_IPSW_URL")
  fi
  IOS_LOCAL=${IPSW_PATH:-$CACHE/$ios_file}
  CLOUDOS_LOCAL=${cloud_file:+$CACHE/$cloud_file}
  IOS_URL=$ios_url CLOUD_URL=$cloud_url
}
resolve_firmware

# The size the server reports for URL $1 (empty when it reports none).
remote_size() {
  curl -sIL --retry 3 "$1" 2>/dev/null | tr -d '\r' |
    awk 'tolower($1) == "content-length:" { n = $2 } END { if (n > 0) print n }'
}
# Download URL $1 to $2 unless $2 is complete. The download goes to $2.part and resumes there
# after an interruption (curl -C -); a file is complete when its size is $3 (where the pairing
# knows it) or the server's, and only a complete one is renamed to $2. A short $2 left by an
# older run is resumed the same way.
fetch() {
  local url=$1 out=$2 want=${3:-} have
  [ -n "$want" ] || want=$(remote_size "$url")
  if [ -f "$out" ] && [ -s "$out" ]; then
    have=$(stat -Lc %s -- "$out")
    if [ -z "$want" ] || [ "$have" = "$want" ]; then return 0; fi
    if [ -L "$out" ]; then
      warn "  $(basename "$out") links to a file of $have bytes ($want expected): fetching a replacement"
    elif [ "$have" -lt "$want" ]; then
      warn "  $(basename "$out") is incomplete ($have of $want bytes): resuming it"
      mv -fT -- "$out" "$out.part"
    else
      warn "  $(basename "$out") is larger than the server's ($have > $want bytes): downloading it again"
      rm -f "$out"
    fi
  fi
  # Older runs could leave a symlink here. Never let curl resume into its target.
  if [ -L "$out.part" ]; then rm -- "$out.part"; fi
  log "  downloading $(basename "$out")${want:+ ($((want / 1048576)) MiB)}"
  until curl -L --fail --retry 5 --retry-all-errors -C - -o "$out.part" "$url"; do
    # 416: the part is already whole (or larger than the file); anything else: try again.
    [ -n "$want" ] && [ "$(stat -c %s "$out.part" 2>/dev/null || echo 0)" -ge "$want" ] && break
    warn "  the download stopped; resuming in 10 s (Ctrl+C stops; a re-run resumes too)"
    sleep 10
  done
  have=$(stat -c %s "$out.part")
  if [ -n "$want" ] && [ "$have" != "$want" ]; then
    die "$(basename "$out"): $have bytes downloaded, $want expected; delete $out.part and re-run"
  fi
  mv -fT -- "$out.part" "$out"
}
do_firmware() {
  [ "$DRY" = 1 ] || mkdir -p "$CACHE"
  if [ -n "$CLOUD_URL" ]; then
    dry fetch "$CLOUD_URL" "$CLOUDOS_LOCAL" "$CLOUD_SIZE"
  fi
  if [ -n "$IOS_URL" ]; then
    dry fetch "$IOS_URL" "$IOS_LOCAL" "$IOS_SIZE"
  fi
  log "  firmware: $IOS_LOCAL + ${CLOUDOS_LOCAL:-cloudOS $PAIR_CLOUDOS}"
}

# The GPU driver's cryptex keys are not public (Apple answers 403 for the 23E5207q), so it
# comes from a stock cloudOS restore. Look in the usual places; GPU_DRIVER_BUNDLE= wins.
find_gpu_bundle() {
  local cand
  for cand in "${GPU_DRIVER_BUNDLE:-}" "$VSETUP_RELEASE/AppleParavirtGPUMetalIOGPUFamily.bundle" \
              "$CACHE/AppleParavirtGPUMetalIOGPUFamily.bundle"; do
    [ -n "$cand" ] && [ -d "$cand" ] && { printf '%s\n' "$cand"; return 0; }
  done
  return 1
}

# Extract the GPU driver once (shared by every VM): tools/gpu-driver-from-cloudos.sh restores
# the stock cloudOS just downloaded into a temporary VM (~20-30 min) and keeps only the driver,
# in $VSETUP_RELEASE. It needs the same USB helpers as the restore below.
do_gpu_driver() {
  if find_gpu_bundle >/dev/null; then log "  GPU driver: $(find_gpu_bundle)"; return 0; fi
  [ "$DRY" = 1 ] || [ -s "$CLOUDOS_LOCAL" ] ||
    die "the cloudOS IPSW is missing ($CLOUDOS_LOCAL); pass CLOUDOS_IPSW_URL= or GPU_DRIVER_BUNDLE="
  log "  Extracting the GPU driver from a stock cloudOS restore (once; about 20-30 minutes)"
  usb_helpers
  dry env VC="$VC" "$T/gpu-driver-from-cloudos.sh" "$CLOUDOS_LOCAL" "$VSETUP_RELEASE"
}

do_prepare() {
  local gpu_bundle
  gpu_bundle=$(find_gpu_bundle) || gpu_bundle=${GPU_DRIVER_BUNDLE:-$VSETUP_RELEASE/AppleParavirtGPUMetalIOGPUFamily.bundle}
  [ "$DRY" = 1 ] || [ -d "$gpu_bundle" ] || die "GPU driver bundle not found. Re-run ./setup/create-vm.sh (its gpu-driver step extracts it), or
     • copy one to $VSETUP_RELEASE/AppleParavirtGPUMetalIOGPUFamily.bundle,
     • or set GPU_DRIVER_BUNDLE=/path/to/AppleParavirtGPUMetalIOGPUFamily.bundle"
  # Keep partial work for inspection before preparing a fresh tree from the IPSWs.
  local tree backup incomplete=$VM/.firmware-incomplete
  for tree in "$VM"/*_Restore "$VM/FirmwareOriginals" \
              "$VM"/*_Restore.incomplete-* "$VM"/FirmwareOriginals.incomplete-*; do
    [ -e "$tree" ] || continue
    [ -d "$incomplete" ] || dry mkdir -p "$incomplete"
    backup=$incomplete/${tree##*/}.$(date -u +%Y%m%dT%H%M%S%N)-$$
    while [ -e "$backup" ]; do backup=$backup-1; done
    log "  preserving the unfinished $(basename "$tree") at $backup"
    dry mv -- "$tree" "$backup"
  done
  dry "$VC" fw prepare -l "$VSETUP_DEVICES" "$NAME" \
      -i "${IPSW_URL:-$IOS_LOCAL}" -c "${CLOUDOS_LOCAL:-$PAIR_CLOUDOS}" \
      --gpu-driver-bundle "$gpu_bundle"
  [ "$DRY" = 1 ] || rm -f "$VM/.patch-started"
}

do_patch() {
  # iOS 27 pairings need the seal patcher, which mounts the restore ramdisk read-write through
  # linux-apfs-rw (root). A 26.x pairing patches as the user. (The restore TXM's pre-check for
  # the SSH ramdisk is not this step: restore-tree-mode.sh ssh applies it in the cfw step.)
  case $IOS in
    27.*)
      # This checkout's patched module (./setup.sh build), not a distro apfs that refuses iOS 27.
      if [ "$DRY" = 1 ] || ! grep -q '^apfs ' /proc/modules; then
        dry sudo insmod "$VSETUP_SRC/.build/linux-apfs-rw/apfs.ko"
      fi
      dry sudo "$VC" fw patch -l "$VSETUP_DEVICES" "$NAME" ;;
    *)
      dry "$VC" fw patch -l "$VSETUP_DEVICES" "$NAME" ;;
  esac
}

# The restore's root helpers: the 32 KiB usbmuxd (stops the system one) and the USB/IP attach
# loop, which runs until the host reboots; started once, in the background, its pid kept in
# /run so a re-run does not start a second one.
AUTOATTACH_PID=/run/vphone-usbip-autoattach.pid
usb_helpers() {
  if [ "${VPHONE_USB_TRANSPORT:-usbip}" = socket ]; then
    # tools/dfu-up.sh starts vphone-usbsock with each DFU VM; vphone-cli finds its sockets.
    if [ "$DRY" = 1 ] || [ ! -x "$VSETUP_SRC/.build/vphone-usbsock" ]; then
      dry "$T/build-usbsock.sh"
    fi
    log "  USB through vphone-cli's sockets (VPHONE_USB_TRANSPORT=socket): no USB/IP or usbmuxd needed"
    return 0
  fi
  if [ "$VPHONE_CREATOR_USB_READY" = 1 ]; then
    case ${USBMUXD_SOCKET_ADDRESS:-} in
      UNIX:/*) ;;
      *) die "VPHONE_CREATOR_USB_READY requires USBMUXD_SOCKET_ADDRESS=UNIX:/absolute/path" ;;
    esac
    [ "$DRY" = 1 ] || [ -S "${USBMUXD_SOCKET_ADDRESS#UNIX:}" ] ||
      die "the private usbmuxd socket is missing: ${USBMUXD_SOCKET_ADDRESS#UNIX:}"
    log "  using the creator's private usbmuxd and USB/IP helpers"
    return 0
  fi
  # `sudo true`, not `sudo -v`: -v asks for a password unless every sudoers entry is NOPASSWD
  # (verifypw=all), so a NOPASSWD rule next to the usual wheel one would still prompt.
  dry sudo true
  if [ "$DRY" = 0 ] && ! sudo modprobe vhci-hcd; then
    die "USB/IP requires vhci-hcd for kernel $(uname -r); install its matching modules or boot a kernel with CONFIG_USBIP_VHCI_HCD enabled"
  fi
  dry sudo "$T/usbmuxd-32k.sh"
  if [ "$DRY" = 0 ] && sudo test -s "$AUTOATTACH_PID" &&
     sudo test -d "/proc/$(sudo cat "$AUTOATTACH_PID")"; then
    log "  (the USB/IP attach loop is already running)"
  else
    dry sudo sh -c "nohup '$T/usbip-autoattach.sh' > /tmp/vphone-usbip-autoattach.log 2>&1 & echo \$! > $AUTOATTACH_PID"
  fi
}

# VPHONE_USB_TRANSPORT=socket: recovery-probe takes no VM directory, so its libirecovery is
# pointed at the VM's VPUS socket (restore finds the VM's sockets by itself too).
socket_env() {
  [ "${VPHONE_USB_TRANSPORT:-usbip}" = socket ] || return 0
  export VPHONE_USB_SOCKET=$VM/vphone-usb.sock
}

do_restore() {
  usb_helpers
  dry "$T/dfu-stop.sh" "$VM"     # a QEMU left by an earlier, failed attempt
  # An earlier attempt that failed part way left an APFS container on Disk.img (this restore's
  # newfs_apfs then fails: "Resource busy"), firmware in nvram.bin and keys in SEPStorage: restore
  # onto blank ones, as make-bundle.py made them. Nothing on them is kept until this step is done.
  local f size
  [ "$DRY" = 1 ] || for f in Disk.img nvram.bin SEPStorage; do
    size=$(stat -c %s "$VM/$f")
    truncate -s 0 "$VM/$f" && truncate -s "$size" "$VM/$f"
  done
  dry "$T/dfu-up.sh" "$VM" "$VM/.runs-dfu"
  socket_env
  dry "$VC" recovery-probe --ecid "$ECID" --timeout 180 || { "$T/dfu-diagnose.sh" "$VM/.runs-dfu"; return 1; }
  # restore-wait.sh: the tool can wait forever for the device to come back after a finished
  # restore (issue #19); the log is $VM/.runs-dfu/restore.log.
  dry env VPHONE_RESTORE_TIMEOUT_SCALE=10 SHOW=1 "$T/restore-wait.sh" "$VM/.runs-dfu/restore.log" \
    "$VC" restore -l "$VSETUP_DEVICES" "$NAME" --ecid "$ECID" -v
  dry "$T/dfu-stop.sh" "$VM"     # this VM's QEMU only, matched by its Disk.img
}

# In the SSH ramdisk: mount xART, and where an earlier install renamed the gigalocker to AA.gl,
# give it back the name the ramdisk's seputil asks for (it reads it from its own refusal);
# without it mount_filesystems panics the guest. A fresh restore has no gigalocker yet: nothing
# to do, seputil makes it. The single quotes are the point: this runs in the guest.
# shellcheck disable=SC2016
GIGALOCKER_SH='x=; for n in 1 2 3 4 5 6 7; do t=$(/System/Library/Filesystems/apfs.fs/apfs.util -p /dev/disk1s$n 2>/dev/null); [ "$t" = xART ] && x=/dev/disk1s$n; done
[ -n "$x" ] || x=/dev/disk1s3
/sbin/mount_apfs "$x" /mnt7 2>/dev/null
if [ -f /mnt7/AA.gl ]; then
  out=$(/usr/libexec/seputil --gigalocker-init /mnt7 2>&1)
  case $out in *"doesn'"'"'t exist"*) want=${out#*Gigalocker file (}; want=${want%%)*}; mv /mnt7/AA.gl "$want" && echo "gigalocker: AA.gl -> $want";; esac
fi
true'

# What the SSH ramdisk wait sees: the guest's USB device on the host, usbmuxd's view, and ssh's
# last error.
sshrd_status() {
  local apple mux
  mux=$(timeout 10 python3 "$T/usbmux-connect.py" list 2>&1 | sed 's/^/      /' || true)
  if [ "${VPHONE_USB_TRANSPORT:-usbip}" = socket ]; then
    warn "SSH ramdisk not answering yet."
    printf '   usbmuxd devices from %s (05ac:12a8 = the booted ramdisk):\n%s\n' "$USBMUXD_SOCKET" \
      "${mux:-      (none: see $VM/.runs-sshrd/usbsock.log)}" >&2
  else
    apple=$(lsusb 2>/dev/null | grep -i ' 05ac:' | sed 's/^/      /' || true)
    warn "SSH ramdisk not answering yet. Apple USB devices on the host:"
    printf '%s\n' "${apple:-      (none: the USB/IP attach loop has not attached the guest; see /tmp/vphone-usbip-autoattach.log)}" >&2
    printf '   usbmuxd devices (05ac:12a8 = the booted ramdisk):\n%s\n' "${mux:-      (none: see /tmp/usbmuxd-32k.log)}" >&2
  fi
  printf '   ssh: %s\n' "$(grep -v -E '^Warning: Permanently added' "$1" | tail -2 | tr '\n' ' ')" >&2
  printf '   guest serial: %s\n' "$(tail -1 "$VM/.runs-sshrd/serial.log" 2>/dev/null | cut -c1-160)" >&2
}

do_cfw() {
  local cfw_work_parent=${VPHONE_CFW_WORK_PARENT:-/var/tmp}
  local sudo_usb=()
  usb_helpers
  if [ "${VPHONE_USB_TRANSPORT:-usbip}" = socket ]; then
    # tools/usbmux-connect.py (ssh-ramdisk.sh, cfw install) talks to the VM's own usbmuxd socket.
    # USBMUXD_SOCKET_ADDRESS too, for libusbmuxd (which usbmux-connect.py uses when installed).
    export USBMUXD_SOCKET=$VM/vphone-usbmuxd.sock USBMUXD_SOCKET_ADDRESS=UNIX:$VM/vphone-usbmuxd.sock
    sudo_usb=(env "USBMUXD_SOCKET=$USBMUXD_SOCKET" "USBMUXD_SOCKET_ADDRESS=$USBMUXD_SOCKET_ADDRESS")
  fi
  # The SSH tools the ramdisk gets (dropbear, bash, sftp-server, ...): fetched once, pinned and
  # checksummed (tools/ssh-ramdisk-stage.sh).
  if [ "$DRY" = 1 ] || [ ! -e "$VSETUP_SRC/runs/sshramdisk/ssh-root/usr/local/bin/dropbear" ]; then
    dry "$T/ssh-ramdisk-stage.sh"
  else
    # Upgrade cached staging trees that still advertise SSHRD's generic serial.
    dry "$T/ssh-ramdisk-stage.sh" --bootstrap-only
  fi
  dry bash "$T/ssh-ramdisk-rebuild-signed.sh" "$VSETUP_DEVICES" "$NAME"
  dry "$T/restore-tree-mode.sh" "$VSETUP_DEVICES" "$NAME" ssh
  dry python3 "$T/nvram-autoboot.py" "$VM/nvram.bin" --auto-boot false
  dry "$T/dfu-stop.sh" "$VM"     # a QEMU left by an earlier, failed attempt
  dry "$T/dfu-up.sh" "$VM" "$VM/.runs-sshrd"
  socket_env
  dry "$VC" recovery-probe --ecid "$ECID" --timeout 180 || { "$T/dfu-diagnose.sh" "$VM/.runs-sshrd"; return 1; }
  # --boot-ramdisk ends by waiting for restore mode, which the SSH ramdisk never enters: it runs
  # in the background under a time limit, and the step goes on once SSH answers.
  if [ "$DRY" = 1 ]; then
    dry env VPHONE_RESTORE_TIMEOUT_SCALE=10 VPHONE_RESTORE_BOOT_ARGS_EXTRA=serial=3 \
        "$VC" restore -l "$VSETUP_DEVICES" "$NAME" --ecid "$ECID" --boot-ramdisk -v
  else
    timeout 1800 env VPHONE_RESTORE_TIMEOUT_SCALE=10 VPHONE_RESTORE_BOOT_ARGS_EXTRA=serial=3 \
      "$VC" restore -l "$VSETUP_DEVICES" "$NAME" --ecid "$ECID" --boot-ramdisk -v \
      > "$VM/.runs-sshrd/boot-ramdisk.log" 2>&1 &
    log "  waiting for the SSH ramdisk (log: $VM/.runs-sshrd/boot-ramdisk.log)"
    local tries=0 sshlog=$VM/.runs-sshrd/ssh-wait.log
    until timeout 60 "$T/ssh-ramdisk.sh" id > "$sshlog" 2>&1; do
      tries=$((tries + 1))
      # Every 5 min, say where it is: the ramdisk normally answers within ~10 min.
      if [ $((tries % 10)) = 0 ] || [ "$tries" -ge 60 ]; then sshrd_status "$sshlog"; fi
      [ "$tries" -lt 60 ] || die "the SSH ramdisk did not answer in 30 min (see above and docs/TROUBLESHOOTING.md)"
      sleep 30
    done
  fi
  dry "$T/ssh-ramdisk.sh" "$GIGALOCKER_SH"
  dry timeout 1800 "$T/ssh-ramdisk.sh" '/usr/bin/mount_filesystems; /sbin/mount'
  dry sudo "${sudo_usb[@]}" "$VC" cfw install -l "$VSETUP_DEVICES" "$NAME" --work-parent "$cfw_work_parent" --keep-artifacts
  dry "$T/ssh-ramdisk.sh" 'sync; /sbin/umount /mnt2; /sbin/umount /mnt6; /sbin/umount /mnt1; sync'
  dry "$T/dfu-stop.sh" "$VM"     # the flip below edits Disk.img: no VM may have it open
  dry "$VC" cfw flip-snapshot "$VM/Disk.img"
  dry python3 "$T/nvram-autoboot.py" "$VM/nvram.bin" --auto-boot true
  dry "$T/restore-tree-mode.sh" "$VSETUP_DEVICES" "$NAME" full
  # LLB's half of the scale; the guest device tree's half needs the running guest (first boot).
  dry python3 "$T/display-scale.py" "$VM/nvram.bin" "$([ "$SCALE" = 3 ] && echo 0 || echo "$SCALE")"
}

step sanity   do_sanity
step bundle   do_bundle
bind_vm_ecid
step firmware do_firmware
step gpu-driver do_gpu_driver
# A failed patch leaves the tree part patched: prepare runs again before the next patch.
if ! done_step patch && done_step prepare && [ -e "$VM/.patch-started" ]; then
  log "  an earlier fw patch did not finish: preparing the firmware again first"
  if [ "$DRY" = 1 ]; then
    reprepare_dry_run=1
  else
    grep -vx prepare "$STATE" > "$STATE.new" || true
    mv "$STATE.new" "$STATE"
  fi
fi
step prepare  do_prepare
if ! done_step patch; then
  [ "$DRY" = 1 ] || : > "$VM/.patch-started"
  step patch  do_patch
else
  log "  • patch  (already done)"
fi
[ "$DRY" = 1 ] || rm -f "$VM/.patch-started"
step restore  do_restore
step cfw      do_cfw

# ------------------------------------------------------------- first boot --
# The only place a VM is started: once (twice when the scale needs the guest's device tree
# changed, after vphoned has shut the guest down), in the background, for THIS VM alone.
# vphoned answers slowly while the first boot migrates (30 s and more): long timeouts throughout.
vrpc() { CID=$CID VPHONED_TIMEOUT=${2:-120} timeout "${2:-120}" "$T/vphoned.sh" POST /v1/rpc "$1"; }
vphoned_up() {
  CID=$CID VPHONED_TIMEOUT=120 timeout "${1:-150}" "$T/vphoned.sh" GET /v1/health 2>/dev/null | grep -q '"status":"ok"'
}
# The VM this script started, by the pid it recorded: still this VM's QEMU (it has this VM's
# Disk.img open) after a re-run. One known pid is checked; no process is searched for.
QEMU_PIDFILE=$VM/.qemu.pid
running_vm() {
  local pid
  pid=$(cat "$QEMU_PIDFILE" 2>/dev/null) || return 1
  [ -n "$pid" ] && [ -r "/proc/$pid/cmdline" ] &&
    tr '\0' '\n' < "/proc/$pid/cmdline" | grep -q "file=$VM/Disk.img" &&
    QEMU_PID=$pid
}
boot_vm() {
  local deadline=$((SECONDS + VPHONE_FIRST_BOOT_TIMEOUT)) remaining
  if running_vm; then
    log "  this VM is already running (QEMU pid $QEMU_PID): waiting for vphoned"
  else
    local qmp_socket=${VPHONE_FIRST_BOOT_QMP:-}
    local -a qmp_args=()
    if [ -n "$qmp_socket" ]; then
      qmp_args=(-qmp "unix:$qmp_socket,server=on,wait=off")
    fi
    GFX=${GFX:-1} WINDOW=${WINDOW:-1} CID=$CID "$QEMU_RUN" "$VM" "${qmp_args[@]}" > "$VM/serial.log" 2>&1 &
    QEMU_PID=$!
    printf '%s\n' "$QEMU_PID" > "$QEMU_PIDFILE"
    log "  QEMU output → $VM/serial.log; waiting for vphoned"
  fi
  while true; do
    remaining=$((deadline - SECONDS))
    [ "$remaining" -gt 0 ] || die "vphoned did not become ready before the boot timeout; see $VM/serial.log"
    vphoned_up "$((remaining < 150 ? remaining : 150))" && break
    qemu_alive || { echo >&2; qemu_exit_report; die "QEMU exited; see $VM/serial.log"; }
    remaining=$((deadline - SECONDS))
    [ "$remaining" -gt 0 ] || die "vphoned did not become ready before the boot timeout; see $VM/serial.log"
    sleep "$((remaining < 10 ? remaining : 10))"; printf '.' >&2
  done
  echo >&2
}
# A QEMU whose window closed can linger as <defunct> (state Z) while a GPU thread is stuck in
# the kernel: count that as exited.
qemu_alive() {
  local state
  state=$(awk '/^State:/ { print $2 }' "/proc/$QEMU_PID/status" 2>/dev/null) || return 1
  [ -n "$state" ] && [ "$state" != Z ] && [ "$state" != X ]
}
qemu_exit_report() {
  warn "QEMU (pid $QEMU_PID) is gone. The last lines it printed:"
  grep -v -E '^\s*$' "$VM/serial.log" 2>/dev/null | tail -5 | sed 's/^/      /' >&2
  if journalctl -k --since '-6h' 2>/dev/null | grep -q -i -E "out of memory.*qemu|oom-kill.*qemu"; then
    warn "the kernel's out-of-memory killer stopped QEMU: the VM needs 8 GB of RAM plus room for the host"
    warn "(close other programs, then re-run)"
  else
    warn "if nothing above says why, check: journalctl -k | grep -i -E 'oom|qemu|segfault'; coredumpctl list"
  fi
}
# Waits for the VM's QEMU to exit (after vphoned shut the guest down); it need not be this
# shell's child, so its /proc entry is watched.
wait_vm_exit() {
  local deadline=$((SECONDS + VPHONE_SHUTDOWN_TIMEOUT))
  while qemu_alive; do
    [ "$SECONDS" -lt "$deadline" ] || die "QEMU did not exit before the shutdown timeout; see $VM/serial.log"
    sleep 2
  done
}
unlock_vm() {
  local i
  for i in $(seq 1 40); do
    vrpc '{"method":"screen.unlock","params":{},"id":1}' 2>/dev/null | grep -q '"locked":false' && return 0
    sleep 15
  done
  warn "the screen did not unlock; try: CID=$CID $T/vphoned.sh POST /v1/rpc '{\"method\":\"screen.unlock\",\"params\":{},\"id\":1}'"
}

do_first_boot() {
  if [ "$DRY" = 1 ]; then
    dry env GFX="${GFX:-1}" WINDOW="${WINDOW:-1}" CID="$CID" "$QEMU_RUN" "$VM"
    dry "$T/vphoned.sh" POST /v1/rpc '{"method":"setup.status",...}'   # until data_migration_done
    [ -z "${VPHONE_FIRST_BOOT_CHECK:-}" ] || dry "$VPHONE_FIRST_BOOT_CHECK" "$VM" "$CID"
    dry "$T/vphoned.sh" POST /v1/rpc '{"method":"setup.skip","params":{"force":true},"id":1}'
    dry python3 "$T/auto-lock-never.py" "$VM" "$CID"
    [ "$SCALE" = 3 ] || dry python3 "$T/guest-dt-scale.py" "$CID" "$SCALE" --json --wait-screen 120
    [ "$TRIM" = 0 ] || dry python3 "$T/service-profile.py" "$CID" trimmed
    return 0
  fi
  log "  the first boot migrates iOS's data behind an Apple logo and progress bar (20+ min)"
  boot_vm
  local limit=$VPHONE_MIGRATION_TIMEOUT remaining
  [ "$limit" -gt 0 ] || limit=$((100 * 24 * 3600))   # 0: no limit
  local deadline=$((SECONDS + limit))
  while true; do
    remaining=$((deadline - SECONDS))
    [ "$remaining" -gt 0 ] || die "first-boot migration timed out; see $VM/serial.log"
    vrpc '{"method":"setup.status","params":{},"id":1}' "$((remaining < 120 ? remaining : 120))" 2>/dev/null |
      grep -q '"data_migration_done":true' && break
    qemu_alive || { qemu_exit_report; die "QEMU exited during migration; see $VM/serial.log"; }
    remaining=$((deadline - SECONDS))
    [ "$remaining" -gt 0 ] || die "first-boot migration timed out; see $VM/serial.log"
    sleep "$((remaining < 30 ? remaining : 30))"; printf '.' >&2
  done
  echo >&2
  if [ -n "${VPHONE_FIRST_BOOT_CHECK:-}" ]; then
    "$VPHONE_FIRST_BOOT_CHECK" "$VM" "$CID" ||
      die "first-boot caller check failed; setup changes were not applied"
  fi
  vrpc '{"method":"setup.skip","params":{"force":true},"id":1}'; echo
  unlock_vm
  python3 "$T/auto-lock-never.py" "$VM" "$CID"
  local restart=0
  if [ "$SCALE" != 3 ]; then
    # A matching tree can belong to an interrupted run whose running UI still
    # uses the old scale. The helper verifies both before omitting the restart.
    local scale_result
    scale_result=$(python3 "$T/guest-dt-scale.py" "$CID" "$SCALE" --json --wait-screen 120)
    restart=$(printf '%s' "$scale_result" | python3 -c '
import json, sys
result = json.load(sys.stdin)
if (not isinstance(result, dict)
        or type(result.get("changed")) is not bool
        or type(result.get("restart_required")) is not bool
        or type(result.get("scale")) is not int
        or result["scale"] != int(sys.argv[1])
        or (result["changed"] and not result["restart_required"])):
    sys.exit("invalid guest device-tree scale result")
print(int(result["restart_required"]))
' "$SCALE")
  fi
  if [ "$TRIM" = 1 ]; then
    # Takes effect at the next boot, the same restart.
    python3 "$T/service-profile.py" "$CID" trimmed ||
      warn "the trimmed profile was not fully applied (see above); the VM works without it"
    restart=1
  fi
  if [ "$restart" = 1 ]; then
    log "  restarting the guest so the changes apply"
    vrpc '{"method":"system.shutdown","params":{"force":true},"id":1}'; echo
    wait_vm_exit
    boot_vm
    unlock_vm
    if [ "$SCALE" = 1 ]; then python3 "$T/guest-1x-logo.py" "$CID"; fi
  fi
  if [ "$TRIM" = 1 ]; then
    log "  trimmed: this first boot is busy for about 10 minutes while widgets settle"
  fi
}
step booted do_first_boot

if [ "$DRY" = 1 ]; then
  log "Dry run complete — no command executed."
else
  log "VM '$NAME' is up and unlocked (Auto-Lock: Never). Later:"
  log "  start:  ./setup/start-vm.sh $NAME"
  log "  stop:   ./setup/start-vm.sh --stop $NAME   (or close its window)"
fi
