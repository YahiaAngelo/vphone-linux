use crate::device::{BUS_ID, CONTROL_TIMEOUT, Descriptor, Device, Discovery, NAK_DELAY, STAGE_TIMEOUT};
use crate::wire::{self, MAX_FRAME, Socket, be32, invalid};
use std::collections::VecDeque;
use std::io;
use std::net::{TcpListener, TcpStream};
use std::os::windows::io::AsRawSocket;
use std::time::{Duration, Instant};
use windows_sys::Win32::Networking::WinSock::{POLLRDNORM, POLLWRNORM, WSAPOLLFD};

const HEADER: usize = 48;
const OP_VERSION: [u8; 2] = [1, 0x11];
const MSG_DATA: u8 = 1;
const MSG_RESET: u8 = 2;
const MSG_ABORT: u8 = 3;
const CODE_DATA: u8 = 1;
const CODE_STALL: u8 = 2;
const CODE_NAK: u8 = 3;
const CODE_RESET: u8 = 4;
const CODE_ABORT: u8 = 5;
const CODE_DRIVER_RESET: u8 = 6;
const ENUMERATION_START: [u8; 8] = [0x80, 6, 0, 1, 0, 0, 64, 0];
const MAX_URB: usize = 16 << 20;
const MAX_PENDING: usize = 256;
const MAX_CLIENTS: usize = 64;

// Replies always carry Linux errno values, including on a Windows host.
const EIO: i32 = -5;
const EINVAL: i32 = -22;
const EPIPE: i32 = -32;
const EPROTO: i32 = -71;
const ECONNRESET: i32 = -104;
const ETIMEDOUT: i32 = -110;

#[derive(PartialEq, Eq)]
enum Phase { Queued, Reset, Transfer }

struct Urb {
    bytes: Vec<u8>,
    phase: Phase,
    deadline: Option<Instant>,
    retry: Option<Instant>,
    offset: usize,
    packet: usize,
}

impl Urb {
    fn seq(&self) -> u32 { be32(&self.bytes[4..]) }
    fn input(&self) -> bool { self.bytes[15] != 0 }
    fn length(&self) -> usize { be32(&self.bytes[24..]) as usize }
    fn setup(&self) -> &[u8] { &self.bytes[40..48] }
    fn abort_address(&self, i: usize) -> u8 { (i as u8 & 15) | if self.input() { 0x80 } else { 0 } }
}

struct Abort {
    address: u8,
    deadline: Instant,
}

#[derive(Default)]
struct Endpoint {
    pending: VecDeque<Urb>,
    abort: Option<Abort>,
    remainder: Vec<u8>,
    consumed: usize,
}

#[derive(PartialEq, Eq)]
enum ClientMode { Operation, BusId, Import, Close }

struct Client { socket: Socket, mode: ClientMode, failed: bool }

impl Client {
    fn op_reply(&mut self, code: u8, status: u8, body: &[u8]) -> io::Result<()> {
        self.socket.send(&[OP_VERSION[0], OP_VERSION[1], 0, code, 0, 0, 0, status], body)
    }
}

struct Bridge {
    guest: Socket,
    guest_length: Option<usize>,
    listener: Option<TcpListener>,
    listen_host: String,
    listen_port: u16,
    clients: Vec<Option<Client>>,
    owner: Option<usize>,
    device: Option<Device>,
    stage_id: u32,
    config: Option<u8>,
    endpoints: [Endpoint; 32],
    buffers: Vec<Vec<u8>>,
    pending: usize,
    discovery: Option<Discovery>,
    rediscover_at: Option<Instant>,
    initial_until: Instant,
    initial_attempts: u8,
    urb_timeout: Duration,
    debug: bool,
}

// Endpoint 0 is bidirectional, but shares a single control pipe on the chardev.
fn slot(ep: u8, input: bool) -> usize { ep as usize + if input && ep != 0 { 16 } else { 0 } }
fn address(i: usize) -> u8 { (i as u8 & 15) | if i >= 16 { 0x80 } else { 0 } }

