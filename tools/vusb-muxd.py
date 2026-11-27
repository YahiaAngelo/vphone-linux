#!/usr/bin/env python3
"""Expose one Warwin RestoreOS or SSH ramdisk to libusbmuxd on loopback."""

import argparse
from collections import deque
import os
import plistlib
import select
import socket
import socketserver
import struct
import sys
import threading
import time
from pathlib import Path

USBIP_VERSION = 0x0111
APPLE_RAMDISKS = (0x12A8, 0x12AC)
RAMDISK_MUX_MTU = 32 * 1024
DEVICE_RECORD = struct.Struct("!256s32sIIIHHHBBBBBB")
SUBMIT = struct.Struct("!IIIIIiiiii8s")
CLIENT_BACKLOG = 4 * 1024 * 1024
CLIENT_WINDOW = 128 * 1024
CLIENT_SLICE = 65536
TRACE = os.environ.get("VPHONE_USB_TRACE") == "1"
CLIENT_HEADER = struct.Struct("<IIII")
USB_TIMEOUT = 5


def recv_exact(sock, size):
    data = bytearray(size)
    view = memoryview(data)
    while view:
        count = sock.recv_into(view)
        if not count:
            raise ConnectionError("peer disconnected")
        view = view[count:]
    return data


def usbip_open(port, operation, payload=b""):
    sock = socket.create_connection(("127.0.0.1", port), USB_TIMEOUT)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.sendall(struct.pack("!HHI", USBIP_VERSION, 0x8000 | operation, 0) + payload)
        version, reply, status = struct.unpack("!HHI", recv_exact(sock, 8))
        if (version, reply, status) != (USBIP_VERSION, operation, 0):
            raise ConnectionError(f"USB/IP operation {operation} failed: {version:#x}/{reply:#x}/{status}")
    except BaseException:
        sock.close()
        raise
    return sock


def ramdisk_record(port):
    with usbip_open(port, 5) as sock:
        count, = struct.unpack("!I", recv_exact(sock, 4))
        if not count:
            return None
        if count != 1:
            raise ConnectionError("expected a USB/IP exporter with one VM")
        raw = recv_exact(sock, DEVICE_RECORD.size)
        record = DEVICE_RECORD.unpack(raw)
        recv_exact(sock, 4 * record[-1])
        if record[5] == 0x05AC and record[6] in APPLE_RAMDISKS:
            return raw
        return None


