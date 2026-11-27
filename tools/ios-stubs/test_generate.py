"""Focused tests for Mach-O export metadata, with no guest or third-party dependencies."""

from pathlib import Path
from struct import pack
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate import export_symbols, read_image, stub_path, stub_text


def trie(exports):
    end = 2 + sum(len(name) + 3 for name in exports)
    nodes = bytearray((0, len(exports)))
    terminals = bytearray()
    for name, payload in exports.items():
        offset = end + len(terminals)
        nodes += name.encode() + bytes((0, 0x80 | (offset & 127), offset >> 7))
        terminals += bytes((len(payload),)) + payload + b"\0"
    return nodes + terminals


def dylib_command(command, name):
    tail = name.encode() + b"\0"
    tail += bytes(-len(tail) % 8)
    return pack("<6I", command, 24 + len(tail), 24, 0, 0x10203, 0x10000) + tail


class StubTests(unittest.TestCase):
    def test_exports_classes_flags_and_reexports(self):
        name = "/System/Library/Frameworks/Paint.framework/Paint"
        commands = dylib_command(0xD, name) + dylib_command(0x8000001F, "/usr/lib/libcolor.dylib")
        commands += pack("<4I", 0x80000033, 16, 0x3456, 308)
        image = read_image(commands, 3, 0x02000080)
        self.assertEqual(image.export_range, (0x3456, 308))
        exports = trie({"_OBJC_CLASS_$_Paint": b"\0\0", "_OBJC_METACLASS_$_Paint": b"\0\0",
                        "_OBJC_CLASS_$_Lone": b"\0\0", "_weak": b"\x04\0", "_tls": b"\x01\0",
                        "_alias": b"\x08\x01_actual\0"})
        text = stub_text(image, exports)
        for value in (f"install-name: {name}", "current-version: 1.2.3", "arm64-ios, arm64e-ios",
                      "reexported-libraries:", "libraries: [ /usr/lib/libcolor.dylib",
                      "objc-classes: [ \"Paint\"", "symbols: [ _OBJC_CLASS_$_Lone",
                      "weak-symbols: [ _weak", "thread-local-symbols: [ _tls",
                      "reexports:\n  - targets: [ arm64-ios, arm64e-ios ]\n    symbols: [ _alias"):
            self.assertIn(value, text)
        self.assertNotIn("_OBJC_METACLASS_$_Paint", text)

    def test_rejects_malformed_trie(self):
        with self.assertRaisesRegex(ValueError, "child offset"):
            list(export_symbols(b"\0\x01_edge\0\0"))  # child points to the root
        with self.assertRaisesRegex(ValueError, "ULEB128"):
            list(export_symbols(b"\x80"))

    def test_stub_paths(self):
        sdk = Path("SDK")
        self.assertEqual(stub_path(sdk, "/usr/lib/libSystem.B.dylib"), sdk / "usr/lib/libSystem.B.tbd")
        with self.assertRaisesRegex(ValueError, "unsupported"):
            stub_path(sdk, "/usr/lib/../../../../outside.dylib")


if __name__ == "__main__":
    unittest.main()
