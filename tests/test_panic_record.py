"""The stored kernel panic is saved, then cleared at the next start; anything else is left alone."""
import glob
import importlib.util
import os
import struct
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("panic_record", os.path.join(ROOT, "tools", "panic-record.py"))
pr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pr)


def stored(log=b"panic(cpu 1): \"boom\"\n  Calendar: 0x6adf15ae 0x0\n", other=b"other log", offset=0xe1):
    h = bytearray(offset)
    h[:4] = b"PEEP"                     # as in a real nvram.bin, not taken from the tool
    struct.pack_into("<I", h, 0x18, offset + len(log) + len(other) + 0x46)
    struct.pack_into("<4I", h, 0x34, offset, len(log), offset + len(log), len(other))
    return bytes(h) + log + other


class PanicRecord(unittest.TestCase):
    def run_on(self, content, size=pr.AT + pr.ROOM, starts=2):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "nvram.bin")
        with open(path, "wb") as f:
            f.write(b"\xaa" * size)
            f.seek(pr.AT)
            f.write(content)
        for _ in range(starts):
            pr.main(d.name)
        with open(path, "rb") as f:
            return f.read(), glob.glob(os.path.join(d.name, "panic-*.txt"))

    def test_saved_and_cleared(self):
        data, files = self.run_on(stored())
        self.assertEqual(len(files), 1)
        with open(files[0]) as f:
            self.assertIn("boom", f.read())
        self.assertEqual(data[pr.AT:pr.AT + 4096], bytes(4096))
        self.assertEqual(set(data[:pr.AT]) | set(data[pr.AT + 4096:]), {0xaa})

    def test_first_start_leaves_it_for_ios(self):
        for log in (b"panic(cpu 1): x\n  Calendar: 0x6adf15ae 0x0\n", b"panic without a date"):
            data, files = self.run_on(stored(log=log), starts=1)
            self.assertEqual((len(files), data[pr.AT:pr.AT + 4]), (1, b"PEEP"))
            data, files = self.run_on(stored(log=log))
            self.assertEqual((len(files), data[pr.AT:pr.AT + 4]), (1, bytes(4)))

    def test_left_alone(self):
        for bad in (b"", b"\0" * 64, stored(log=b"not one"), stored(offset=0x2000), b"PEEP" + b"\xff" * 300):
            data, files = self.run_on(bad)
            self.assertEqual(files, [])
            self.assertEqual(data[pr.AT:pr.AT + len(bad)], bad)

    def test_short_file(self):
        self.assertEqual(self.run_on(b"", size=1000)[1], [])


if __name__ == "__main__":
    unittest.main()
