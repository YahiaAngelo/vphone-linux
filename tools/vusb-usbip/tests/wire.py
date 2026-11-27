"""Black-box regressions for the Rust USB/IP exporter: python -B wire.py EXE."""
import contextlib
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time
import unittest

OP = struct.Struct("!HHI")
URB = struct.Struct("!IIIIIIiiii8s")
FRAME = struct.Struct("<IBB")
BUSID = b"1-1".ljust(32, b"\0")
DEVICE = bytes.fromhex("1201000200000040ac05ac12000101020301")
CONFIG = bytes.fromhex("0902200001010080320904000002fffe02000705010200020007058102000200")
ZERO = bytes(8)


def read(sock, size):
    data = bytearray(size)
    remaining = memoryview(data)
    while remaining:
        n = sock.recv_into(remaining)
        if not n:
            raise EOFError(f"wanted {size} bytes, read {size - len(remaining)}")
        remaining = remaining[n:]
    return data


def op(sock, code, payload=b""):
    sock.sendall(OP.pack(0x111, 0x8000 | code, 0) + payload)
    version, reply, status = OP.unpack(read(sock, OP.size))
    assert (version, reply) == (0x111, code), (version, reply)
    return status


def submit(seq, direction, ep, size, payload=b"", setup=ZERO):
    return URB.pack(1, seq, 0x10001, direction, ep, 0, size, 0, 0, 0, setup) + payload


def unlink(seq, target):
    return struct.pack("!6I24x", 2, seq, 0x10001, 0, 0, target)


