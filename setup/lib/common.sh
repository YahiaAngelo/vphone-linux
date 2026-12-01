# vphone-setup shared helpers. Sourced by setup.sh, create-vm.sh, and build.sh.
# All paths live under this checkout; nothing outside it is touched, and no
# script here ever sends signals to QEMU (booting and stopping VMs is left to
# the run tool the user drives).
# shellcheck shell=bash disable=SC2034

set -Eeuo pipefail

VSETUP_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# This setup lives IN the vphone-linux checkout it builds: the sources are
# this repo, unless a second checkout is asked for with --src.
VSETUP_SRC=${VSETUP_SRC:-$VSETUP_ROOT/..}                      # git checkout + submodules
VSETUP_RELEASE=${VSETUP_RELEASE:-$HOME/vphone-setup-work/vphone-release}  # vphone-cli release zip tree
VSETUP_DEVICES=${VSETUP_DEVICES:-$HOME/vphone-setup-work/devices}         # created VM bundles ("library")
VSETUP_CACHE=${VSETUP_CACHE:-$HOME/.cache/vphone}              # firmware and GPU-driver cache
VSETUP_DATA=${VSETUP_DATA:-$VSETUP_ROOT/data}
VPHONE_CLI_VERSION=${VPHONE_CLI_VERSION:-2.17.1}
VPHONE_CLI_PUBLIC=${VPHONE_CLI_PUBLIC:-2.17.1}                 # public guest resources
VPHONE_CLI_REPO=${VPHONE_CLI_REPO:-https://github.com/Lakr233/vphone-cli.git}
VPHONE_CLI_REF=${VPHONE_CLI_REF:-$VPHONE_CLI_VERSION}           # source tag, branch or commit
VPHONE_LINUX_BRANCH=${VPHONE_LINUX_BRANCH:-development}        # the branch the sources clone checks out

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR\033[0m %s\n' "$*" >&2; exit 1; }

check_vm_disk_space() {
  local dir free
  for dir in "$VSETUP_DEVICES" "$VSETUP_CACHE"; do
    mkdir -p "$dir"
    free=$(df -P -BG "$dir" | awk 'NR == 2 { sub(/G$/, "", $4); print $4 }')
    if [ "${free:-0}" -lt 25 ]; then
      die "only ${free} GB free under $dir: making a VM needs about 60 GB (set VSETUP_DEVICES and/or VSETUP_CACHE to paths on a larger filesystem)"
    elif [ "$free" -lt 60 ]; then
      warn "only ${free} GB free under $dir: making a VM needs about 60 GB in all"
    fi
  done
}

check_cfw_disk_space() {
  local parent=${VPHONE_CFW_WORK_PARENT:-/var/tmp} existing available
  [[ "$parent" = /* ]] || die "VPHONE_CFW_WORK_PARENT must be an absolute path"
  existing=$parent
  while [ ! -e "$existing" ]; do existing=$(dirname -- "$existing"); done
  [ -d "$existing" ] || die "CFW work parent is not a directory: $existing"
  available=$(LC_ALL=C df -Pk -- "$existing" | awk 'NR == 2 { print $4 }') ||
    die "cannot measure free space for CFW work parent $parent"
  [[ "$available" =~ ^[0-9]+$ ]] || die "cannot measure free space for CFW work parent $parent"
  if [ "$available" -le 1048576 ]; then
    die "CFW work parent $parent has only $available KiB free: more than the 1 GiB reserve is required before cache staging (set VPHONE_CFW_WORK_PARENT to a larger filesystem)"
  elif [ "$available" -lt 26214400 ]; then
    warn "CFW work parent $parent has $available KiB free: a 6 GiB cache family needs about 25 GiB; the installer will measure the selected family and require 4 times its size plus 1 GiB"
  fi
}

ensure_vphone_cli_source() {
  local src=$1 fresh=0 actual expected origin selected_origin tag
  local fetch_args=()
  if [ -n "${VPHONE_CLI:-}" ]; then
    [ -d "$src" ] || die "no vphone-cli checkout at $src"
    return 0
  fi
  [[ -n $VPHONE_CLI_REF && $VPHONE_CLI_REF != -* ]] || die "invalid VPHONE_CLI_REF"
  if [ -e "$src" ] || [ -L "$src" ]; then
    [ "$(git -C "$src" rev-parse --show-toplevel 2>/dev/null)" = "$(realpath "$src")" ] ||
      die "not a vphone-cli checkout: $src; preserve it and select another source directory"
    origin=$(git -C "$src" config --get remote.origin.url) || die "source checkout has no origin: $src"
    selected_origin=$VPHONE_CLI_REPO
    while [[ $origin == */ ]]; do origin=${origin%/}; done
    while [[ $selected_origin == */ ]]; do selected_origin=${selected_origin%/}; done
    [ "${origin%.git}" = "${selected_origin%.git}" ] || die "source origin differs from VPHONE_CLI_REPO: $src"
    [ -z "$(git -C "$src" status --porcelain)" ] ||
      die "source checkout has local changes: $src; preserve them before building a pinned ref"
  else
    mkdir -p "$(dirname "$src")" || die "cannot create source parent: $src"
    mkdir "$src" || die "cannot create source directory: $src"
    git init --quiet "$src" || die "cannot initialize source checkout: $src"
    git -C "$src" remote add origin "$VPHONE_CLI_REPO" || die "cannot configure source origin: $src"
    fresh=1
  fi
  tag=${VPHONE_CLI_REF#refs/tags/}
  if [[ $VPHONE_CLI_REF =~ ^[[:xdigit:]]{40}$ ]] &&
     expected=$(git -C "$src" rev-parse --verify --end-of-options "$VPHONE_CLI_REF^{commit}" 2>/dev/null); then
    : # Reuse an already fetched immutable commit without a network request.
  elif [[ ! $VPHONE_CLI_REF =~ ^[[:xdigit:]]{40}$ && $VPHONE_CLI_REF != refs/heads/* ]] &&
       expected=$(git -C "$src" rev-parse --verify --end-of-options "refs/tags/$tag^{commit}" 2>/dev/null); then
    : # A locally resolved tag can also be rebuilt offline.
  else
    log "Fetching vphone-cli source $VPHONE_CLI_REF"
    [ "$fresh" = 0 ] || fetch_args+=(--depth 1)
    git -C "$src" fetch "${fetch_args[@]}" \
      --refmap='refs/tags/*:refs/tags/*' --refmap='+refs/heads/*:refs/remotes/origin/*' \
      origin "$VPHONE_CLI_REF" || die "cannot fetch source ref $VPHONE_CLI_REF"
    expected=$(git -C "$src" rev-parse --verify 'FETCH_HEAD^{commit}') || die "fetched source is not a commit"
  fi
  if [ "$fresh" = 1 ]; then
    git -C "$src" checkout --quiet --detach "$expected" || die "cannot select source commit $expected"
  fi
  actual=$(git -C "$src" rev-parse --verify HEAD) || die "source checkout has no HEAD: $src"
  [ "$actual" = "$expected" ] ||
    die "source checkout is at $actual, expected $expected; preserve $src and select another checkout"
}

confirm() { # confirm <prompt>
  [ "${VSETUP_ASSUME_YES:-0}" = 1 ] && return 0
  local a
  printf '\033[1;34m?>\033[0m %s [y/N] ' "$*" >&2
  read -rn 1 a || a=n; printf '\n' >&2
  [ "$a" = Y ] || [ "$a" = y ]
}

confirm_yes() { # confirm_yes <prompt>: like confirm, but Enter means yes
  [ "${VSETUP_ASSUME_YES:-0}" = 1 ] && return 0
  local a
  printf '\033[1;34m?>\033[0m %s [Y/n] ' "$*" >&2
  read -rn 1 a || a=y; [ -z "$a" ] || printf '\n' >&2
  [ "$a" != N ] && [ "$a" != n ]
}

# ---- jq-free JSON helpers (python3 is a base dependency anyway) ----------

_json() { python3 "$VSETUP_ROOT/lib/json_query.py" "$1" "$2"; }

# list devices:      json devices          -> id=name lines
pair_json() { _json "$1" "$2"; }

# Prettier alias so call sites read well:
pick_json() { _json "$@"; }

 detect_distro() {
  if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091  # the distro's own file, not in this checkout
    . /etc/os-release
    printf '%s\n' "${ID:-unknown}:${VERSION_ID:-}"
  else
    echo unknown:0
  fi
}

# The package family: fedora, debian or arch (derivatives such as CachyOS,
# EndeavourOS, Manjaro or Garuda map to arch through ID_LIKE).
# os_release <KEY>: one /etc/os-release field, unquoted (read, not sourced: the file sets NAME,
# VERSION... which scripts here use for their own things).
os_release() { sed -n "s/^$1=//p" /etc/os-release 2>/dev/null | tr -d "\"'" | head -1; }

distro_family() {
  local id like
  id=$(os_release ID); id=${id:-unknown}
  like=$(os_release ID_LIKE)
  case " $id $like " in
    *" arch "*|*" cachyos "*|*" manjaro "*|*" endeavouros "*) echo arch ;;
    *" fedora "*|*" rhel "*) echo fedora ;;
    *" debian "*|*" ubuntu "*|*" linuxmint "*) echo debian ;;
    *) echo "$id" ;;
  esac
}

have() { command -v "$1" >/dev/null 2>&1; }

# Omarchy (Arch + Hyprland, omarchy.org) says ID=arch; it is recognised by its own files.
is_omarchy() { have omarchy-version || [ -d /usr/share/omarchy ]; }

# WSL2 (Windows Subsystem for Linux): a Microsoft kernel with no distro headers package,
# the GPU reached through /dev/dxg (Mesa's dzn Vulkan driver) and Windows drives on /mnt.
is_wsl() { [ -n "${WSL_DISTRO_NAME:-}" ] || grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; }

# What setup.sh installed (so setup/uninstall.sh removes only that):
#   packages.txt  system packages that were not installed before setup ran
#   tools.txt     rustup / rcodesign / swiftly, when setup installed them
VSETUP_STATE=${VSETUP_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/vphone-linux}

installed_pkgs() { # sorted names of every installed system package
  case $(distro_family) in
    arch)   pacman -Qq ;;
    fedora) rpm -qa --qf '%{NAME}\n' ;;
    debian) dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' | awk '$1 ~ /^ii/ {print $2}' ;;
    *)      true ;;
  esac | sort -u
}

record_pkgs_since() { # record_pkgs_since <file with the earlier installed_pkgs>
  mkdir -p "$VSETUP_STATE"
  { cat "$VSETUP_STATE/packages.txt" 2>/dev/null || true
    installed_pkgs | comm -13 "$1" -; } | sort -u > "$VSETUP_STATE/packages.txt.new"
  mv "$VSETUP_STATE/packages.txt.new" "$VSETUP_STATE/packages.txt"
}

record_tool() { # record_tool <name>
  mkdir -p "$VSETUP_STATE"
  grep -qx "$1" "$VSETUP_STATE/tools.txt" 2>/dev/null || echo "$1" >> "$VSETUP_STATE/tools.txt"
}

require_root() {
  [ "$(id -u)" = 0 ] || die "this step needs root (built-in steps tell you when)"
}

# Opt-in QEMU/reims-vgpu build switches (all off by default).
VPHONE_NATIVE_OPT=${VPHONE_NATIVE_OPT:-0}
VPHONE_LTO=${VPHONE_LTO:-0}
VPHONE_NDEBUG=${VPHONE_NDEBUG:-0}

qemu_flags_stamp() {
  local reims_header=${1:-$VSETUP_SRC/reims-vgpu/target/dist-vulkan/include/reims_vgpu.h}
  local native=0 lto=0 ndebug=0 header_hash=missing
  if [ "${VPHONE_NATIVE_OPT:-0}" = 1 ]; then native=1; fi
  if [ "${VPHONE_LTO:-0}" = 1 ]; then lto=1; fi
  if [ "${VPHONE_NDEBUG:-0}" = 1 ]; then ndebug=1; fi
  if [ -n "$reims_header" ] && [ -f "$reims_header" ]; then
    if have sha256sum; then
      header_hash=$(sha256sum "$reims_header" | awk '{print $1}')
    elif have shasum; then
      header_hash=$(shasum -a 256 "$reims_header" | awk '{print $1}')
    else
      die "sha256sum or shasum is required to hash $reims_header"
    fi
  fi
  printf 'native=%s lto=%s ndebug=%s reims_header=%s\n' \
    "$native" "$lto" "$ndebug" "$header_hash"
}

qemu_opt_args() {
  local opts=()
  local cflags=""
  if [ "${VPHONE_LTO:-0}" = 1 ]; then
    opts+=(--enable-lto)
  fi
  if [ "${VPHONE_NATIVE_OPT:-0}" = 1 ]; then
    cflags="${cflags:+${cflags} }-O3 -march=native"
  fi
  if [ "${VPHONE_NDEBUG:-0}" = 1 ]; then
    cflags="${cflags:+${cflags} }-DNDEBUG -DG_DISABLE_ASSERT"
  fi
  if [ -n "$cflags" ]; then
    opts+=("--extra-cflags=$cflags")
  fi
  if [ ${#opts[@]} -gt 0 ]; then
    printf '%s\0' "${opts[@]}"
  fi
}
