#!/usr/bin/env python3
"""guest-1x-logo.py CID: give a 1x guest its boot Apple logo.

iOS draws the boot logo from ProgressUI.framework's apple-logo*@2x/@3x~iphone.png. With the
display at 1x (tools/display-scale.py) it looks for 1x images, finds none, and the screen stays
black until the lock screen. This reads each of the guest's own @2x logos through vphoned,
halves it, and writes it back next to it as the 1x image (NAME~iphone.png). Nothing is copied
from outside the guest. Run it once with the VM up; the logo shows from the next boot.

The system volume is mounted read-only, and vphoned has no command runner, so a one-shot
launchd job runs iOS's own `/sbin/mount -u -w /` first (vphoned's environment install does the
same). The job is removed afterwards; the volume goes back to read-only at the next boot."""
import argparse, base64, io, os, struct, sys, time, zlib
from pathlib import Path
try:
    from PIL import Image
except ImportError:
    # The portable Windows Python has no Pillow: the stdlib path below decodes, halves (2x2 box
    # filter) and encodes 8-bit PNGs itself.
    Image = None

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vphoned_client import rpc as call_rpc

DIR = "/System/Library/PrivateFrameworks/ProgressUI.framework"
parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
parser.add_argument("cid", type=int)
parser.add_argument("--vsock", default=os.environ.get("VSOCK_UDS"), metavar="TARGET")
args = parser.parse_args()


def rpc(method, **params):
    try:
        return call_rpc(args.cid, args.vsock, method, **params)
    except ValueError as exc:
        sys.exit(str(exc))


def png_chunks(data):
    pos = 8
    while pos < len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        yield data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]
        pos += 12 + n


