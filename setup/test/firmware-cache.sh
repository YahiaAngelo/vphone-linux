#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
cache="$tmp/cache with spaces"
vm="$tmp/devices/test"
mkdir -p "$cache" "$vm" "$tmp/download"
src="$tmp/download/fixture.bin"
out="$cache/fixture.bin"
seq 1 100 > "$src"
head -c 8 "$src" > "$tmp/prefix"

# Run just the firmware step through the setup entry point, using curl's file transport.
fetch_fixture() {
  printf '%s\n' sanity bundle gpu-driver prepare patch restore cfw booted > "$vm/.create-state"
  printf '1\n' > "$vm/ecid"
  env -i PATH="$PATH" HOME="$tmp" VSETUP_SRC="$repo" VSETUP_CACHE="$cache" \
    VSETUP_DEVICES="$tmp/devices" IPSW_URL="file://$src" \
    timeout 15 "$repo/setup/create-vm.sh" -y --device iPhone17,3 --ios 26.6.2 --name test \
    > "$tmp/run.log" 2>&1 || { cat "$tmp/run.log" >&2; return 1; }
  cmp "$src" "$out"
}

ln -s ../download/fixture.bin "$out"
fetch_fixture
[[ -L "$out" && ! -e "$out.part" ]]

rm "$out"
cp "$tmp/prefix" "$tmp/external"
ln -s ../external "$out"
fetch_fixture
cmp "$tmp/prefix" "$tmp/external"
[[ ! -L "$out" ]]

for target in external missing; do
  rm "$out"
  ln -s "../$target" "$out.part"
  fetch_fixture
  cmp "$tmp/prefix" "$tmp/external"
  [[ ! -e "$tmp/missing" && ! -L "$out" && ! -L "$out.part" ]]
done

for partial in "$out" "$out.part"; do
  rm "$out"
  cp "$tmp/prefix" "$partial"
  fetch_fixture
  grep -Fq 'Resuming transfer from byte position 8' "$tmp/run.log"
done