fn send_guest(guest: &mut Socket, ep: u8, typ: u8, payload: &[u8]) -> io::Result<()> {
    let mut header = [0; 6];
    header[..4].copy_from_slice(&(payload.len() as u32).to_le_bytes());
    header[4] = ep;
    header[5] = typ;
    guest.send(&header, payload)
}

impl Bridge {
    fn new(guest: Socket, listen_host: String, listen_port: u16, urb_timeout: Duration, debug: bool) -> Self {
        let now = Instant::now();
        Self { guest, guest_length: None, listener: None, listen_host, listen_port,
            clients: Vec::new(), owner: None, device: None, stage_id: 0, config: None,
            endpoints: std::array::from_fn(|_| Endpoint::default()), buffers: Vec::new(), pending: 0,
            discovery: None, rediscover_at: Some(now), initial_until: now + STAGE_TIMEOUT,
            initial_attempts: 0, urb_timeout, debug }
    }

    fn start_discovery(&mut self, now: Instant) -> io::Result<()> {
        self.rediscover_at = None;
        self.config = None;
        let timeout = if self.listener.is_none() {
            self.initial_attempts += 1;
            let remaining = self.initial_until.saturating_duration_since(now);
            if remaining.is_zero() || self.initial_attempts > 60 {
                return Err(io::Error::new(io::ErrorKind::TimedOut, "USB device never became ready during initial discovery"));
            }
            if self.initial_attempts == 1 { CONTROL_TIMEOUT.min(remaining) } else { remaining }
        } else { STAGE_TIMEOUT };
        self.discovery = Some(Discovery::new(now + timeout));
        self.send_discovery()
    }

    fn send_discovery(&mut self) -> io::Result<()> {
        let step = self.discovery.as_ref().unwrap().next;
        if self.debug { eprintln!("USB discovery stage {}: sending {step:?}", self.stage_id); }
        match step.setup() {
            Some(setup) => send_guest(&mut self.guest, 0, MSG_DATA, &setup),
            None => send_guest(&mut self.guest, 0, MSG_RESET, &[]),
        }
    }

    fn retry_discovery(&mut self, reason: &str, now: Instant) {
        self.device = None;
        self.discovery = None;
        if self.listener.is_none() {
            eprintln!("USB {reason} during initial discovery (attempt {}); retrying", self.initial_attempts);
            self.rediscover_at = Some((now + Duration::from_secs(1)).min(self.initial_until));
        } else {
            eprintln!("waiting for the next stage's device ({reason})");
            self.rediscover_at = Some(now + Duration::from_millis(200));
        }
    }

    fn discovery_reply(&mut self, code: u8, payload: &[u8], now: Instant) -> io::Result<()> {
        let d = self.discovery.as_mut().unwrap();
        let reset = matches!(d.next, Descriptor::Reset);
        if reset && code != CODE_RESET && code != CODE_NAK || !reset && code == CODE_RESET {
            return Ok(());
        }
        if code == CODE_NAK {
            d.retry = Some(now + NAK_DELAY);
            return Ok(());
        }
        let mut deadline = now + CONTROL_TIMEOUT;
        if self.listener.is_none() { deadline = deadline.min(self.initial_until); }
        let result = match code {
            CODE_DATA | CODE_RESET => d.advance(payload, 1 + self.stage_id % 127, deadline),
            CODE_STALL => Err(invalid("USB discovery stalled")),
            _ => Err(invalid(format!("unexpected vusb response code {code}"))),
        };
        match result {
            Ok(Some(device)) => {
                self.device = Some(device);
                self.discovery = None;
                Ok(())
            }
            Ok(None) => self.send_discovery(),
            Err(e) if self.listener.is_some() => {
                self.retry_discovery(&e.to_string(), now);
                Ok(())
            }
            Err(e) => Err(e),
        }
    }

    fn recycle(&mut self, mut buf: Vec<u8>) {
        if self.buffers.len() < 8 && buf.capacity() <= 2 * MAX_FRAME {
            buf.clear();
            self.buffers.push(buf);
        }
    }

