#!/usr/bin/env python3
"""auto-lock-never.py VM-DIR [CID]: set the running guest's Auto-Lock to Never.

A new VM locks after a minute and turns the screen off, and iOS then drops every touch, so it
looks as if touch is broken. Settings sets Auto-Lock through ManagedConfiguration
(MCProfileConnection setValue:forSetting: "maxInactivity"), and profiled ignores the call from a
process without ManagedConfiguration's write entitlements (com.apple.managedconfiguration.
profiled-access and .profiled.set). The vphoned of the vphone-cli release has neither, so
`display.auto_lock.set` changed nothing; `cfw install` now merges them in.

This makes the same call through vphoned (`script.eval`). Where it does not take, the VM's vphoned
predates that: the tool re-signs the bundle's copy (VM-DIR/.vphoned.signed) with the two
entitlements merged in (vphone-cli sign --merge; the old copy is kept as .vphoned.signed.before-mc),
installs it in the guest and tries again. Env: VC (vphone-cli), VSOCK_UDS (host socket)."""
import argparse, hashlib, os, plistlib, shutil, subprocess, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vphoned_client import request, rpc

NEVER = 2**31 - 1
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_VC = os.environ.get("VC", f"{ROOT}/linux-create/vphone-cli")
ENTITLEMENTS = {"com.apple.managedconfiguration.profiled-access": True,
                "com.apple.managedconfiguration.profiled.set": True}
SCRIPT = f"""
ObjC.use("NSBundle").bundleWithPath_("/System/Library/PrivateFrameworks/ManagedConfiguration.framework").load();
var c = ObjC.use("MCProfileConnection").sharedConnection();
c.setValue_forSetting_(ObjC.use("NSNumber").numberWithInt_({NEVER}), "maxInactivity");
sleep(2);
print(c.effectiveValueForSetting_("maxInactivity"));
"""

parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
parser.add_argument("vm", type=Path)
parser.add_argument("cid", type=int, nargs="?", default=os.environ.get("CID", "3"))
parser.add_argument("--vsock", default=os.environ.get("VSOCK_UDS"), metavar="TARGET")
parser.add_argument("--vc", help="quoted vphone-cli command prefix for re-signing")
args = parser.parse_args()


def set_never():
    r = rpc(args.cid, args.vsock, "script.eval", source=SCRIPT, timeout=60)
    if not r.get("ok"):
        sys.exit(f"the script failed: {r.get('error')} {r.get('output', '')}")
    return int(r["output"].strip().splitlines()[-1]) == NEVER


def wait_for_vphoned(binary_hash):
    for _ in range(60):
        try:
            if request(args.cid, args.vsock, "GET", "/v1/health", timeout=10).get("binary_hash") == binary_hash:
                return
        except (OSError, ValueError):
            pass
        time.sleep(3)
    sys.exit("the guest's vphoned did not come back as the re-signed binary")


if set_never():
    print("Auto-Lock is Never")
    sys.exit()

print("profiled ignored the call: this VM's vphoned lacks ManagedConfiguration's entitlements")
bundle_copy = args.vm / ".vphoned.signed"
if not bundle_copy.is_file():
    sys.exit(f"{bundle_copy} not found: is {args.vm} the VM's folder?")
if args.vc:
    from importlib import import_module
    vc = import_module("restore-tree-mode").command_prefix(args.vc)
elif sys.platform == "win32" and "VC" not in os.environ:
    from importlib import import_module
    vc = import_module("restore-tree-mode").DEFAULT_VC
else:
    vc = [DEFAULT_VC]
with tempfile.TemporaryDirectory(prefix=".vphoned-sign-", dir=args.vm) as tmp:
    ents = os.path.join(tmp, "entitlements.plist")
    with open(ents, "wb") as f:
        plistlib.dump(ENTITLEMENTS, f)
    signed = os.path.join(tmp, "vphoned")
    shutil.copy2(bundle_copy, signed)
    subprocess.run([*vc, "sign", signed, "--entitlements", ents, "--merge", "--identifier", "vphoned"],
                   check=True)
    backup = bundle_copy.with_name(".vphoned.signed.before-mc")
    if not os.path.exists(backup):
        shutil.copy2(bundle_copy, backup)
    print("installing the re-signed vphoned in the guest")
    data = Path(signed).read_bytes()
    want = hashlib.sha256(data).hexdigest()
    request(args.cid, args.vsock, "PUT", "/v1/files/content?path=/var/root/Library/Caches/vphoned.next&mode=755",
            data, content_type="application/octet-stream", timeout=300)
    # Restarting the daemon can close this request before the reply; verify the new hash below.
    try:
        rpc(args.cid, args.vsock, "agent.apply_update", sha256=want, timeout=20)
    except (OSError, ValueError):
        pass
    wait_for_vphoned(want)
    shutil.copy2(signed, bundle_copy)
if not set_never():
    sys.exit("profiled still ignores the call; Auto-Lock is unchanged (set it in Settings)")
print("Auto-Lock is Never")
