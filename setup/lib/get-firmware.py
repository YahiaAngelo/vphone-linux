#!/usr/bin/env python3
"""Resolve a pairing's download URLs from vphone-cli's fw catalog.

Usage: get-firmware.py <vphone-cli> <DEVICE> <OSVERSION> [CLOUDOS_LABEL]

Prints one line per image as:  <name>\t<url>\t<size, where known>
  name = the file to cache it as (the .ipsw basename, or a stable
         cloudOS-<build>.ipsw built from the catalog's own cloudOS name)

CLOUDOS_LABEL (e.g. 26.6-23G71, from compatibility.json) names the cloudOS image; without it
the catalog's recommendation is used. Exit 1 when the catalog has no such restore or image."""
import json
import re
import subprocess
import sys

# Restores that an older catalog does not list: the device and iOS version -> name, URL and size.
KNOWN_IOS = {
    ("iPhone19,4", "27.1"): {
        "name": "iOS 27.1",
        "url": "https://updates.cdn-apple.com/2026FallFCS/3f41a447-d8a6-48ae-83ae-056a64f57fd4/"
               "iPhone19,4_27.1_24A94425_Restore.ipsw",
        "size": 12724731538,
    },
}


def catalog(vc, device):
    raw = subprocess.run([vc, "fw", "catalog", "--json", "--device", device],
                         capture_output=True, text=True, timeout=180, check=True).stdout
    return json.loads(raw[raw.index("{"):])


def device_pairings(data, device):
    """The device's own pairings. `pairings` at the top is one device's (`device`), whatever was asked
    for; `devices` has a list for each."""
    for d in data.get("devices") or []:
        if d.get("productType") == device:
            return d.get("pairings") or []
    return data.get("pairings") or [] if data.get("device") in (None, device) else []


def cloudos_images(data):
    """Every cloudOS image of the catalog, by name. They serve every device."""
    lists = [data.get("pairings") or []] + [d.get("pairings") or [] for d in data.get("devices") or []]
    return {c["name"].strip(): c for pairings in lists for p in pairings
            for c in (p.get("recommendedCloudOS"), p.get("matchingCloudOS")) if c and c.get("url")}


def find_cloudos(images, label):
    """The image a label such as 26.6-23G71 names, or None. The catalog calls it "cloudOS 26.6 (23G71)", or
    only "cloudOS 26.4" for the releases it has no build for (26.4-23E5207q)."""
    version, _, build = label.partition("-")
    named = images.get(f"cloudOS {version} ({build})") if build else None
    return named or images.get(f"cloudOS {version}")


def find_ios(pairings, version):
    """The pairing of this iOS version, or None."""
    for p in pairings:
        m = re.match(r"^(?:iOS|iPadOS|watchOS|tvOS|HomePod Software) +(\S+)$", (p.get("ios") or {}).get("name", ""))
        if m and m.group(1) == version:
            return p
    return None


def main() -> int:
    vc, device, ver = sys.argv[1], sys.argv[2], sys.argv[3]
    label = sys.argv[4] if len(sys.argv) > 4 else ""
    data = catalog(vc, device)
    pairing = find_ios(device_pairings(data, device), ver) or {}
    ios = pairing.get("ios") or KNOWN_IOS.get((device, ver))
    if not ios:
        print(f"the fw catalog has no {device} restore of {ver}", file=sys.stderr)
        return 1
    # The label decides. vphone-cli's own recommendation can be another release, and it changes
    # between its versions (3.1.1 recommends 27.2 for iOS 27.0), so never fall back to it silently.
    cloud = find_cloudos(cloudos_images(data), label) if label else pairing.get("recommendedCloudOS")
    if not cloud or not cloud.get("url"):
        print(f"the fw catalog has no cloudOS {label or 'for ' + device + ' ' + ver}", file=sys.stderr)
        return 1

    out = []
    for key, item in (("ios", ios), ("cloudos", cloud)):
        size = item.get("size") or ""
        url = item["url"]
        base = url.rsplit("/", 1)[-1]
        if re.match(r"^(iPhone|iPad|Watch|AppleTV|Audio)", base):
            fname = base
        else:  # cloudOS URLs are opaque CDN hashes
            build = re.search(r"\(([0-9A-Za-z]+)\)", item["name"])
            plain = re.match(r"cloudOS ([0-9A-Za-zb.x]+)$", item["name"].strip())
            if build:
                fname = "cloudOS-%s.ipsw" % build.group(1)
            elif plain:
                fname = "cloudOS-%s.ipsw" % plain.group(1)
            else:
                fname = "cloudOS-unknown-%d.ipsw" % (abs(hash(url)) % 10**8)
        out.append(f"{fname}\t{url}\t{size}")
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