    fn remove_client(&mut self, i: usize) -> io::Result<()> {
        self.clients[i] = None;
        if self.owner != Some(i) { return Ok(()); }
        self.owner = None;
        for i in 0..self.endpoints.len() {
            let mut ep = std::mem::take(&mut self.endpoints[i]);
            let active = ep.pending.front().filter(|u| u.phase != Phase::Queued)
                .map(|u| u.abort_address(i));
            self.pending -= ep.pending.len();
            for urb in ep.pending.drain(..) { self.recycle(urb.bytes); }
            if let Some(address) = active.filter(|_| self.device.is_some()) {
                send_guest(&mut self.guest, address, MSG_ABORT, &[])?;
                ep.abort = Some(Abort { address, deadline: Instant::now() + CONTROL_TIMEOUT });
            }
            self.endpoints[i] = ep;
        }
        Ok(())
    }

    fn detach(&mut self, now: Instant) -> io::Result<()> {
        eprintln!("guest re-initialised its USB controller: device unplugged");
        if self.listener.is_some() && self.device.is_some() { self.stage_id += 1; }
        self.device = None;
        if let Some(i) = self.owner { self.remove_client(i)?; }
        for ep in &mut self.endpoints {
            ep.remainder.clear();
            ep.consumed = 0;
            ep.abort = None;
        }
        // Further resets while waiting to rediscover describe the same unpublished
        // transition. Only restart the delay if a discovery was already in flight.
        if self.rediscover_at.is_none() { self.retry_discovery("guest driver reset", now); }
        Ok(())
    }

    fn reply(&mut self, header: &[u8], payload: &[u8]) {
        if let Some(client) = self.owner.and_then(|i| self.clients[i].as_mut()) {
            if !client.failed && client.socket.send(header, payload).is_err() { client.failed = true; }
        }
    }

    fn complete(&mut self, endpoint: &mut Endpoint, status: i32, data: &[u8], out_count: usize) {
        let urb = endpoint.pending.pop_front().unwrap();
        let mut reply: [u8; HEADER] = urb.bytes[..HEADER].try_into().unwrap();
        reply[..4].copy_from_slice(&3u32.to_be_bytes());
        reply[20..24].copy_from_slice(&status.to_be_bytes());
        let actual = if status != 0 { 0 } else if urb.input() { data.len() } else { out_count };
        reply[24..28].copy_from_slice(&(actual as u32).to_be_bytes());
        reply[36..].fill(0);
        self.reply(&reply, if urb.input() && status == 0 { data } else { &[] });
        self.pending -= 1;
        self.recycle(urb.bytes);
    }

    fn send_urb(&mut self, i: usize, urb: &Urb) -> io::Result<()> {
        if urb.phase == Phase::Reset { return send_guest(&mut self.guest, 0, MSG_RESET, &[]); }
        let data = if i == 0 {
            &urb.bytes[40..]
        } else if urb.input() { &[] } else {
            &urb.bytes[HEADER + urb.offset..HEADER + urb.offset + urb.packet]
        };
        send_guest(&mut self.guest, address(i), MSG_DATA, data)
    }

    fn start_transfer(&mut self, i: usize, urb: &mut Urb, now: Instant) -> io::Result<()> {
        urb.phase = Phase::Transfer;
        urb.retry = None;
        urb.deadline = if i == 0 { Some(now + CONTROL_TIMEOUT) } else if urb.input() { None }
            else { Some(now + self.urb_timeout) };
        let remaining = urb.length() - urb.offset;
        urb.packet = if i == 0 || urb.input() || self.device.as_ref().unwrap().pci { remaining }
            else { remaining.min(self.device.as_ref().unwrap().packet_size[i]) };
        self.send_urb(i, urb)
    }

