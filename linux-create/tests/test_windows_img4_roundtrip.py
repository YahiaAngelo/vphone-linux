"""Link Img4tool's Windows build into a probe and round-trip real IMG4 data.

Set VPHONE_WINDOWS_IMG4_BUILD to the SwiftPM scratch path in which the
Img4tool target was built, VPHONE_WINDOWS_IMG4_IM4P to one or more IM4P files
(os.pathsep-separated), and optionally VPHONE_WINDOWS_IMG4_SHSH to an SHSH
blob (plain or gzip plist with ApImg4Ticket) or a raw IM4M.
"""

import gzip
import os
from pathlib import Path
import plistlib
import secrets
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TOOLCHAIN = ROOT / "toolchain"
RUN_SWIFT = TOOLCHAIN / "run-swift.py"
DEPS = ROOT / "build/windows-swift-deps"
OPENSSL = TOOLCHAIN / "msys64/clang64/bin/openssl.exe"
BUILD = os.environ.get("VPHONE_WINDOWS_IMG4_BUILD")


def der_header(data, offset):
    """Return (tag, content offset, content length) of the DER element at offset."""
    tag, first = data[offset], data[offset + 1]
    if first < 0x80:
        return tag, offset + 2, first
    count = first & 0x7F
    return tag, offset + 2 + count, int.from_bytes(data[offset + 2:offset + 2 + count], "big")


def der_children(data, offset):
    _, start, length = der_header(data, offset)
    children, position = [], start
    while position < start + length:
        child = der_header(data, position)
        children.append((position, *child))
        position = child[1] + child[2]
    return children


@unittest.skipUnless(os.name == "nt" and BUILD,
                     "set VPHONE_WINDOWS_IMG4_BUILD to the SwiftPM scratch path that built Img4tool")
class Img4RoundTripTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(prefix="vphone-img4-test-", dir=ROOT / "tmp")
        cls.addClassCleanup(scratch.cleanup)
        cls.root = Path(scratch.name)
        out = Path(BUILD) / "out"
        products = out / "Products/Debug-windows-x86_64"
        maps = out / "Intermediates.noindex/GeneratedModuleMaps-windows-x86_64"
        objects = [o for lib in ("Img4tool", "Img4OpenSSL", "VLCompression")
                   for o in sorted((products / f"{lib}.objlib").glob("*.o"))]
        cls.probe = cls.root / "windows-img4-roundtrip.exe"
        result = subprocess.run(
            [sys.executable, "-B", RUN_SWIFT, "swiftc", "-parse-as-library",
             "-module-name", "Img4Roundtrip", HERE / "windows-img4-roundtrip.swift",
             "-I", products,
             "-Xcc", f"-fmodule-map-file={maps / 'Img4OpenSSL.modulemap'}",
             "-Xcc", f"-fmodule-map-file={maps / 'VLCompression.modulemap'}",
             *objects, "-L", DEPS / "lib", "-lcrypto", "-llzfse", "-lz", "-llzma",
             "-use-ld=lld", "-o", cls.probe],
            capture_output=True, text=True)
        if result.returncode != 0:
            raise AssertionError(f"probe link failed:\n{result.stdout}{result.stderr}")

    def run_probe(self, *arguments):
        env = os.environ.copy()
        env["PATH"] = os.pathsep.join(map(str, (TOOLCHAIN / "swift/runtime", DEPS / "bin", env["PATH"])))
        return subprocess.run([self.probe, *map(str, arguments)], capture_output=True, text=True, env=env)

    def assert_probe(self, *arguments):
        result = self.run_probe(*arguments)
        self.assertEqual(result.returncode, 0, f"{arguments}:\n{result.stdout}{result.stderr}")
        return result.stdout

    def test_im4p_payload_round_trip(self):
        paths = [Path(p) for p in os.environ.get("VPHONE_WINDOWS_IMG4_IM4P", "").split(os.pathsep) if p]
        if not paths:
            self.skipTest("set VPHONE_WINDOWS_IMG4_IM4P to real IM4P files")
        for path in paths:
            with self.subTest(im4p=path.name):
                print(self.assert_probe("im4p", path), end="")

    def test_rejects_non_im4p(self):
        bogus = self.root / "bogus.im4p"
        bogus.write_bytes(b"\x30\x03\x16\x01X")
        self.assertNotEqual(self.run_probe("im4p", bogus).returncode, 0)

    def test_aes_payload_decrypts_through_libcrypto(self):
        plain, cipher = self.root / "plain.bin", self.root / "cipher.bin"
        plain.write_bytes(secrets.token_bytes(4099))
        key, iv = secrets.token_hex(32), secrets.token_hex(16)
        subprocess.run([OPENSSL, "enc", "-aes-256-cbc", "-K", key, "-iv", iv,
                        "-in", plain, "-out", cipher], check=True, capture_output=True)
        self.assert_probe("aes", cipher, plain, iv, key)

    def test_im4m_signature_through_libcrypto(self):
        source = os.environ.get("VPHONE_WINDOWS_IMG4_SHSH")
        if not source:
            self.skipTest("set VPHONE_WINDOWS_IMG4_SHSH to an SHSH blob or IM4M")
        data = Path(source).read_bytes()
        if data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        if not data.startswith(b"\x30"):
            data = plistlib.loads(data)["ApImg4Ticket"]
        im4m = self.root / "ticket.im4m"
        im4m.write_bytes(data)
        self.assert_probe("im4m", im4m, "valid")

        # Flip the last byte of the signed manifest body (children[2]).
        _, _, body_start, body_length = der_children(data, 0)[2]
        tampered = bytearray(data)
        tampered[body_start + body_length - 1] ^= 0x01
        im4m.write_bytes(tampered)
        self.assert_probe("im4m", im4m, "invalid")


if __name__ == "__main__":
    unittest.main()
