#!/usr/bin/env bash
# Build the native Windows IPSW extraction tool against CLANG64 libarchive.
set -euo pipefail
[[ ${MSYSTEM:-} == CLANG64 && ${MSYSTEM_PREFIX:-} == /clang64 ]] || {
    echo 'Use the MSYS2 CLANG64 shell' >&2
    exit 2
}
output=${1:?usage: build-ipsw-extract-windows.sh OUTPUT_DIRECTORY}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
shims=$here/Shims/WinSys
deps=$(pkg-config --cflags --libs libarchive)
read -r -a dep_flags <<< "$deps"
mkdir -p "$output"
clang -std=gnu17 -O2 -Wall -Wextra -Werror -municode -I"$shims/include" \
    "$here/windows-ipsw-extract.c" "$shims/winfs.c" "${dep_flags[@]}" \
    -lntdll -lole32 -o "$output/windows-ipsw-extract.exe"