class WireTests(unittest.TestCase):
    def setUp(self):
        self.resources = self.enterContext(contextlib.ExitStack())
        listener = self.resources.enter_context(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(5)
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            self.addr = reserved.getsockname()
        env = dict(os.environ, VUSB_URB_TIMEOUT="0.12")
        self.proc = self.resources.enter_context(subprocess.Popen(
            [EXE, f"tcp:{listener.getsockname()[1]}", "--port", str(self.addr[1])], env=env,
            stdout=subprocess.DEVNULL,
        ))
        self.resources.callback(self.proc.terminate)
        self.guest = self.resources.enter_context(listener.accept()[0])
        self.guest.settimeout(5)
        self.guest.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def client(self):
        deadline = time.monotonic() + 3
        while True:
            try:
                sock = self.resources.enter_context(socket.create_connection(self.addr, 3))
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return sock
            except ConnectionRefusedError:
                if self.proc.poll() is not None or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)

    def expect_guest(self, typ, ep, data=b""):
        size, actual_ep, actual_typ = FRAME.unpack(read(self.guest, FRAME.size))
        self.assertEqual((actual_typ, actual_ep, read(self.guest, size)), (typ, ep, data))

    def guest_reply(self, code, ep, data=b""):
        self.guest.sendall(FRAME.pack(len(data) + 2, code, ep) + data)

    def discover(self, pid=0x12AC, nak=False, reset_address=0, config=CONFIG):
        self.expect_guest(2, 0)
        if nak:
            self.guest_reply(3, 0)
            self.expect_guest(2, 0)
        self.guest_reply(4, reset_address)
        self.expect_guest(1, 0, bytes.fromhex("8006000100001200"))
        self.guest_reply(1, 0, DEVICE[:10] + pid.to_bytes(2, "little") + DEVICE[12:])
        self.expect_guest(1, 0, bytes.fromhex("8006000200000900"))
        self.guest_reply(1, 0, config[:9])
        self.expect_guest(1, 0, b"\x80\x06\x00\x02\x00\x00" + config[2:4])
        self.guest_reply(1, 0, config)

    def devlist(self):
        with self.client() as sock:
            self.assertEqual(op(sock, 5), 0)
            count, = struct.unpack("!I", read(sock, 4))
            if count:
                record = read(sock, 312)
                return record, read(sock, 4 * record[311])
            return None

    def import_device(self, record):
        sock = self.client()
        self.assertEqual(op(sock, 3, BUSID), 0)
        self.assertEqual(read(sock, 312), record)
        return sock

    def submit_reply(self, sock, seq, direction, ep, size, data=b"", status=0):
        if status < 0:
            status += 1 << 32
        self.assertEqual(URB.unpack(read(sock, URB.size)), (3, seq, 0x10001, direction, ep, status,
                                                          size, 0, 0, 0, ZERO))
        self.assertEqual(read(sock, len(data)), data)

    def test_control_and_overlapping_bulk(self):
        # A reset during initial discovery must reuse the live chardev, not the old descriptor.
        self.expect_guest(2, 0)
        self.guest_reply(6, 0)
        self.discover(nak=True)
        record, interfaces = self.devlist()
        self.assertEqual(struct.unpack("!IIIHH", record[288:304]), (1, 1, 3, 0x05AC, 0x12AC))
        self.assertEqual(interfaces, bytes.fromhex("fffe0200"))
        sock = self.import_device(record)
        with self.client() as busy:
            self.assertEqual(op(busy, 3, BUSID), 1)

        setup = bytes.fromhex("0009010000000000")
        sock.sendall(submit(1, 0, 0, 0, setup=setup))
        self.expect_guest(1, 0, setup)
        self.guest_reply(1, 0)
        self.submit_reply(sock, 1, 0, 0, 0)
        sock.sendall(submit(2, 0, 0, 0, setup=setup))
        self.submit_reply(sock, 2, 0, 0, 0)

        data = bytes(range(256)) * 128
        out = submit(4, 0, 1, len(data), data)
        sock.sendall(submit(3, 1, 1, 8) + out[:70])
        self.expect_guest(1, 0x81)
        # A second DEVLIST can complete while the first connection holds a partial URB.
        self.assertEqual(self.devlist()[0], record)
        sock.sendall(out[70:])
        self.expect_guest(1, 1, data)
        self.guest_reply(1, 1)
        self.submit_reply(sock, 4, 0, 1, len(data))
        self.guest_reply(1, 0x81, b"one USB message")
        self.submit_reply(sock, 3, 1, 1, 8, b"one USB ")
        sock.sendall(submit(5, 1, 1, 8) + submit(6, 0, 1, 0))
        self.submit_reply(sock, 5, 1, 1, 7, b"message")
        self.expect_guest(1, 1)  # required zero-length delimiter
        self.guest_reply(1, 1)
        self.submit_reply(sock, 6, 0, 1, 0)

    def test_timeout_unlink_and_recovery_packets(self):
        self.discover()
        record, _ = self.devlist()
        sock = self.import_device(record)
        sock.sendall(submit(1, 1, 1, 32) + submit(2, 0, 1, 1, b"x"))
        self.expect_guest(1, 0x81)
        self.expect_guest(1, 1, b"x")
        self.submit_reply(sock, 2, 0, 1, 0, status=-110)  # does not time out the pending IN
        sock.sendall(unlink(3, 1))
        self.assertEqual(read(sock, 48), struct.pack("!5Ii24x", 4, 3, 0, 0, 0, -104))
        self.expect_guest(3, 0x81)
        self.guest_reply(5, 0x81)

        self.guest_reply(6, 0)
        self.assertEqual(sock.recv(1), b"")
        self.assertIsNone(self.devlist())
        self.discover(pid=0x1281)
        record, _ = self.devlist()
        self.assertEqual(struct.unpack("!IIIHH", record[288:304]), (1, 2, 3, 0x05AC, 0x1281))
        sock = self.import_device(record)
        data = b"a" * 512 + b"b" * 32
        sock.sendall(submit(4, 0, 1, len(data), data))
        self.expect_guest(1, 1, data[:512])
        self.guest_reply(1, 1)
        self.expect_guest(1, 1, data[512:])
        self.guest_reply(1, 1)
        self.submit_reply(sock, 4, 0, 1, len(data))

    def test_controller_reset_reply_is_not_endpoint_scoped(self):
        self.discover(pid=0x1227)
        dfu, _ = self.devlist()
        with self.import_device(dfu) as sock:
            self.guest_reply(6, 0)
            self.assertEqual(sock.recv(1), b"")
        self.discover(pid=0x1281)
        recovery, _ = self.devlist()
        with self.import_device(recovery) as sock:
            self.guest_reply(6, 0)
            self.assertEqual(sock.recv(1), b"")
        self.assertIsNone(self.devlist())
        with self.client() as unavailable:
            self.assertEqual(op(unavailable, 3, BUSID), 1)
        self.discover(pid=0x1281)
        second_recovery, _ = self.devlist()
        self.assertEqual(struct.unpack("!IIIHH", second_recovery[288:304]), (1, 3, 3, 0x05AC, 0x1281))
        with self.import_device(second_recovery) as sock:
            self.guest_reply(6, 0)
            self.assertEqual(sock.recv(1), b"")
        self.expect_guest(2, 0)
        self.guest_reply(6, 0)  # a new controller reset while discovery is pending
        self.discover(pid=0x12AC, nak=True, reset_address=0x81)
        restoreos, _ = self.devlist()
        self.assertEqual(struct.unpack("!IIIHH", restoreos[288:304]), (1, 4, 3, 0x05AC, 0x12AC))
        with self.client() as wrong_bus:
            self.assertEqual(op(wrong_bus, 3, b"1-2".ljust(32, b"\0")), 1)
        with self.import_device(restoreos) as sock:
            setup = bytes.fromhex("8006000100004000")
            sock.sendall(submit(1, 1, 0, 64, setup=setup))
            self.expect_guest(2, 0)
            self.guest_reply(4, 0x81)
            self.expect_guest(1, 0, setup)
            self.guest_reply(1, 0, DEVICE)
            self.submit_reply(sock, 1, 1, 0, len(DEVICE), DEVICE)

    def test_queued_unlink_and_control_abort_use_distinct_pipes(self):
        self.discover()
        record, _ = self.devlist()
        sock = self.import_device(record)
        setup = bytes.fromhex("8006000100001200")

        def control_in(seq):
            return submit(seq, 1, 0, len(DEVICE), setup=setup)

        sock.sendall(control_in(1) + control_in(2) + unlink(3, 2))
        self.expect_guest(1, 0, setup)
        self.assertEqual(read(sock, 48), struct.pack("!5Ii24x", 4, 3, 0, 0, 0, -104))

        sock.sendall(unlink(4, 1))
        self.assertEqual(read(sock, 48), struct.pack("!5Ii24x", 4, 4, 0, 0, 0, -104))
        self.expect_guest(3, 0x80)
        self.guest_reply(5, 0)  # not the address of the canceled request
        sock.sendall(control_in(5) + submit(6, 1, 1, 8))
        self.expect_guest(1, 0x81)
        self.guest_reply(5, 0x80)
        self.expect_guest(1, 0, setup)
        self.guest_reply(1, 0x80, b"stale data")
        self.guest_reply(3, 0)
        self.expect_guest(1, 0, setup)
        self.guest_reply(2, 0)
        self.submit_reply(sock, 5, 1, 0, 0, status=-32)
        self.guest_reply(0xff, 0x81)
        self.submit_reply(sock, 6, 1, 1, 0, status=-71)
        sock.sendall(unlink(7, 2))
        self.assertEqual(read(sock, 48), struct.pack("!5Ii24x", 4, 7, 0, 0, 0, 0))

    def test_disconnect_and_reimport_drain_old_transfer(self):
        self.discover()
        record, _ = self.devlist()
        with self.import_device(record) as old:
            old.sendall(submit(1, 1, 1, 8))
            self.expect_guest(1, 0x81)
        self.expect_guest(3, 0x81)
        with self.import_device(record) as sock:
            sock.sendall(submit(1, 1, 1, 8))
            self.guest_reply(1, 0x81, b"discard")
            self.guest_reply(5, 0x81)
            self.expect_guest(1, 0x81)
            self.guest_reply(1, 0x81, b"new")
            self.submit_reply(sock, 1, 1, 1, 3, b"new")

    def test_only_mmio_out_splitting_needs_a_nonzero_packet_size(self):
        config = CONFIG[:22] + b"\0\0" + CONFIG[24:]
        self.discover(config=config)
        record, _ = self.devlist()
        with self.import_device(record) as sock:
            sock.sendall(submit(1, 0, 1, 1, b"x"))
            self.expect_guest(1, 1, b"x")
            self.guest_reply(1, 1)
            self.submit_reply(sock, 1, 0, 1, 1)
        self.guest_reply(6, 0)
        self.discover(pid=0x1281, config=config)
        record, _ = self.devlist()
        with self.import_device(record) as sock:
            sock.sendall(submit(1, 0, 1, 1, b"x"))
            self.submit_reply(sock, 1, 0, 1, 0, status=-5)

    def test_guest_disconnect_while_reading_a_frame(self):
        self.discover()
        record, _ = self.devlist()
        with self.import_device(record) as sock:
            self.guest.sendall(struct.pack("<I", 4) + b"\x01")
            self.guest.shutdown(socket.SHUT_WR)
            self.assertEqual(sock.recv(1), b"")
        self.assertEqual(self.proc.wait(timeout=5), 0)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    EXE = Path(sys.argv.pop()).resolve(strict=True)
    unittest.main()
