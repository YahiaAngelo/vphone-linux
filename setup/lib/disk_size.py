#!/usr/bin/env python3
"""Validate DISK_GIB, the size of a newly created VM disk in GiB.

Both bundle creators (setup/lib/make-bundle.py and tools/new-vm.sh) use this
module so the default and accepted range cannot drift. An existing Disk.img
is never resized by these scripts.

With no argument, the command reads DISK_GIB from the environment and prints
its canonical decimal value. An explicit argument is used instead (which is
useful for tests).
"""
import os
import sys

DEFAULT_DISK_GIB = 64
MIN_DISK_GIB = 1
MAX_DISK_GIB = 2048


def _display(raw: str) -> str:
    return raw if len(raw) <= 40 else raw[:37] + "..."


def parse_disk_gib(raw):
    """Return DISK_GIB as an int, or raise ValueError with a clear diagnostic.

    None means the variable was not set. An explicitly empty value is not
    silently replaced by the default: it is invalid.
    """
    if raw is None:
        return DEFAULT_DISK_GIB
    if not raw.isascii() or not raw.isdigit():
        raise ValueError(
            f"invalid DISK_GIB={_display(raw)!r}: expected a decimal integer "
            f"from {MIN_DISK_GIB} to {MAX_DISK_GIB} (GiB)"
        )
    try:
        gib = int(raw, 10)
    except ValueError:  # e.g. more than Python's 4300-digit conversion limit
        gib = MAX_DISK_GIB + 1
    if not MIN_DISK_GIB <= gib <= MAX_DISK_GIB:
        raise ValueError(
            f"invalid DISK_GIB={_display(raw)!r}: out of range; expected "
            f"{MIN_DISK_GIB}..{MAX_DISK_GIB} GiB"
        )
    return gib


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) > 1:
        print("usage: disk_size.py [DISK_GIB]", file=sys.stderr)
        return 2
    raw = args[0] if args else os.environ.get("DISK_GIB")
    try:
        gib = parse_disk_gib(raw)
    except ValueError as exc:
        print(f"disk_size.py: error: {exc}", file=sys.stderr)
        return 2
    print(gib)
    return 0


if __name__ == "__main__":
    sys.exit(main())
