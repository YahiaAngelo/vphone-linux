#!/usr/bin/env bash
# Build the virtual-only libirecovery DLL with MSYS2's native CLANG64 compiler.
set -euo pipefail
[[ ${MSYSTEM:-} == CLANG64 && $MSYSTEM_PREFIX == /clang64 ]] || {
    echo 'Use the MSYS2 CLANG64 shell' >&2
    exit 2
}
output=${1:?usage: build-recovery-windows.sh OUTPUT_DIRECTORY}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source_dir=$here/Sources/MobileRecoveryCore
usbip=$here/../tools/windows-usbip
if [[ ! -f $source_dir/vphone_usbip_irecovery.inc ]]; then
    echo 'Run linux-create/sync-sources.sh first' >&2
    exit 2
fi
mkdir -p "$output"
glue=$(pkg-config --cflags --libs libimobiledevice-glue-1.0)
read -r -a glue_flags <<< "$glue"
clang -std=gnu17 -O2 -shared -DWIN32 -DHAVE_CONFIG_H=1 -DIRECV_VPHONE_USBIP=1 \
    -I"$source_dir" -I"$source_dir/Include" -I"$usbip" \
    "$source_dir/libirecovery.c" "$usbip/vphone_usbip.c" \
    "${glue_flags[@]}" -lsetupapi -lws2_32 \
    "-Wl,--out-implib,$output/irecovery.lib" -o "$output/irecovery.dll"