class UsbipLink:
    """One import with overlapping bulk IN and OUT, consumed on the mux thread."""

    def __init__(self, sock, record, wire):
        self.sock = sock
        self.wire = wire
        self.sequence = 0
        self.pending = {}
        self.completed = {}
        self.read = None
        self.bus, self.address = record[2:4]
        self.device = self.bus << 16 | self.address

    def _submit(self, direction, endpoint, size, data=b"", setup=b"\0" * 8):
        self.sequence = (self.sequence + 1) & 0xFFFFFFFF
        sequence = self.sequence
        self.pending[sequence] = direction, endpoint, size
        self.sock.sendall(SUBMIT.pack(1, sequence, self.device, direction, endpoint,
                                     0, size, 0, 0, 0, setup) + data)
        return sequence

    def _receive(self):
        command, seq, device, direction, ep, status, count, *_ = SUBMIT.unpack(
            recv_exact(self.sock, SUBMIT.size))
        request = self.pending.pop(seq, None)
        if command != 3 or device != self.device or request is None or request[:2] != (direction, ep):
            raise ConnectionError("invalid USB/IP submit reply")
        if not 0 <= count <= request[2] or status and count:
            raise ConnectionError("invalid USB/IP transfer length")
        data = recv_exact(self.sock, count) if direction else b""
        self.completed[seq] = status, count, data

    def _finish(self, sequence, *, blocking):
        while sequence not in self.completed:
            if not blocking and not select.select([self.sock], [], [], 0)[0]:
                return None
            self._receive()
        status, count, data = self.completed.pop(sequence)
        if status:
            raise self.wire.UsbError(status, "USB/IP transfer")
        return count, data

    def reset(self):
        # This Link is created only after USB/IP exporter enumeration, which
        # already issued the guest's reset. Confirm that the import is live.
        self.get_descriptor(1, 0, 18)

    def _control(self, request_type, request, value, index, size):
        setup = struct.pack("<BBHHH", request_type, request, value, index, size)
        seq = self._submit(request_type >> 7, 0, size, setup=setup)
        return self._finish(seq, blocking=True)[1]

    def get_descriptor(self, kind, number, size, language=0):
        data = self._control(0x80, 6, kind << 8 | number, language, size)
        if len(data) < (2 if kind == 3 else size) or data[1] != kind:
            raise ConnectionError("short or malformed USB descriptor")
        if kind == 2:
            offset = 0
            while offset < len(data):
                length = data[offset]
                if length < 2 or offset + length > len(data):
                    raise ConnectionError("malformed configuration descriptor")
                minimum = {2: 9, 4: 9, 5: 7}.get(data[offset + 1], 2)
                if length < minimum:
                    raise ConnectionError("malformed USB configuration entry")
                offset += length
        return data

    def string(self, number):
        languages = self.get_descriptor(3, 0, 255)
        if not number or len(languages) < 4:
            raise ConnectionError("ramdisk did not advertise a USB serial string")
        lang = int.from_bytes(languages[2:4], "little")
        raw = self.get_descriptor(3, number, 255, lang)
        if raw[0] != len(raw) or len(raw) % 2:
            raise ConnectionError("invalid USB string descriptor")
        serial = raw[2:].decode("utf-16-le", errors="replace")
        if not any(c.isprintable() and not c.isspace() for c in serial):
            raise ConnectionError("empty USB serial string")
        return serial

    def set_configuration(self, value):
        self._control(0, 9, value, 0, 0)

    def xfer(self, token, endpoint, data=b"", *, length=0, retries, delay):
        if token == self.wire.USB_TOKEN_IN:
            if self.read is None:
                self.read = self._submit(1, endpoint, length)
            reply = self._finish(self.read, blocking=False)
            if reply is None:
                return self.wire.RET_NAK, b""
            self.read = None
            return self.wire.RET_SUCCESS, reply[1]
        if token != self.wire.USB_TOKEN_OUT:
            raise ValueError("unexpected USB transfer token")
        seq = self._submit(0, endpoint, len(data), data)
        count, _ = self._finish(seq, blocking=True)
        if count != len(data):
            raise ConnectionError("short USB bulk write")
        return self.wire.RET_SUCCESS, b""


class MuxStream:
    """Bounded guest-to-host queue; the USB thread never writes a client socket."""

    def __init__(self):
        self.lock = threading.Lock()
        self.chunks = deque()
        self.queued = 0
        self.drained = 0
        self.ended = False

    def sendall(self, payload):
        # Device._handle_tcp calls this before it ACKs the bytes.
        with self.lock:
            if self.ended or len(payload) > CLIENT_WINDOW - self.queued:
                raise ConnectionError("device exceeded mux receive credit")
            self.chunks.append(memoryview(payload))
            self.queued += len(payload)

    def shutdown(self, _how):
        with self.lock:
            self.ended = True

    def credit(self):
        with self.lock:
            return CLIENT_WINDOW - self.queued, self.drained

    def state(self):
        with self.lock:
            return bool(self.chunks), self.ended

    def write(self, sock):
        with self.lock:
            if not self.chunks:
                return
            chunk = self.chunks[0]
            count = sock.send(chunk)
            if not count:
                raise ConnectionError("client write returned zero")
            if count == len(chunk):
                self.chunks.popleft()
            else:
                self.chunks[0] = chunk[count:]
            self.queued -= count
            self.drained += count


