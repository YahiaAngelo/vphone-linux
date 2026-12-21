#!/bin/bash
# Build vphone-usbsock (tools/usbsock/vusb-socket.c): vphone-cli's user-space USB sockets
# (VPUS RPC for libirecovery, a usbmuxd for libusbmuxd) served from QEMU's vusb chardev, so a
# restore needs no USB/IP, vhci or root (VPHONE_USB_TRANSPORT=socket; see tools/dfu-up.sh).
# vphone-cli's VPhoneHypervisor USB files are compiled unchanged from its checkout.
#
#   tools/build-usbsock.sh [<vphone-cli checkout>]      -> .build/vphone-usbsock
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck disable=SC1091
source "$here/setup/lib/common.sh"
V=${1:-${VPHONE_CLI:-$VSETUP_SRC/cpu-tree/vphone-cli-$VPHONE_CLI_VERSION}}
H=$V/VPhoneHypervisor
[ -f "$H/vphone_hv_usb_internal.h" ] || die "no vphone-cli VPhoneHypervisor sources under $V"
out=$here/.build/vphone-usbsock
mkdir -p "$here/.build"
# SO_NOSIGPIPE is Darwin's; Linux ignores SIGPIPE in main() instead, and setsockopt(-1) fails
# harmlessly where vphone-hv asks for it.
${CC:-cc} -O2 -g -std=gnu11 -Wall -Wno-unused-function -Wno-format -D_GNU_SOURCE -DSO_NOSIGPIPE=-1 \
  -I"$H" -o "$out.tmp" "$here/tools/usbsock/vusb-socket.c" \
  "$H/vphone_hv_usb.c" "$H/vphone_hv_usb_xfer.c" "$H/vphone_hv_usb_rpc.c" \
  "$H/vphone_hv_usb_mux.c" "$H/vphone_hv_usb_mux_plist.c" "$H/vphone_hv_unix.c" -pthread
mv "$out.tmp" "$out"
echo "built $out"
