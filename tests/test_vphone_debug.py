"""`vphone debug` and `vphone frida` without a phone: the packet rewriter and Frida's package."""
import io
import json
import lzma
import os
import sys
import tarfile
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import vphone_debug as debug  # noqa: E402
import vphone_frida as frida  # noqa: E402
from vphone_guest import GuestError  # noqa: E402


def packet(body):
    return b"$" + body + b"#%02x" % (sum(body) % 256)


class Rewriter(unittest.TestCase):
    def test_untouched(self):
        data = b"+" + packet(b"OK") + b"+" + packet(b"T05thread:1;")
        self.assertEqual(debug.Arm64eRewriter()(data), data)

    def test_subtype(self):
        for before, after in ((b"cputype:100000c;cpusubtype:c;ptrsize:8;", b"cputype:100000c;cpusubtype:2;ptrsize:8;"),
                              (b'{"cpusubtype":12,"x":12}', b'{"cpusubtype":2,"x":12}'),
                              (b'{"cpusubtype":2147483660}', b'{"cpusubtype":2}'),
                              (debug.MACHO12 + b"rest", debug.MACHO2 + b"rest"),
                              (debug.MACHO12.hex().encode() + b"00", debug.MACHO2.hex().encode() + b"00")):
            self.assertEqual(debug.Arm64eRewriter()(packet(before)), packet(after))

    def test_no_compression(self):
        got = debug.Arm64eRewriter()(packet(
            b"PacketSize=20000;SupportedCompressions=lzfse,zlib;DefaultCompressionMinSize=384"))
        self.assertEqual(got, packet(b"PacketSize=20000"))

    def test_split_anywhere(self):
        data = b"+" + packet(b"cpusubtype:c;") + packet(debug.MACHO12) + b"+"
        whole = debug.Arm64eRewriter()(data)
        for size in range(1, len(data)):
            r = debug.Arm64eRewriter()
            self.assertEqual(b"".join(r(data[i:i + size]) for i in range(0, len(data), size)), whole)

    def test_image_list(self):
        body = json.dumps({"images": [{"load_address": 4096, "pathname": "/a", "segments": [
            {"name": "__TEXT", "vmsize": 100}, {"name": "__DATA", "vmsize": 999}]}]})
        escaped = body.encode().replace(b"}", b"}]")          # '}' is the protocol's escape
        with tempfile.TemporaryDirectory() as d:
            debug.Arm64eRewriter(os.path.join(d, "i"))(packet(escaped))
            with open(os.path.join(d, "i")) as f:
                self.assertEqual(json.load(f), [[4096, 100, "/a"]])


class FridaPackage(unittest.TestCase):
    def deb(self, names):
        tar = io.BytesIO()
        with tarfile.open(fileobj=tar, mode="w") as t:
            for n in names:
                info = tarfile.TarInfo("./" + n)
                info.size = 3
                t.addfile(info, io.BytesIO(b"abc"))
        out = b"!<arch>\n"
        for name, body in (("debian-binary", b"2.0"), ("data.tar.xz", lzma.compress(tar.getvalue()))):
            out += f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(body):<10}`\n".encode() + body + b"\n" * (len(body) & 1)
        return out

    def test_files(self):
        self.assertEqual(frida.deb_files(self.deb(frida.FILES)), {n: b"abc" for n in frida.FILES})

    def test_bad_packages(self):
        for data in (b"<html>", self.deb(["other"]), b"!<arch>\n"):
            with self.assertRaises(GuestError):
                frida.deb_files(data)


if __name__ == "__main__":
    unittest.main()
