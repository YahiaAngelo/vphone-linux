#!/usr/bin/env python3
"""guest-get.py CID GUEST_PATH LOCAL_PATH: download a guest file over vsock (vphoned's
GET /v1/files/content), streaming to LOCAL_PATH. Host socket buffer raised as for uploads."""
import sys, urllib.parse

import vphone_vsock

cid, src, dst = int(sys.argv[1]), sys.argv[2], sys.argv[3]
s = vphone_vsock.connect(cid, 120)
s.sendall(f"GET /v1/files/content?path={urllib.parse.quote(src)} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
buf = b""
while b"\r\n\r\n" not in buf:
    c = s.recv(65536)
    if not c: sys.exit("closed before headers")
    buf += c
head, _, rest = buf.partition(b"\r\n\r\n")
status = head.split(b"\r\n")[0]
length = None
for h in head.split(b"\r\n")[1:]:
    k, _, v = h.partition(b":")
    if k.strip().lower() == b"content-length": length = int(v)
if b" 200" not in status: sys.exit(f"{status.decode()} {rest[:200]!r}")
got = len(rest)
with open(dst, "wb") as f:
    f.write(rest)
    while length is None or got < length:
        c = s.recv(1 << 20)
        if not c: break
        f.write(c); got += len(c)
if length is not None and got != length: sys.exit(f"short: {got} of {length}")
print(f"{dst}: {got} bytes")
