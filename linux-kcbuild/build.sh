#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Builds vphone-kcbuild: `kmutil create` for the iOS 18 (kernel-first) boot kernel collections vphone-cli links,
# on Linux, from Apple's open-source kernel collection builder (dyld-1286.10, the builder of macOS 15.4-15.6's
# kmutil). See README.md. Output: linux-kcbuild/out/vphone-kcbuild (create-vm.sh looks there).
#
# Fetched at build time, never committed: dyld-1286.10 (APSL-2.0) from apple-oss-distributions, and x86sim's
# Linux shims for Apple's dyld (linux/dsc-builder/, GPL-3.0-or-later) at a pinned commit, built by x86sim's own
# build/dsc-builder.sh. Env: JOBS (default nproc), CC/CXX (clang/clang++), KCBUILD_WORK (default out/work).
set -euo pipefail
D=$(cd "$(dirname "$0")" && pwd)
OUT=$D/out
WORK=${KCBUILD_WORK:-$OUT/work}
JOBS=${JOBS:-$(nproc)}
CXX=${CXX:-clang++}
DYLD_TAG=dyld-1286.10
DYLD_SHA=4edc2b4e8c51e7d1b67b27f38036a3f9800d209b8a23aa4d51bfd674d0bda14c
X86SIM_URL=https://github.com/x86sim/x86sim.git
X86SIM_COMMIT=fbbcafdfb34eb3a899e56f26e0f2039524281429

# The Swift toolchain vphone-linux pins (Foundation and libdispatch, and the CoreFoundation headers).
# shellcheck disable=SC1091
source "$D/../setup/lib/swift.sh"
ensure_swift
SW=$(dirname "$(dirname "$(swift_bin)")")/lib/swift
[ -d "$SW/CoreFoundation" ] || { echo "linux-kcbuild: no CoreFoundation headers in $SW" >&2; exit 1; }
for t in git curl tar patch sha256sum "$CXX"; do
  command -v "$t" >/dev/null || { echo "linux-kcbuild: $t is needed" >&2; exit 1; }
done
mkdir -p "$WORK"

# x86sim's shims, built by its own script: headers in $P/inc, BlocksRuntime and SHA objects in $P/obj.
X=$WORK/x86sim
if [ "$(git -C "$X" rev-parse HEAD 2>/dev/null)" != "$X86SIM_COMMIT" ]; then
  rm -rf "$X"
  git clone -q --filter=blob:none "$X86SIM_URL" "$X"
  git -C "$X" -c advice.detachedHead=false checkout -q "$X86SIM_COMMIT"
fi
DSCBUILDER_DL=$WORK/dscb JOBS=$JOBS sh "$X/build/dsc-builder.sh" "$WORK/dscb-target"
P=$WORK/dscb/work

# dyld-1286.10, checked, with the Linux edits.
TGZ=$WORK/$DYLD_TAG.tar.gz
if ! echo "$DYLD_SHA  $TGZ" | sha256sum -c --status 2>/dev/null; then
  curl -fsSL --retry 3 -o "$TGZ.part" "https://github.com/apple-oss-distributions/dyld/archive/refs/tags/$DYLD_TAG.tar.gz"
  echo "$DYLD_SHA  $TGZ.part" | sha256sum -c --status || { echo "linux-kcbuild: $DYLD_TAG.tar.gz checksum mismatch" >&2; exit 1; }
  mv "$TGZ.part" "$TGZ"
