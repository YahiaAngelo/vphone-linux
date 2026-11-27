#!/usr/bin/env bash
# Build the native standalone restore engine against the virtual-only recovery DLL.
set -euo pipefail
[[ ${MSYSTEM:-} == CLANG64 && ${MSYSTEM_PREFIX:-} == /clang64 ]] || {
    echo 'Use the MSYS2 CLANG64 shell' >&2
    exit 2
}
output=${1:?usage: build-restore-windows.sh OUTPUT_DIRECTORY RECOVERY_DIRECTORY}
recovery=${2:?specify the output directory of build-recovery-windows.sh}
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
src=$here/Sources/MobileRestoreCore
shims=$here/Shims
if [[ ! -f $recovery/irecovery.lib || ! -f $src/Core/idevicerestore.c ]]; then
    echo 'Sync sources and build the Windows recovery DLL first' >&2
    exit 2
fi
pkg-config --atleast-version=1.4.0 libimobiledevice-1.0 || {
    echo 'libimobiledevice 1.4.0 or later is required' >&2
    exit 2
}
deps=$(pkg-config --cflags --libs libimobiledevice-1.0 libimobiledevice-glue-1.0 libplist-2.0 \
    libusbmuxd-2.0 libtatsu-1.0 libzip libcurl openssl zlib liblzma)
read -r -a dep_flags <<< "$deps"
includes=()
for dir in . Include Core Recovery Transfer Firmware Firmware/Containers Firmware/Images; do
    includes+=(-I"$src/$dir")
done
sources=()
for file in "$src"/{Core,Recovery,Transfer,Firmware/Containers,Firmware/Images}/*.c; do
    case ${file##*/} in deviceinterfaced.c|limera1n.c) continue ;; esac
    sources+=("$file")
done
mkdir -p "$output"
clang -std=gnu17 -O2 -pthread -DWIN32 -D_FILE_OFFSET_BITS=64 -DHAVE_CONFIG_H=1 -DVPHONE_RESTORE_STANDALONE=1 \
    "${includes[@]}" -I"$here/Sources/MobileRecoveryCore/Include" \
    -I"$shims/VLCompression/include" -I"$shims/CommonCrypto/include" \
    "${sources[@]}" "$shims/VLCompression/compression.c" "$recovery/irecovery.lib" \
    "${dep_flags[@]}" -llzfse -lws2_32 -o "$output/idevicerestore.exe"