class Client(socketserver.BaseRequestHandler):
    @staticmethod
    def send(sock, tag, plist):
        data = plistlib.dumps(plist)
        sock.sendall(CLIENT_HEADER.pack(CLIENT_HEADER.size + len(data), 1, 8, tag) + data)

    def reply(self, tag, code):
        self.send(self.request, tag, {"MessageType": "Result", "Number": code})

    def handle(self):
        try:
            while True:
                size, version, message, tag = CLIENT_HEADER.unpack(recv_exact(self.request, CLIENT_HEADER.size))
                if not CLIENT_HEADER.size <= size <= 1024 * 1024:
                    return
                data = recv_exact(self.request, size - CLIENT_HEADER.size)
                if (version, message) != (1, 8):
                    self.reply(tag, 6)
                    return
                request = plistlib.loads(data)
                if not isinstance(request, dict):
                    self.reply(tag, 1)
                    return
                kind = request.get("MessageType")
                if kind == "Listen":
                    self.listen(tag)
                    return
                if kind == "ListDevices":
                    with self.server.lock:
                        attached = self.server.attached
                    self.send(self.request, tag, {"DeviceList": [attached] if attached else []})
                elif kind == "Connect":
                    self.connect(tag, request)
                    return
                else:
                    self.reply(tag, 1)
        except (OSError, plistlib.InvalidFileException, ValueError):
            pass

    def listen(self, tag):
        server = self.server
        with server.lock:
            self.reply(tag, 0)
            if server.attached:
                self.send(self.request, 0, server.attached)
            server.listeners.add(self.request)
        try:
            # Only the daemon writes events from here. Wait for EOF from the client.
            self.request.recv(1)
        finally:
            with server.lock:
                server.listeners.discard(self.request)

    def connect(self, tag, request):
        raw = request.get("PortNumber")
        if type(raw) is not int or not 0 < raw <= 65535:
            self.reply(tag, 1)
            return
        with self.server.lock:
            device = self.server.device
            attached = self.server.attached
            if attached is None or request.get("DeviceID") != attached["DeviceID"]:
                self.reply(tag, 2)
                return
            stream = MuxStream()
            conn = device.open(socket.ntohs(raw), stream)
        try:
            if not conn.established.wait(15) or conn.refused:
                self.reply(tag, 3)
                return
            self.reply(tag, 0)
            # The handoff is single-writer: a server-first guest may already
            # have queued raw bytes, but Result always goes to the socket first.
            self.request.setblocking(False)
            self.forward(device, conn, stream)
        finally:
            if not conn.closed:
                device.control.put(("close", conn))
                # The USB side owns the idle deadline for delivering the tail.
                with conn.lock:
                    conn.lock.wait_for(lambda: conn.closed)

    def forward(self, device, conn, stream):
        read_open = True
        while True:
            pending, ended = stream.state()
            if ended and not pending:
                return
            with conn.lock:
                room = min(CLIENT_BACKLOG - len(conn.outgoing), CLIENT_SLICE)
            readers = [self.request] if read_open and not ended and room else []
            writers = [self.request] if pending else []
            if not readers and not writers:
                with conn.lock:
                    conn.lock.wait(0.01)
                continue
            readable, writable, _ = select.select(readers, writers, [], 0.01)
            if writable:
                try:
                    stream.write(self.request)
                except BlockingIOError:
                    pass
            if readable:
                try:
                    data = self.request.recv(room)
                except BlockingIOError:
                    continue
                if not data:
                    read_open = False
                    device.control.put(("close", conn))
                else:
                    with conn.lock:
                        if not conn.closed:
                            conn.outgoing.extend(data)


class Daemon(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, port):
        super().__init__(("127.0.0.1", port), Client)
        self.lock = threading.Lock()
        self.listeners = set()
        self.device = self.attached = None

    def show(self, device, location):
        with self.lock:
            self.device = device
            if device:
                event = self.attached = {
                    "MessageType": "Attached", "DeviceID": location,
                    "Properties": {"ConnectionSpeed": 480000000, "ConnectionType": "USB",
                                   "DeviceID": location, "LocationID": location,
                                   "ProductID": device.product_id, "SerialNumber": device.serial},
                }
            else:
                self.attached = None
                event = {"MessageType": "Detached", "DeviceID": location}
            for sock in tuple(self.listeners):
                # Each listener can have at most a few small events outstanding.
                # Stop publishing to clients that are no longer reading.
                try:
                    if not select.select([], [sock], [], 0)[1]:
                        raise ConnectionError("slow event client")
                    Client.send(sock, 0, event)
                except OSError:
                    self.listeners.discard(sock)
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass


