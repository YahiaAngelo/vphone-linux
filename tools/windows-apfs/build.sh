#!/bin/bash
# Build the APFS tools in tools/windows-apfs/CMakeLists.txt in an MSYS2 CLANG64 shell,
# from winapfs (GPL-2.0-only: user-mode linux-apfs-rw + apfsprogs) at a pinned commit.
#
#   tools/windows-apfs/build.sh [WINAPFS-DIR]     (default: ../vendor/winapfs next to this checkout)
#
# A missing WINAPFS-DIR is cloned; an existing one must be at the pinned commit. Output goes to
# .build/windows-apfs/ (VPHONE_WINAPFS_BUILD overrides). Needs clang, cmake and ninja from CLANG64.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
URL=https://github.com/christofilojohn/winapfs
COMMIT=7e92afc498da37a4e9a8e80f28350374bcd0de38
SRC=${1:-$(dirname "$ROOT")/vendor/winapfs}
OUT=${VPHONE_WINAPFS_BUILD:-$ROOT/.build/windows-apfs}

[ "${MSYSTEM:-}" = CLANG64 ] || { echo "run in an MSYS2 CLANG64 shell (MSYSTEM=CLANG64)" >&2; exit 1; }
for tool in clang cmake ninja git; do
    command -v "$tool" >/dev/null || { echo "missing $tool" >&2; exit 1; }
done
# core.autocrlf=false: the same checkout must look clean to both MSYS2 and Git for Windows.
if [ ! -d "$SRC/.git" ]; then
    git clone -c core.autocrlf=false "$URL" "$SRC"
    git -C "$SRC" checkout -q --detach "$COMMIT"
fi
head=$(git -C "$SRC" rev-parse HEAD)
[ "$head" = "$COMMIT" ] || { echo "$SRC is at $head, expected winapfs $COMMIT" >&2; exit 1; }
[ -z "$(git -C "$SRC" status --porcelain)" ] || { echo "$SRC has local changes" >&2; exit 1; }

cmake -S "$ROOT/tools/windows-apfs" -B "$OUT" -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_C_COMPILER=clang -DWINAPFS_DIR="$(cygpath -m "$SRC")"
cmake --build "$OUT"
echo "built apfs-inject.exe, apfs-sftp-server.exe and apfsck.exe in $OUT (winapfs $COMMIT)"
