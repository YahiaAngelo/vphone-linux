"""Run the native IPSW extractor against small local archives on Windows."""

import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo


@unittest.skipUnless(os.name == "nt" and os.environ.get("VPHONE_WINDOWS_IPSW_EXTRACT"),
                     "set VPHONE_WINDOWS_IPSW_EXTRACT to the built Windows executable")
class IPSWExtractionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="vphone-ipsw-test-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.ipsw = self.root / "firmwäre.ipsw"
        self.out = self.root / "new-tree"

    def run_extract(self):
        return subprocess.run([os.environ["VPHONE_WINDOWS_IPSW_EXTRACT"], self.ipsw,
                               self.root, self.out.name], capture_output=True)

    def test_publishes_unicode_and_compressed_payloads(self):
        payload = bytes(range(256)) * 1024
        with ZipFile(self.ipsw, "w", ZIP_DEFLATED) as z:
            z.writestr("Firmware/", b"")
            z.writestr("Firmware/dfu/λ.bin", payload)
            z.writestr("empty", b"", ZIP_STORED)
        result = self.run_extract()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.out / "Firmware/dfu/λ.bin").read_bytes(), payload)
        self.assertEqual((self.out / "empty").read_bytes(), b"")
        self.assertFalse(list(self.root.glob(".vphone-ipsw-*")))

        with ZipFile(self.ipsw, "w") as z:
            z.writestr("Firmware/dfu/λ.bin", b"different")
        self.assertNotEqual(self.run_extract().returncode, 0)
        self.assertEqual((self.out / "Firmware/dfu/λ.bin").read_bytes(), payload)
        self.assertFalse(list(self.root.glob(".vphone-ipsw-*")))

    def test_refuses_nonordinary_members_and_leaves_no_published_tree(self):
        for name in ("../untouched", "dir\\..\\untouched", "file:ads", "NUL.txt", "trailing. ", "double//file"):
            with self.subTest(name=name):
                with ZipFile(self.ipsw, "w") as z:
                    z.writestr("first", b"must never be published by itself")
                    z.writestr(name, b"untrusted member")
                self.assertNotEqual(self.run_extract().returncode, 0)
                self.assertFalse(self.out.exists())
                self.assertFalse((self.root / "untouched").exists())

        link = ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        with ZipFile(self.ipsw, "w") as z:
            z.writestr(link, b"../untouched")
        self.assertNotEqual(self.run_extract().returncode, 0)
        self.assertFalse(self.out.exists())

    def test_refuses_duplicate_ntfs_file_names(self):
        with ZipFile(self.ipsw, "w") as z:
            z.writestr("Firmware/file", b"first")
            z.writestr("Firmware/File", b"second")
        self.assertNotEqual(self.run_extract().returncode, 0)
        self.assertFalse(self.out.exists())

    def test_refuses_bad_crc_before_publishing(self):
        payload = b"member with a unique, CRC-checked payload"
        with ZipFile(self.ipsw, "w", ZIP_STORED) as z:
            z.writestr("file", payload)
        archive = self.ipsw.read_bytes()
        self.ipsw.write_bytes(archive.replace(payload, b"x" + payload[1:], 1))
        self.assertNotEqual(self.run_extract().returncode, 0)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