    fn kick(&mut self, i: usize, endpoint: &mut Endpoint, now: Instant) -> io::Result<()> {
        while endpoint.abort.is_none() {
            let Some(urb) = endpoint.pending.front_mut() else { break; };
            if urb.phase != Phase::Queued { break; }
            let length = urb.length();
            let input = urb.input();
            if self.debug { eprintln!("URB {}: ep {} dir {} len {length}", urb.seq(), i & 15, if input { "in" } else { "out" }); }
            if i == 0 {
                if input != (urb.setup()[0] & 0x80 != 0) {
                    self.complete(endpoint, EINVAL, &[], 0);
                    continue;
                }
                if urb.setup() == ENUMERATION_START {
                    urb.phase = Phase::Reset;
                    urb.deadline = Some(now + CONTROL_TIMEOUT);
                    self.send_urb(i, urb)?;
                    break;
                }
                if urb.setup()[..2] == [0, 9] && (urb.setup()[2] == 0 || Some(urb.setup()[2]) == self.config) {
                    // Cycling the same configuration through zero panics recovery iBoot.
                    self.complete(endpoint, 0, &[], length);
                    continue;
                }
            } else if input && endpoint.consumed < endpoint.remainder.len() {
                let mut data = std::mem::take(&mut endpoint.remainder);
                let end = (endpoint.consumed + length).min(data.len());
                self.complete(endpoint, 0, &data[endpoint.consumed..end], 0);
                endpoint.consumed = end;
                if end == data.len() {
                    data.clear();
                    endpoint.consumed = 0;
                }
                endpoint.remainder = data;
                continue;
            }
            let on_wire = if i == 0 { urb.bytes.len() - 40 }
                else if input { 0 }
                else if self.device.as_ref().unwrap().pci { length }
                else {
                    let size = self.device.as_ref().unwrap().packet_size[i];
                    if length != 0 && size == 0 {
                        self.complete(endpoint, EIO, &[], 0);
                        continue;
                    }
                    length.min(size)
                };
            if on_wire > MAX_FRAME - 6 {
                self.complete(endpoint, EIO, &[], 0);
                continue;
            }
            self.start_transfer(i, urb, now)?;
            break;
        }
        Ok(())
    }

    fn endpoint_reply(&mut self, i: usize, ep: &mut Endpoint, code: u8, addr: u8, data: &[u8], now: Instant) -> io::Result<()> {
        if code == CODE_ABORT {
            if ep.abort.as_ref().is_some_and(|abort| abort.address == addr) {
                ep.abort = None;
                return self.kick(i, ep, now);
            }
            return Ok(());
        }
        let Some(urb) = ep.pending.front_mut() else { return Ok(()); };
        if ep.abort.is_some() || urb.phase == Phase::Queued { return Ok(()); }
        if code == CODE_NAK {
            urb.retry = Some(now + NAK_DELAY);
            return Ok(());
        }
        if urb.phase == Phase::Reset {
            if code == CODE_RESET {
                self.config = None;
                return self.start_transfer(i, urb, now);
            }
            return Ok(());
        }
        if code == CODE_RESET { return Ok(()); }
        if code != CODE_DATA {
            self.complete(ep, if code == CODE_STALL { EPIPE } else { EPROTO }, &[], 0);
        } else if urb.input() {
            let count = urb.length().min(data.len());
            if i != 0 && count < data.len() {
                ep.remainder.clear();
                ep.remainder.extend_from_slice(&data[count..]);
                ep.consumed = 0;
            }
            self.complete(ep, 0, &data[..count], 0);
        } else {
            let length = urb.length();
            urb.offset += urb.packet;
            if i != 0 && urb.offset < length { return self.start_transfer(i, urb, now); }
            if i == 0 && urb.setup()[..2] == [0, 9] { self.config = Some(urb.setup()[2]); }
            self.complete(ep, 0, &[], length);
        }
        self.kick(i, ep, now)
    }

