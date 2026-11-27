"""Parse a real Mach-O with MachOKit and ad hoc sign copies of it with VPhoneSign on Windows.

VPHONE_WINDOWS_MACHOSIGN_PROBE names the built windows-machosign-probe.exe (the
Windows-only executable target of Package.swift); VPHONE_WINDOWS_MACHO_SAMPLE an
arm64 Mach-O with an embedded signature, such as AppleParavirtGPUMetalIOGPUFamily
out of a restored cloudOS system volume. The copies are signed in a scratch
folder under the temporary directory (TMP), and the sample itself is only read.
"""

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.name == "nt" and os.environ.get("VPHONE_WINDOWS_MACHOSIGN_PROBE")
                     and os.environ.get("VPHONE_WINDOWS_MACHO_SAMPLE"),
                     "set VPHONE_WINDOWS_MACHOSIGN_PROBE and VPHONE_WINDOWS_MACHO_SAMPLE")
class MachOSignTests(unittest.TestCase):
    def test_parses_and_ad_hoc_signs_a_copy(self):
        sample = Path(os.environ["VPHONE_WINDOWS_MACHO_SAMPLE"])
        before = hashlib.sha256(sample.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory(prefix="vphone-machosign-test-") as work:
            result = subprocess.run([os.environ["VPHONE_WINDOWS_MACHOSIGN_PROBE"], sample, work],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = result.stdout.splitlines()
            self.assertEqual(lines[-1], "ok")
            self.assertTrue(any(line.startswith("original: CodeDirectory") for line in lines))
            for style in ("ldid", "apple-adhoc"):
                self.assertTrue(any(line.startswith(f"{style}: CodeDirectory") and line.endswith("verified")
                                    for line in lines), result.stdout)
            # The read-only signed copy has to go for the folder to be removed.
            for path in Path(work).rglob("*"):
                if path.is_file():
                    os.chmod(path, 0o666)
        self.assertEqual(hashlib.sha256(sample.read_bytes()).hexdigest(), before)


if __name__ == "__main__":
    unittest.main()