def unfilter(raw, w, h, bpp):
    """Undo the PNG row filters of 8-bit samples, bpp bytes per pixel."""
    stride, out, prev = w * bpp, bytearray(), bytearray(w * bpp)
    for y in range(h):
        f, row = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = row[i - bpp] if i >= bpp else 0
            b, c = prev[i], prev[i - bpp] if i >= bpp else 0
            if f == 1: row[i] = (row[i] + a) & 255
            elif f == 2: row[i] = (row[i] + b) & 255
            elif f == 3: row[i] = (row[i] + (a + b) // 2) & 255
            elif f == 4:
                p = a + b - c; pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                row[i] = (row[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        out += row
        prev = row
    return out


def decode_rgba(data):
    """(width, height, RGBA bytes) of an 8-bit non-interlaced PNG, including iOS's CgBI variant
    (Xcode's optimized PNGs: raw deflate data, BGRA pixels, premultiplied alpha)."""
    cgbi, idat = data[12:16] == b"CgBI", b""
    for typ, body in png_chunks(data):
        if typ == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
        elif typ == b"IDAT":
            idat += body
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(ctype)
    if depth != 8 or interlace or channels is None or (cgbi and ctype != 6):
        sys.exit(f"unsupported PNG (depth {depth}, color type {ctype}, interlace {interlace})")
    px = unfilter(zlib.decompress(idat, -15) if cgbi else zlib.decompress(idat), w, h, channels)
    if cgbi:  # BGRA premultiplied -> RGBA straight
        for i in range(0, len(px), 4):
            bl, g, r, al = px[i:i + 4]
            if al:
                r, g, bl = (min(255, v * 255 // al) for v in (r, g, bl))
            px[i:i + 4] = bytes((r, g, bl, al))
        return w, h, bytes(px)
    rgba = bytearray()
    for i in range(0, len(px), channels):
        s = px[i:i + channels]
        rgba += {1: lambda: bytes((s[0], s[0], s[0], 255)), 2: lambda: bytes((s[0], s[0], s[0], s[1])),
                 3: lambda: bytes((*s, 255)), 4: lambda: bytes(s)}[channels]()
    return w, h, bytes(rgba)


def half_png(data):
    """The PNG at half size: Pillow's Lanczos where Pillow is installed, else a 2x2 box filter."""
    if Image is not None:
        # As before: Pillow reads any standard PNG itself; only CgBI needs the decoder above.
        if data[12:16] == b"CgBI":
            w, h, rgba = decode_rgba(data)
            im = Image.frombytes("RGBA", (w, h), rgba)
        else:
            im = Image.open(io.BytesIO(data))
        small = im.resize((max(1, im.width // 2), max(1, im.height // 2)), Image.LANCZOS)
        buf = io.BytesIO()
        small.save(buf, "PNG")
        return small.width, small.height, buf.getvalue()
    w, h, rgba = decode_rgba(data)
    sw, sh = max(1, w // 2), max(1, h // 2)
    out = bytearray()
    for y in range(sh):
        out.append(0)  # filter: none
        r0, r1 = (min(2 * y + d, h - 1) * w * 4 for d in (0, 1))
        for x in range(sw):
            c0, c1 = 8 * x, min(2 * x + 1, w - 1) * 4
            quad = [(r, c) for r in (r0, r1) for c in (c0, c1)]
            alpha = sum(rgba[r + c + 3] for r, c in quad)
            for k in range(3):  # average colour weighted by alpha, as compositing sees it
                out.append(sum(rgba[r + c + k] * rgba[r + c + 3] for r, c in quad) // alpha if alpha else 0)
            out.append(alpha // 4)

    def chunk(typ, body):
        return struct.pack(">I", len(body)) + typ + body + struct.pack(">I", zlib.crc32(typ + body))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", sw, sh, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(out), 9)) + chunk(b"IEND", b""))
    return sw, sh, png


JOB = "/var/root/Library/Caches/vphone-linux-remount-rw.plist"
JOB_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>vphone-linux.remount-rw</string>
<key>ProgramArguments</key><array><string>/sbin/mount</string><string>-u</string><string>-w</string><string>/</string></array>
<key>RunAtLoad</key><true/><key>LaunchOnlyOnce</key><true/>
</dict></plist>
"""


def make_root_writable():
    """True once / takes a write."""
    rpc("files.write", path=JOB, content=JOB_PLIST)
    try:
        rpc("services.load", paths=[JOB])
        # Wait until / takes a write: launchd runs the job when it gets to it, which took longer
        # than a fixed 10 s under slow emulation (the logo write then failed: read-only).
        probe = f"{DIR}/.vphone-linux-rw-probe"
        for _ in range(60):
            time.sleep(2)
            try:
                rpc("files.write", path=probe, content="")
            except SystemExit:
                continue
            rpc("files.remove", path=probe)
            return True
        return False
    finally:
        rpc("services.unload", paths=[JOB], force=True)
        rpc("files.remove", path=JOB)


names = [e["name"] for e in rpc("files.list", path=DIR)["entries"]]
todo = [n for n in names if n.startswith("apple-logo") and n.endswith("@2x~iphone.png")
        and n.replace("@2x~iphone.png", "~iphone.png") not in names]
if todo and not make_root_writable():
    # Cosmetic: without the 1x images the boot screen stays black until the lock screen.
    print("warning: / stayed read-only, so no 1x boot logo was written")
    sys.exit(0)
done = 0
for name in names:
    if not (name.startswith("apple-logo") and name.endswith("@2x~iphone.png")):
        continue
    out = name.replace("@2x~iphone.png", "~iphone.png")
    if out in names:
        print(f"{out}: already there")
        continue
    data = base64.b64decode(rpc("files.read", path=f"{DIR}/{name}", binary=True)["content"])
    width, height, png = half_png(data)
    rpc("files.write", path=f"{DIR}/{out}", content=base64.b64encode(png).decode(), encoding="base64")
    print(f"{out}: {width}x{height} from {name}")
    done += 1
print(f"wrote {done} 1x logo(s); reboot the VM to see the logo")
