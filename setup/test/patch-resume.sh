#!/usr/bin/env bash
# Exercise the VM creation entry point with local firmware command stand-ins.
set -euo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
temporary=$(mktemp -d)
trap 'rm -rf "$temporary"' EXIT

export VSETUP_SRC="$temporary/source" VSETUP_CACHE="$temporary/cache"
export VSETUP_RELEASE="$temporary/release" VSETUP_DATA="$root/data"
export IPSW_URL=https://example.invalid/ios.ipsw CLOUDOS_IPSW_URL=https://example.invalid/cloud.ipsw
export GPU_DRIVER_BUNDLE="$temporary/driver"
unset VPHONE_ECID VPHONE_FIRST_BOOT_CHECK

products="$VSETUP_SRC/linux-create/.build/out/out/Products/Release-linux-$(uname -m)"
tools="$VSETUP_SRC/tools"
mkdir -p "$products" "$tools/sshramdisk-bootstrap" "$GPU_DRIVER_BUNDLE"
cat > "$tools/sshramdisk-bootstrap/build.sh" <<'EOF'
#!/usr/bin/env bash
echo stock
EOF
cat > "$products/vphone-cli" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
shopt -s dotglob
case "$1 $2" in
  'fw prepare')
    vm=$4/$5
    printf 'prepare\n' >> "$CALLS"
    for tree in "$vm"/*Restore*; do
      if [ -d "$tree" ]; then printf 'unexpected restore directory: %s\n' "$tree" >&2; exit 1; fi
    done
    mkdir "$vm/new_Restore" "$vm/FirmwareOriginals"
    ;;
  'fw patch')
    printf 'patch\n' >> "$CALLS"
    [ -f "$4/$5/.patch-started" ]
    [ "$FAIL_PATCH" = 0 ] || exit 42
    ;;
  'cfw flip-snapshot') ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$products/vphone-cli" "$tools/sshramdisk-bootstrap/build.sh"
ln -s /bin/true "$tools/dfu-stop.sh"
ln -s /bin/true "$tools/restore-tree-mode.sh"
touch "$tools/nvram-autoboot.py" "$tools/display-scale.py"

fixture() {
  export VSETUP_DEVICES="$temporary/$1/devices" CALLS="$temporary/$1/calls" FAIL_PATCH=0
  vm="$VSETUP_DEVICES/VM with spaces"
  state="$vm/.create-state"
  marker="$vm/.patch-started"
  output="$temporary/$1/output"
  mkdir -p "$vm"
  printf '1234\n' > "$vm/ecid"
  printf '%s\n' sanity bundle firmware gpu-driver restore cfw booted > "$state"
  : > "$CALLS"
  # The images that the recorded firmware step left in the cache.
  mkdir -p "$VSETUP_CACHE"
  echo ios > "$VSETUP_CACHE/ios.ipsw"
  echo cloud > "$VSETUP_CACHE/cloud.ipsw"
}

create() {
  bash "$root/create-vm.sh" -y --device iPhone17,3 --ios 26.6.2 --scale 3 \
    --name 'VM with spaces' "$@" > "$output" 2>&1
}

assert_success() {
  diff -u <(printf 'prepare\npatch\n') "$CALLS"
  [ "$(grep -cx prepare "$state")" = 1 ]
  [ "$(grep -cx patch "$state")" = 1 ]
  [ ! -e "$marker" ]
}

fixture first-run
create || { cat "$output"; exit 1; }
assert_success
echo 'OK: first run prepares and patches once and clears the marker'

# An earlier run fetched another cloudOS than the one needed now (#104).
fixture other-image
mkdir -p "$temporary/server"
echo right > "$temporary/server/right.ipsw"
CLOUDOS_IPSW_URL="file://$temporary/server/right.ipsw" IPSW_URL="file://$VSETUP_CACHE/ios.ipsw" create || { cat "$output"; exit 1; }
cmp "$temporary/server/right.ipsw" "$VSETUP_CACHE/right.ipsw"
assert_success
echo 'OK: a re-run fetches the image it needs although the firmware step is recorded'

fixture failed-patch
status=0
FAIL_PATCH=1 create || status=$?
[ "$status" = 42 ]
grep -Fq 'step patch failed' "$output"
[ -f "$marker" ]
grep -qx prepare "$state"
if grep -qx patch "$state"; then exit 1; fi
touch "$vm/new_Restore/old-work" "$vm/FirmwareOriginals/old-work"
: > "$CALLS"
create || { cat "$output"; exit 1; }
assert_success
compgen -G "$vm/.firmware-incomplete/new_Restore.*/old-work" >/dev/null
compgen -G "$vm/.firmware-incomplete/FirmwareOriginals.*/old-work" >/dev/null
echo 'OK: failed patch resumes with one fresh prepare and preserves both old trees'

fixture legacy-backup
mkdir "$vm/old_Restore.incomplete-legacy" "$vm/FirmwareOriginals.incomplete-legacy"
: > "$marker"
create || { cat "$output"; exit 1; }
assert_success
compgen -G "$vm/.firmware-incomplete/old_Restore.incomplete-legacy.*" >/dev/null
compgen -G "$vm/.firmware-incomplete/FirmwareOriginals.incomplete-legacy.*" >/dev/null
echo 'OK: legacy incomplete directories are moved before prepare'

: > "$CALLS"
: > "$marker"
create || { cat "$output"; exit 1; }
[ ! -s "$CALLS" ]
[ ! -e "$marker" ]
echo 'OK: completed patch skips prepare and patch and clears stale marker'

fixture dry-run
mkdir "$vm/old_Restore"
printf 'prepare\n' >> "$state"
printf 'existing marker\n' > "$marker"
before=$(tar --sort=name -cf - -C "$VSETUP_DEVICES" . | sha256sum)
create --dry-run || { cat "$output"; exit 1; }
after=$(tar --sort=name -cf - -C "$VSETUP_DEVICES" . | sha256sum)
[ "$before" = "$after" ]
[ ! -s "$CALLS" ]
grep -Fq ' fw prepare ' "$output"
grep -Fq ' fw patch ' "$output"
grep -Fq ' mkdir -p ' "$output"
echo 'OK: dry run shows recovery and leaves the VM and its state untouched'
