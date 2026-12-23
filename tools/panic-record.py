#!/usr/bin/env python3
"""panic-record.py VM: keep the kernel panic record of a stopped VM's nvram.bin from repeating.

XNU writes its panic log there and iOS files it as a crash report at the next boot. Nothing cleared
it afterwards, so one old panic was reported again at every boot. run-vphone.sh runs this before
each start: the first time it saves the text as VM/panic-DATE.txt and leaves the record for iOS to
report; at the start after that it clears the record. Anything that does not look exactly like a
record is left alone.
"""
import os
import struct
import sys
import time
import zlib

AT = 0x1504000                          # the 16 KiB file header, then 0x1500000 of the flash
MAGIC = b"PEEP"                         # start of XNU's embedded panic header
ROOM = 0x80000


def record(data):
    """(length, date or None, text) of the panic record DATA starts with, or None."""
    if len(data) < 0x100 or data[:4] != MAGIC:
        return None
    parts = struct.unpack_from("<4I", data, 0x34)      # panic log offset and length, other log offset and length
    ends = [parts[0] + parts[1], parts[2] + parts[3], struct.unpack_from("<I", data, 0x18)[0]]     # and the whole
    if not 0x40 <= parts[0] < 0x1000 or not parts[1] or max(ends) > ROOM:
        return None
    log = data[parts[0]:ends[0]]
    if b"panic" not in log[:64]:
        return None
    text = log.rstrip(b"\0").decode("utf-8", "replace")
    date = None
    at = text.find("Calendar: 0x")
    if at >= 0:
        try:
            date = int(text[at + 10:].split()[0], 16)
        except ValueError:
            pass
    return max(ends), date, text


def main(vm):
    path = os.path.join(vm, "nvram.bin")
    with open(path, "r+b") as f:
        f.seek(AT)
        found = record(f.read(ROOM))
        if not found:
            return 0
        length, date, text = found
        # Without a date, name it by its content: the same record must get the same name next time.
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(date)) if date else f"{zlib.crc32(text.encode()):08x}"
        name = f"panic-{name}.txt"
        out = os.path.join(vm, name)
        if not os.path.exists(out):
            with open(out, "w") as o:
                o.write(text)
            print(f"the last run ended in a kernel panic, saved to {out}", file=sys.stderr)
            return 0
        f.seek(AT)
        f.write(bytes((length + 4095) & ~4095))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1]))