def serve_usb(server, port, wire):
    # Use the 32 KiB AppleUSBDeviceMux transfer size of the vphone-cli reference restore.
    # The pinned Inferno backend defaults to 16 KiB.
    wire.USB_MTU = RAMDISK_MUX_MTU

    class RamdiskDevice(wire.Device):
        def _take_packet(self):
            if len(self.inbound) >= 8:
                length, = struct.unpack_from("!I", self.inbound, 4)
                minimum = 16 if self.version >= 2 else 8
                if not minimum <= length <= RAMDISK_MUX_MTU:
                    raise wire.UsbError(-1, f"invalid mux packet length {length}")
            return super()._take_packet()

        def _send_tcp(self, conn, flags, payload=b""):
            free, conn.advertised_drain = conn.client.credit()
            conn.advertised_window = free >> 8
            header = wire.TCP_HEADER.pack(conn.sport, conn.dport, conn.tx_seq, conn.tx_ack,
                                          5 << 4, flags, conn.advertised_window, 0, 0)
            self._send_packet(wire.MUX_PROTO_TCP, header, payload)
            if TRACE and flags & (wire.TH_SYN | wire.TH_FIN | wire.TH_RST):
                wire.log(f"mux port {conn.dport}: sending flags={flags:#x} "
                         f"sent={conn.tx_seq} acked={conn.tx_acked}")
            conn.tx_seq = (conn.tx_seq + len(payload) + bool(flags & (wire.TH_SYN | wire.TH_FIN))) & 0xFFFFFFFF

        def _flush(self, conn):
            sent = super()._flush(conn)
            free, drained = conn.client.credit()
            if (drained - conn.advertised_drain >= 4096 or
                    not conn.advertised_window and free >= 256):
                self._send_tcp(conn, wire.TH_ACK)
                sent = True
            return sent

        def _handle_tcp(self, body):
            if len(body) < wire.TCP_HEADER.size:
                return
            remote, local, _, _, _, flags, *_ = wire.TCP_HEADER.unpack_from(body)
            with self.table_lock:
                conn = self.connections.get(local)
            if conn is not None and conn.dport != remote:
                return
            previous = conn.tx_acked if conn is not None else None
            super()._handle_tcp(body)
            if conn is not None:
                if conn.closing and conn.tx_acked != previous:
                    conn.close_started = time.monotonic()
                if TRACE and (flags & (wire.TH_SYN | wire.TH_FIN | wire.TH_RST)):
                    wire.log(f"mux port {remote}: flags={flags:#x} sent={conn.tx_seq} acked={conn.tx_acked}")

    while True:
        expected = None
        location = None
        try:
            expected = ramdisk_record(port)
            if expected is not None:
                with usbip_open(port, 3, expected[256:288]) as sock:
                    actual = recv_exact(sock, DEVICE_RECORD.size)
                    if actual != expected:
                        raise ConnectionError("USB/IP device changed during import")
                    sock.settimeout(None)  # The exporter owns the bulk OUT URB deadline.
                    link = UsbipLink(sock, DEVICE_RECORD.unpack(actual), wire)
                    device = RamdiskDevice(link)
                    device.enumerate()
                    device.handshake()
                    location = link.device
                    server.show(device, location)
                    print(f"mux attached {device.product_id:04x} ({device.serial})", flush=True)
                    device.run()
        except (OSError, wire.UsbError) as error:
            if expected is not None:
                print(f"mux USB: {error}", flush=True)
        finally:
            if location is not None:
                server.show(None, location)
        time.sleep(0.25)


def port(value):
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--usbip-port", type=port, required=True)
    parser.add_argument("--port", type=port, required=True, help="usbmuxd client port")
    parser.add_argument("--inferno-mux", type=Path, required=True,
                        help="directory containing the pinned Inferno-iOS muxd.py and tcpusb.py")
    args = parser.parse_args()
    sys.path.insert(0, str(args.inferno_mux.resolve(strict=True)))
    import muxd

    with Daemon(args.port) as server:
        print(f"usbmuxd listening on 127.0.0.1:{args.port}", flush=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            serve_usb(server, args.usbip_port, muxd)
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