    fn guest_ready(&mut self) -> io::Result<()> {
        self.guest.flush()?;
        // Bound one drain pass so a hot producer cannot starve clients and timers.
        for _ in 0..128 {
            let size = if let Some(size) = self.guest_length { size } else {
                if !self.guest.read(4)? { return Ok(()); }
                let size = u32::from_le_bytes(self.guest.incoming[..4].try_into().unwrap()) as usize;
                self.guest.reset();
                if size == 0 { continue; }
                if !(2..=MAX_FRAME).contains(&size) { return Err(invalid(format!("invalid vusb response length {size}"))); }
                self.guest_length = Some(size);
                size
            };
            if !self.guest.read(size)? { return Ok(()); }
            self.guest_length = None;
            // Keep the guest's receive buffer between transfers.
            let data = self.guest.take(Vec::new());
            let code = data[0];
            let addr = data[1];
            let now = Instant::now();
            if self.debug && self.discovery.is_some() {
                eprintln!("USB discovery stage {}: received code {code}, address {addr:#04x}, {} bytes",
                          self.stage_id, data.len() - 2);
            }
            if code == CODE_DRIVER_RESET {
                self.detach(now)?;
            } else if self.discovery.is_some() && (code == CODE_RESET || addr == 0 && code != CODE_ABORT) {
                self.discovery_reply(code, &data[2..], now)?;
            } else if code == CODE_RESET
                || addr & 0x70 == 0 && (code == CODE_ABORT || self.owner.is_some() && addr != 0x80)
            {
                // Controller reset ACKs can carry any address. Other control
                // responses use address 0, but an abort ACK matches its direction.
                let i = if code == CODE_RESET { 0 } else { slot(addr & 15, addr & 0x80 != 0) };
                let mut ep = std::mem::take(&mut self.endpoints[i]);
                self.endpoint_reply(i, &mut ep, code, addr, &data[2..], now)?;
                self.endpoints[i] = ep;
            }
            self.guest.incoming = data;
            self.guest.reset();
        }
        Ok(())
    }

    fn unlink(&mut self, command: &[u8], now: Instant) -> io::Result<()> {
        let target = be32(&command[20..]);
        let mut found = None;
        for (i, ep) in self.endpoints.iter_mut().enumerate() {
            if let Some(index) = ep.pending.iter().position(|urb| urb.seq() == target) {
                let urb = ep.pending.remove(index).unwrap();
                found = Some((i, urb));
                break;
            }
        }
        let mut reply = [0; HEADER];
        reply[..4].copy_from_slice(&4u32.to_be_bytes());
        reply[4..8].copy_from_slice(&command[4..8]);
        if found.is_some() { reply[20..24].copy_from_slice(&ECONNRESET.to_be_bytes()); }
        self.reply(&reply, &[]);
        if let Some((i, urb)) = found {
            self.pending -= 1;
            if urb.phase != Phase::Queued {
                let address = urb.abort_address(i);
                send_guest(&mut self.guest, address, MSG_ABORT, &[])?;
                self.endpoints[i].abort = Some(Abort { address, deadline: now + CONTROL_TIMEOUT });
            }
            self.recycle(urb.bytes);
        }
        Ok(())
    }

