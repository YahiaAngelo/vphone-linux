#!/usr/bin/env bash
# Synthetic DISK_GIB coverage for both VM bundle creation paths. Creates only
# sparse images in a temporary directory and never builds, installs guest firmware or boots.
set -Eeuo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p "$tmp/roms"
printf 'OpenBootROM: fixture\n' >"$tmp/roms/OpenAVB.bin"
printf 'fixture OpenSEP\n' >"$tmp/roms/OpenSEP.bin"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

assert_disk() { # image expected-gib label
  local image=$1 gib=$2 label=$3 actual expected blocks
  actual=$(stat -c %s "$image")
  expected=$((gib * 1024 * 1024 * 1024))
  [ "$actual" -eq "$expected" ] ||
    fail "$label: $image is $actual bytes, expected $expected"
  blocks=$(stat -c %b "$image")
  # %b counts 512-byte blocks. Allow a little filesystem metadata, but fail
  # if the image was actually written in full instead of being sparse.
  [ "$blocks" -lt 1024 ] ||
    fail "$label: $image uses $((blocks * 512)) bytes of blocks, not a sparse hole"
}

# ------------------------------------------------------------- make-bundle --
env -u DISK_GIB python3 "$repo/setup/lib/make-bundle.py" "$tmp/make-default" >/dev/null
assert_disk "$tmp/make-default/Disk.img" 64 "make-bundle default"

DISK_GIB=128 python3 "$repo/setup/lib/make-bundle.py" "$tmp/make-128" >/dev/null
assert_disk "$tmp/make-128/Disk.img" 128 "make-bundle DISK_GIB=128"

# ---------------------------------------------------------------- new-vm.sh --
env -u DISK_GIB \
  OPENAVB="$tmp/roms/OpenAVB.bin" OPENSEP="$tmp/roms/OpenSEP.bin" \
  "$repo/tools/new-vm.sh" "$tmp/new-default" >/dev/null
assert_disk "$tmp/new-default/Disk.img" 64 "new-vm default"

DISK_GIB=128 \
  OPENAVB="$tmp/roms/OpenAVB.bin" OPENSEP="$tmp/roms/OpenSEP.bin" \
  "$repo/tools/new-vm.sh" "$tmp/new-128" >/dev/null
assert_disk "$tmp/new-128/Disk.img" 128 "new-vm DISK_GIB=128"

# nvram/SEP placeholders keep their old sizes.
for vm in make-default make-128 new-default new-128; do
  [ "$(stat -c %s "$tmp/$vm/nvram.bin")" -eq 33570816 ] ||
    fail "$vm: nvram.bin size changed"
  [ "$(stat -c %s "$tmp/$vm/SEPStorage")" -eq 524288 ] ||
    fail "$vm: SEPStorage size changed"
done

# --------------------------------------------------------------- bad values --
bad_values=(0 -1 abc 64.5 2049 999999999999999999999 "" +64 64G)
n=0
for value in "${bad_values[@]}"; do
  n=$((n + 1))

  if DISK_GIB="$value" python3 "$repo/setup/lib/make-bundle.py" \
      "$tmp/bad-make-$n" >"$tmp/bad-make-$n.log" 2>&1; then
    fail "make-bundle accepted DISK_GIB='$value'"
  fi
  grep -Fq 'DISK_GIB' "$tmp/bad-make-$n.log" ||
    fail "make-bundle error for DISK_GIB='$value' does not name DISK_GIB"
  [ ! -e "$tmp/bad-make-$n" ] ||
    fail "make-bundle created a directory for DISK_GIB='$value'"

  if DISK_GIB="$value" \
      OPENAVB="$tmp/roms/OpenAVB.bin" OPENSEP="$tmp/roms/OpenSEP.bin" \
      "$repo/tools/new-vm.sh" "$tmp/bad-new-$n" >"$tmp/bad-new-$n.log" 2>&1; then
    fail "new-vm accepted DISK_GIB='$value'"
  fi
  grep -Fq 'DISK_GIB' "$tmp/bad-new-$n.log" ||
    fail "new-vm error for DISK_GIB='$value' does not name DISK_GIB"
  [ ! -e "$tmp/bad-new-$n" ] ||
    fail "new-vm created a directory for DISK_GIB='$value'"
done

# ---------------------------------------------- create-vm.sh early checks --
if DISK_GIB=abc "$repo/setup/create-vm.sh" --dry-run \
    >"$tmp/bad-create.log" 2>&1 </dev/null; then
  fail "create-vm accepted DISK_GIB=abc"
fi
grep -Fq 'DISK_GIB' "$tmp/bad-create.log" ||
  fail "create-vm error for DISK_GIB=abc does not name DISK_GIB"

mkdir -p "$tmp/src" "$tmp/release" "$tmp/devices"
env -u DISK_GIB VSETUP_SRC="$tmp/src" VSETUP_RELEASE="$tmp/release" \
  VSETUP_DEVICES="$tmp/devices" "$repo/setup/create-vm.sh" --dry-run -y \
  --device iPhone17,3 --ios 26.6.2 --name disk-default-check \
  >"$tmp/create-default.log" 2>&1
grep -Fq 'creating a sparse 64 GiB Disk.img' "$tmp/create-default.log" ||
  fail "create-vm dry run did not use the 64 GiB default"

DISK_GIB=128 VSETUP_SRC="$tmp/src" VSETUP_RELEASE="$tmp/release" \
  VSETUP_DEVICES="$tmp/devices" "$repo/setup/create-vm.sh" --dry-run -y \
  --device iPhone17,3 --ios 26.6.2 --name disk-128-check \
  >"$tmp/create-128.log" 2>&1
grep -Fq 'creating a sparse 128 GiB Disk.img' "$tmp/create-128.log" ||
  fail "create-vm dry run did not pass DISK_GIB=128 to bundle creation"

echo "OK: DISK_GIB default/128-GiB sizes, sparse allocation, and invalid-value exits"