fi
S=$WORK/dyld-$DYLD_TAG
rm -rf "$S"
tar -xzf "$TGZ" -C "$WORK"
(
  cd "$S"
  sed -i 's/std::__1::string_view/std::string_view/g' common/CString.h
  sed -i 's/operator"" \(_[KMG]B\)(uint64_t/operator""\1(unsigned long long/g' cache_builder/BuilderConfig.h
  sed -i 's/^#if TARGET_OS_SIMULATOR || TARGET_OS_DRIVERKIT$/#if TARGET_OS_SIMULATOR || TARGET_OS_DRIVERKIT || defined(__linux__)/' common/ClosureFileSystemPhysical.cpp
  # Linux's uint64_t is unsigned long: the 0x...ULL literals need their own constructors (as x86sim's dyld-1323 patch)
  for t in VMOffset VMAddress CacheVMAddress CacheVMSize VMOffsetOrCacheVMSize CacheFileSize CacheFileOffset \
           InputDylibVMAddress InputDylibVMSize InputDylibFileOffset InputDylibFileSize; do
    sed -i "s/^\(\s*\)explicit inline $t(uint64_t value) : value(value) { }$/&\n\1explicit inline $t(unsigned long long value) : value((uint64_t)value) { }/" cache_builder/Types.h
  done
  patch -s -p1 < "$D/src/dyld-1286-linux.patch"
  mkdir -p linux
  # x86sim's POSIX support for dyld, less its PointerFormat::writeChainEntry stub (dyld-1286 has its own)
  sed '/^namespace mach_o {$/,/^} \/\/ namespace mach_o$/d' "$X/linux/dsc-builder/linux_support.cpp" > linux/linux_support.cpp
  cp "$D/src/kcb_support.cpp" "$D/src/kcbuild.cpp" linux/
  # macOS's fcntl(F_GETPATH): /proc/self/fd (kcb_linux.h)
  sed -i 's/fcntl(fd, F_GETPATH, tempPath)/kcb_getpath(fd, tempPath)/g' common/ClosureFileSystemPhysical.cpp cache-builder/*.cpp
)

# CoreFoundation's headers as the builder includes them on a Darwin host, with the platform macros resolved for Linux.
INC=$WORK/inc
rm -rf "$INC"
mkdir -p "$INC"
cp -r "$D/inc/." "$INC/"
mkdir -p "$INC/CoreFoundation"
cp -r "$SW/CoreFoundation/." "$INC/CoreFoundation/"
sed -i -E 's/\bTARGET_OS_(MAC|OSX|IPHONE|DARWIN|EMBEDDED|IOS|TV|WATCH)\b/0/g; s/\bTARGET_OS_LINUX\b/1/g' "$INC"/CoreFoundation/*.h

SRCS="cache-builder/AppCacheBuilder.cpp cache-builder/CacheBuilder.cpp cache-builder/kernel_collection_builder.cpp
cache-builder/AdjustDylibSegments.cpp cache-builder/OptimizerBranches.cpp cache-builder/OptimizerLinkedit.cpp
cache-builder/MachOAppCache.cpp cache-builder/FileUtils.cpp
common/Diagnostics.cpp common/MachOFile.cpp common/MachOLoaded.cpp common/MachOAnalyzer.cpp
common/ClosureFileSystemPhysical.cpp common/ClosureFileSystemNull.cpp cache_builder/ASLRTracker.cpp common/MachOLayout.cpp
common/ObjCVisitor.cpp common/MetadataVisitor.cpp common/TargetPolicy.cpp
linux/linux_support.cpp linux/kcb_support.cpp linux/kcbuild.cpp
mach_o/Architecture.cpp mach_o/Archive.cpp mach_o/BindOpcodes.cpp mach_o/ChainedFixups.cpp mach_o/CompactUnwind.cpp
mach_o/DataInCode.cpp mach_o/DwarfDebug.cpp mach_o/Error.cpp mach_o/ExportsTrie.cpp mach_o/Fixups.cpp
mach_o/FunctionStarts.cpp mach_o/FunctionVariants.cpp mach_o/GradedArchitectures.cpp mach_o/Header.cpp mach_o/Image.cpp
mach_o/Instructions.cpp mach_o/LinkerOptimizationHints.cpp mach_o/LoggingStub.cpp mach_o/Misc.cpp
mach_o/NListSymbolTable.cpp mach_o/ObjC.cpp mach_o/Platform.cpp mach_o/Policy.cpp mach_o/RebaseOpcodes.cpp
mach_o/SplitSeg.cpp mach_o/Symbol.cpp mach_o/Universal.cpp mach_o/Version32.cpp mach_o/Version64.cpp"
CXXFLAGS="-std=c++20 -O2 -fblocks -w -DBUILDING_APP_CACHE_UTIL=1 -DBUILDING_CACHE_BUILDER=1 -DTARGET_OS_MAC=1 -DTARGET_OS_OSX=1
 -include $P/inc/linux_compat.h -include $INC/kcb_linux.h -I$INC -I$P/inc -I$P/BlocksRuntime -I$SW
 -I$S/include -I$S/include/mach-o -I$S/common -I$S/dyld -I$S/lsl -I$S/mach_o -I$S/mach_o_writer -I$S/cache-builder
 -I$S/cache_builder -I$S/other-tools"
O=$WORK/obj
rm -rf "$O"
mkdir -p "$O"
export CXX CXXFLAGS S O
# shellcheck disable=SC2016  # expanded by the inner sh
printf '%s\n' $SRCS | xargs -P "$JOBS" -I{} sh -c '
  o="$O/$(echo "$1" | tr / _).o"
  $CXX $CXXFLAGS -c "$S/$1" -o "$o" 2> "$o.err" && rm -f "$o.err" \
    || { echo "linux-kcbuild: $1 failed ($(grep -c "error:" "$o.err") errors, see $o.err)" >&2; exit 1; }' _ {}
SL=$SW/linux
"$CXX" -fblocks -o "$OUT/vphone-kcbuild" "$O"/*.o "$P/obj/blocks_runtime.o" "$P/obj/blocks_data.o" "$P/obj/x86sim_sha.o" \
  -L"$SL" -lFoundation -ldispatch -Wl,-rpath,"$SL" -lpthread -ldl
echo "built $OUT/vphone-kcbuild"