    fn service_client(&mut self, i: usize, now: Instant) -> io::Result<()> {
        let mut c = self.clients[i].take().unwrap();
        let mut submit = None;
        let mut unlink = None;
        let result = (|| -> io::Result<()> {
            c.socket.flush()?;
            if c.failed || c.mode == ClientMode::Close { return Ok(()); }
            if c.mode == ClientMode::Operation {
                if !c.socket.read(8)? { return Ok(()); }
                let header = &c.socket.incoming;
                if header[..2] != OP_VERSION || be32(&header[4..]) != 0 { return Err(invalid("bad USB/IP operation header")); }
                match u16::from_be_bytes(header[2..4].try_into().unwrap()) {
                    0x8005 => {
                        if let Some(d) = &self.device {
                            c.op_reply(5, 0, &[0, 0, 0, 1])?;
                            c.socket.send(&d.record, &d.interfaces)?;
                        } else { c.op_reply(5, 0, &[0, 0, 0, 0])?; }
                        c.mode = ClientMode::Close;
                    }
                    0x8003 => c.mode = ClientMode::BusId,
                    _ => return Err(invalid("unsupported USB/IP operation")),
                }
                c.socket.reset();
            }
            if c.mode == ClientMode::BusId {
                if !c.socket.read(32)? { return Ok(()); }
                let bus = c.socket.incoming[..32].split(|b| *b == 0).next().unwrap();
                let d = self.device.as_ref().filter(|_| bus == BUS_ID && self.owner.is_none());
                if let Some(d) = d {
                    c.op_reply(3, 0, &d.record)?;
                    self.owner = Some(i);
                    c.mode = ClientMode::Import;
                } else {
                    c.op_reply(3, 1, &[])?;
                    c.mode = ClientMode::Close;
                }
                c.socket.reset();
            }
            if c.mode == ClientMode::Import && c.socket.read(HEADER)? {
                let header = &c.socket.incoming;
                match be32(header) {
                    1 => {
                        let length = be32(&header[24..]) as usize;
                        let direction = be32(&header[12..]);
                        let ep = be32(&header[16..]);
                        if length > MAX_URB || direction > 1 || ep > 15 || self.pending >= MAX_PENDING {
                            return Err(invalid("invalid or excessive USB/IP submissions"));
                        }
                        if direction == 0 && !c.socket.read(HEADER + length)? { return Ok(()); }
                        submit = Some((slot(ep as u8, direction != 0), c.socket.take(self.buffers.pop().unwrap_or_default())));
                    }
                    2 => {
                        unlink = Some(<[u8; HEADER]>::try_from(&header[..HEADER]).unwrap());
                        c.socket.reset();
                    }
                    _ => return Err(invalid("unsupported USB/IP command")),
                }
            }
            Ok(())
        })();
        let drop = c.failed || (c.mode == ClientMode::Close && c.socket.written()) || result.is_err();
        if let Err(e) = result {
            if !matches!(e.kind(), io::ErrorKind::UnexpectedEof | io::ErrorKind::ConnectionReset | io::ErrorKind::ConnectionAborted) {
                eprintln!("USB/IP client error: {e}");
            }
        }
        if drop { return self.remove_client(i); }
        self.clients[i] = Some(c);
        if let Some((i, bytes)) = submit {
            self.pending += 1;
            let mut ep = std::mem::take(&mut self.endpoints[i]);
            ep.pending.push_back(Urb { bytes, phase: Phase::Queued, deadline: None, retry: None, offset: 0, packet: 0 });
            self.kick(i, &mut ep, now)?;
            self.endpoints[i] = ep;
        }
        if let Some(command) = unlink { self.unlink(&command, now)?; }
        Ok(())
    }

    fn next_timer(&mut self, now: Instant) -> io::Result<Option<Duration>> {
        if self.rediscover_at.is_some_and(|t| now >= t) { self.start_discovery(now)?; }
        if let Some(d) = self.discovery.as_mut() {
            if now >= d.deadline { self.retry_discovery("device not ready", now); }
            else if d.retry.is_some_and(|t| now >= t) {
                d.retry = None;
                self.send_discovery()?;
            }
        }
        let mut next = self.rediscover_at;
        let mut sooner = |candidate: Option<Instant>| {
            if let Some(candidate) = candidate { next = Some(next.map_or(candidate, |n| n.min(candidate))); }
        };
        if let Some(d) = &self.discovery { sooner(Some(d.deadline)); sooner(d.retry); }
        for i in 0..self.endpoints.len() {
            let ep = &self.endpoints[i];
            let timer = ep.pending.front().is_some_and(|urb| [urb.deadline, urb.retry].into_iter().flatten().any(|t| now >= t));
            if timer || ep.abort.as_ref().is_some_and(|a| now >= a.deadline) {
                let mut ep = std::mem::take(&mut self.endpoints[i]);
                if ep.abort.as_ref().is_some_and(|a| now >= a.deadline) { ep.abort = None; }
                if let Some(urb) = ep.pending.front_mut() {
                    if urb.deadline.is_some_and(|t| now >= t) { self.complete(&mut ep, ETIMEDOUT, &[], 0); }
                    else if urb.retry.is_some_and(|t| now >= t) {
                        urb.retry = None;
                        self.send_urb(i, urb)?;
                    }
                }
                self.kick(i, &mut ep, now)?;
                self.endpoints[i] = ep;
            }
            let ep = &self.endpoints[i];
            sooner(ep.abort.as_ref().map(|a| a.deadline));
            if let Some(urb) = ep.pending.front() { sooner(urb.deadline); sooner(urb.retry); }
        }
        Ok(next.map(|t| t.saturating_duration_since(now)))
    }

