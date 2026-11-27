#!/usr/bin/env python3
"""Check native evidence decoding and OCR without connecting to any VM."""
import base64
import importlib
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

sys.dont_write_bytecode = True
TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
evidence = importlib.import_module("windows-evidence")
MARKER = "VPHONE-WINDOWS-OK"


class PpmTest(unittest.TestCase):
    def test_binary_raster_and_header(self):
        # Leading whitespace and '#' belong to the pixels, not to the header.
        raster = b"\n#\xff\x00\x00\x00\xff\xff\xff\x30\x60\x00"
        png = evidence.ppm_png(b"P6\n# QEMU frame\n2 2\n255\r\n" + raster)
        self.assertTrue(png.startswith(evidence.PNG_SIGNATURE))
        self.assertEqual(struct.unpack_from("!II", png, 16), (2, 2))
        length = struct.unpack_from("!I", png, 33)[0]
        self.assertEqual(png[37:41], b"IDAT")
        self.assertEqual(zlib.decompress(png[41:41 + length]), b"\x00" + raster[:6] + b"\x00" + raster[6:])

    def test_truncated_raster(self):
        with self.assertRaisesRegex(ValueError, "raster size"):
            evidence.ppm_png(b"P6\n2 2\n255\n" + b"\0" * 11)

    def test_marker_matching_does_not_drop_letters(self):
        self.assertEqual(evidence.matching_text(MARKER, ["VPHONE \u2013 WINDOWS-OK"]), "VPHONE \u2013 WINDOWS-OK")
        self.assertIsNone(evidence.matching_text(MARKER, ["VPHONE-WIND0WS-OK"]))


@unittest.skipUnless(sys.platform == "win32", "requires Windows PowerShell and built-in OCR")
class WindowsImageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(dir=TOOLS.parent, prefix=".test-windows-evidence-")
        cls.addClassCleanup(scratch.cleanup)
        cls.scratch = Path(scratch.name)
        cls.collector = evidence.Evidence()
        renderer = """
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Drawing
$bitmap = [Drawing.Bitmap]::new(800, 320)
$graphics = [Drawing.Graphics]::FromImage($bitmap)
$font = [Drawing.Font]::new('Arial', 38, [Drawing.FontStyle]::Bold)
$format = [Drawing.StringFormat]::new()
try {
    $graphics.Clear([Drawing.Color]::ForestGreen)
    $bitmap.Save((Join-Path $env:EVIDENCE_TEST_DIR 'blank.png'), [Drawing.Imaging.ImageFormat]::Png)
    $graphics.TextRenderingHint = [Drawing.Text.TextRenderingHint]::AntiAliasGridFit
    $format.Alignment = $format.LineAlignment = [Drawing.StringAlignment]::Center
    $graphics.DrawString($env:EVIDENCE_TEST_MARKER, $font, [Drawing.Brushes]::White,
        [Drawing.RectangleF]::new(0, 0, 800, 320), $format)
    $bitmap.Save((Join-Path $env:EVIDENCE_TEST_DIR 'marker.png'), [Drawing.Imaging.ImageFormat]::Png)
    $bitmap.Save((Join-Path $env:EVIDENCE_TEST_DIR 'marker.jpg'), [Drawing.Imaging.ImageFormat]::Jpeg)
} finally {
    $format.Dispose()
    $font.Dispose()
    $graphics.Dispose()
    $bitmap.Dispose()
}
"""
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                        base64.b64encode(renderer.encode("utf-16le")).decode("ascii")],
                       env=dict(os.environ, EVIDENCE_TEST_DIR=str(cls.scratch), EVIDENCE_TEST_MARKER=MARKER),
                       check=True, timeout=20)

    def test_png_and_jpeg_decode_and_ocr(self):
        for suffix in ("png", "jpg"):
            with self.subTest(suffix=suffix):
                saved = self.scratch / f"decoded-{suffix}.png"
                stats = self.collector.windows_image(self.scratch / f"marker.{suffix}", "-Png", saved)
                self.assertEqual((stats["width"], stats["height"]), (800, 320))
                self.assertGreater(stats["variance"], 1)
                self.assertTrue(saved.read_bytes().startswith(evidence.PNG_SIGNATURE))
                readback = self.collector.windows_image(saved, "-Ocr")
                self.assertEqual(readback["engine"], "Windows.Media.Ocr")
                self.assertEqual(readback["text"], MARKER)

    def test_ppm_converts_to_decodable_png(self):
        source = self.scratch / "converted.ppm.png"
        source.write_bytes(evidence.ppm_png(b"P6\n2 1\n255\n\x00\x00\x00\xff\xff\xff"))
        stats = self.collector.windows_image(source, "-Png", self.scratch / "decoded-ppm.png")
        self.assertEqual((stats["width"], stats["height"], stats["variance"]), (2, 1, 16256.25))

    def test_uniform_rgb_is_not_evidence(self):
        saved = self.scratch / "rejected.png"
        stats = self.collector.windows_image(self.scratch / "blank.png", "-Png", saved)
        self.assertEqual(stats["variance"], 0)
        self.assertFalse(saved.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
