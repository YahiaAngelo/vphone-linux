#!/bin/bash
# Rebuild Sources/<Target>/ from the vphone-cli checkout, minus excludes/<Target>.txt, plus
# overlay/<Target>/. Use copies on MSYS2 so Windows does not need symlink privileges.
# Run after updating vphone-cli. vphone-cli's own files are never modified.
# Optional arguments name the targets to rebuild; without any, all are rebuilt.
set -euo pipefail
cd "$(dirname "$0")"
V=${VPHONE_CLI:-../vphone-cli}
declare -A SRC=(
  [VPhonePatchKit]=VPhoneExecutable/VPhoneCommand/VPhonePatchKit
  [FirmwarePatcher]=VPhoneExecutable/VPhoneCommand/FirmwarePatcher
  [VPhoneSign]=VPhoneExecutable/VPhoneCommand/VPhoneSign
  [VPhoneCoreKit]=VPhoneKit/VPhoneCoreKit
  [VPhoneArchiveKit]=VPhoneKit/VPhoneArchiveKit
  [VPhoneCommand]=VPhoneExecutable/VPhoneCommand/VPhoneCommand
  [VPhoneRestore]=VPhoneExecutable/VPhoneCommand/VPhoneRestore/VPhoneRestore
  [MobileRestoreCore]=VPhoneExecutable/VPhoneCommand/VPhoneRestore/MobileRestoreCore
  [MobileRecoveryCore]=VPhoneExecutable/VPhoneCommand/VPhoneRestore/MobileRecoveryCore
)
IMPORTS='^(@preconcurrency import |@_implementationOnly import |import )(Darwin|MachO|Compression|CoreGraphics|CoreServices|UniformTypeIdentifiers|CryptoKit|zlib|os)( *//.*)?$'
targets=("$@")
[ ${#targets[@]} -gt 0 ] || targets=("${!SRC[@]}")
for t in "${targets[@]}"; do
  [ -n "${SRC[$t]+x}" ] || { echo "unknown target: $t" >&2; exit 1; }
  rm -rf "Sources/$t"; mkdir -p "Sources/$t"
  src=$(realpath "$V/${SRC[$t]}")
  (cd "$src" && find . -name '*.swift' -o -name '*.c' -o -name '*.h' -o -name '*.modulemap') | while read -r f; do
    f=${f#./}
    grep -qxF -e "$f" -e "$f"$'\r' "excludes/$t.txt" 2>/dev/null && continue
    [ -e "overlay/$t/$f" ] && continue
    mkdir -p "Sources/$t/$(dirname "$f")"
    if [[ $OSTYPE == msys* || $OSTYPE == cygwin* ]]; then
      cp "$src/$f" "Sources/$t/$f"
    else
      ln -s "$src/$f" "Sources/$t/$f"
    fi
  done
  [ -d "overlay/$t" ] && cp -r "overlay/$t/." "Sources/$t/"
  # Apple module imports -> the VL* stand-ins. A file that needs it becomes a rewritten copy.
  { grep -RlE "$IMPORTS" "Sources/$t" --include='*.swift' || true; } | while read -r f; do
    sed -E "s#$IMPORTS#\\1VL\\2\\3#" "$f" > "$f.tmp" && rm -f "$f" && mv "$f.tmp" "$f"
  done
  # One-line Linux fixes: edits/<Target>.txt holds "relative/path.swift<TAB>sed expression" lines.
  if [ -f "edits/$t.txt" ]; then
    while IFS=$'\t' read -r f expr; do
      [ -z "$f" ] || [ "${f:0:1}" = "#" ] && continue
      expr=${expr%$'\r'}
      g="Sources/$t/$f"
      sed -E "$expr" "$g" > "$g.tmp"
      cmp -s "$g" "$g.tmp" && { echo "edit did not apply: $t/$f: $expr" >&2; exit 1; }
      rm -f "$g" && mv "$g.tmp" "$g"
    done < "edits/$t.txt"
  fi
  # Foundation re-exports CoreFoundation's CF*GetTypeID on Linux, so in a file that imports both the
  # bare name is ambiguous: qualify it.
  { grep -RlE '^import CoreFoundation' "Sources/$t" --include='*.swift' || true; } | while read -r f; do
    grep -qE '(^|[^.A-Za-z_])CF(Boolean)?GetTypeID\(' "$f" || continue
    sed -E 's/(^|[^.A-Za-z_])CF(Boolean)?GetTypeID\(/\1CoreFoundation.CF\2GetTypeID(/g' "$f" > "$f.tmp" && rm -f "$f" && mv "$f.tmp" "$f"
  done
  # Windows Foundation does not expose CoreFoundation; the Darwin stand-in carries the boolean
  # type check those qualified calls make.
  if [[ $OSTYPE == msys* || $OSTYPE == cygwin* ]]; then
    { grep -RlE '^import CoreFoundation' "Sources/$t" --include='*.swift' || true; } | while read -r f; do
      sed -E -e 's/^import CoreFoundation$/import VLDarwin/' -e 's/\bCoreFoundation\.CF/VLDarwin.CF/g' "$f" > "$f.tmp" \
        && rm -f "$f" && mv "$f.tmp" "$f"
    done
  fi
  # Module-qualified libc calls (Darwin.write) are Glibc.write on Linux. On MSYS/Cygwin the sources
  # are for the native Windows build, where the Darwin stand-in (Shims/VLDarwinWindows) re-exports
  # the Universal CRT, so they are VLDarwin.write there.
  libc=Glibc
  [[ $OSTYPE == msys* || $OSTYPE == cygwin* ]] && libc=VLDarwin
  { grep -RlE '\bDarwin\.[a-z]' "Sources/$t" --include='*.swift' || true; } | while read -r f; do
    sed -E "s/\\bDarwin\\.([a-z])/$libc.\\1/g" "$f" > "$f.tmp" && rm -f "$f" && mv "$f.tmp" "$f"
  done
  echo "$t: $(find "Sources/$t" -name '*.swift' | wc -l) Swift files"
done