    fn run(&mut self) -> io::Result<()> {
        let mut sockets = Vec::new();
        let mut client_slots = Vec::new();
        loop {
            for i in 0..self.clients.len() {
                if self.clients[i].as_ref().is_some_and(|c| c.failed) { self.remove_client(i)?; }
            }
            let timeout = self.next_timer(Instant::now())?;
            if self.listener.is_none() && self.device.is_some() {
                let listener = TcpListener::bind((self.listen_host.as_str(), self.listen_port))?;
                listener.set_nonblocking(true)?;
                eprintln!("USB/IP listening on {}:{} (busid 1-1)", self.listen_host, self.listen_port);
                self.listener = Some(listener);
            }
            sockets.clear();
            client_slots.clear();
            sockets.push(self.guest.poll());
            let listener_index = self.listener.as_ref().map(|s| {
                sockets.push(WSAPOLLFD { fd: s.as_raw_socket() as _, events: POLLRDNORM, revents: 0 });
                1
            });
            let client_index = sockets.len();
            for i in 0..self.clients.len() {
                if let Some(c) = &self.clients[i] {
                    let mut p = c.socket.poll();
                    if c.mode == ClientMode::Close { p.events = POLLWRNORM; }
                    sockets.push(p);
                    client_slots.push(i);
                }
            }
            wire::poll(&mut sockets, timeout)?;
            if sockets[0].revents != 0 {
                match self.guest_ready() {
                    Ok(()) => (),
                    Err(e) if self.listener.is_some() && matches!(e.kind(),
                        io::ErrorKind::UnexpectedEof | io::ErrorKind::ConnectionReset |
                        io::ErrorKind::ConnectionAborted | io::ErrorKind::BrokenPipe) => return Ok(()),
                    Err(e) => return Err(e),
                }
            }
            let now = Instant::now();
            for (&i, p) in client_slots.iter().zip(&sockets[client_index..]) {
                if p.revents != 0 && self.clients[i].is_some() { self.service_client(i, now)?; }
            }
            if let Some(i) = listener_index {
                if sockets[i].revents != 0 {
                    let listener = self.listener.as_ref().unwrap();
                    // Limit admission each turn, including dropped connections when full.
                    for _ in 0..16 {
                        match listener.accept() {
                            Ok((stream, _)) => {
                                let hole = self.clients.iter().position(Option::is_none);
                                if hole.is_some() || self.clients.len() < MAX_CLIENTS {
                                    let c = Some(Client { socket: Socket::new(stream)?, mode: ClientMode::Operation, failed: false });
                                    if let Some(i) = hole { self.clients[i] = c; } else { self.clients.push(c); }
                                }
                            }
                            Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                            Err(e) => return Err(e),
                        }
                    }
                }
            }
        }
    }
}

pub fn run(chardev: &str, host: String, port: u16) -> io::Result<()> {
    let guest_port = chardev.strip_prefix("tcp:").and_then(|s| s.parse::<u16>().ok())
        .ok_or_else(|| invalid("Windows chardev must be tcp:PORT on 127.0.0.1"))?;
    let urb_timeout = match std::env::var("VUSB_URB_TIMEOUT") {
        Ok(s) => s.parse::<f64>().ok().and_then(|n| Duration::try_from_secs_f64(n).ok())
            .ok_or_else(|| invalid("invalid VUSB_URB_TIMEOUT"))?,
        Err(_) => Duration::from_secs(30),
    };
    let debug = std::env::var_os("VUSB_DEBUG").is_some_and(|s| !s.is_empty());
    let guest = Socket::new(TcpStream::connect(("127.0.0.1", guest_port))?)?;
    Bridge::new(guest, host, port, urb_timeout, debug).run()
}
