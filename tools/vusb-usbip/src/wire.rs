use std::io::{self, IoSlice, Read, Write};
use std::net::TcpStream;
use std::os::windows::io::AsRawSocket;
use std::time::Duration;
use windows_sys::Win32::Networking::WinSock::{
    POLLRDNORM, POLLWRNORM, WSAGetLastError, WSAPOLLFD, WSAPoll,
};

pub const MAX_FRAME: usize = 0x10000;

pub fn invalid(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.into())
}

pub fn be32(bytes: &[u8]) -> u32 {
    u32::from_be_bytes(bytes[..4].try_into().unwrap())
}

pub fn le16(bytes: &[u8]) -> u16 {
    u16::from_le_bytes(bytes[..2].try_into().unwrap())
}

pub fn descriptor(value: u16, length: u16) -> [u8; 8] {
    let [lo, hi] = value.to_le_bytes();
    let [len_lo, len_hi] = length.to_le_bytes();
    [0x80, 6, lo, hi, 0, 0, len_lo, len_hi]
}

pub struct Socket {
    pub stream: TcpStream,
    pub incoming: Vec<u8>,
    filled: usize,
    outgoing: Vec<u8>,
    sent: usize,
}

impl Socket {
    pub fn new(stream: TcpStream) -> io::Result<Self> {
        stream.set_nodelay(true)?;
        stream.set_nonblocking(true)?;
        Ok(Self { stream, incoming: Vec::new(), outgoing: Vec::new(), filled: 0, sent: 0 })
    }

    pub fn poll(&self) -> WSAPOLLFD {
        WSAPOLLFD { fd: self.stream.as_raw_socket() as _,
            events: POLLRDNORM | if self.outgoing.is_empty() { 0 } else { POLLWRNORM }, revents: 0 }
    }

    /// Read exactly one frame boundary without consuming any bytes of the next one.
    pub fn read(&mut self, size: usize) -> io::Result<bool> {
        if self.incoming.len() < size { self.incoming.resize(size, 0); }
        while self.filled < size {
            match self.stream.read(&mut self.incoming[self.filled..size]) {
                Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
                Ok(n) => self.filled += n,
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => return Ok(false),
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(e),
            }
        }
        Ok(true)
    }

    pub fn take(&mut self, replacement: Vec<u8>) -> Vec<u8> {
        let filled = std::mem::take(&mut self.filled);
        let mut frame = std::mem::replace(&mut self.incoming, replacement);
        frame.truncate(filled);
        frame
    }

    pub fn reset(&mut self) {
        self.filled = 0;
    }
    pub fn send(&mut self, header: &[u8], payload: &[u8]) -> io::Result<()> {
        // Keep the normal path allocation-free; only buffer bytes Winsock did not accept.
        let mut written = 0;
        if self.outgoing.is_empty() {
            written = match self.stream.write_vectored(&[IoSlice::new(header), IoSlice::new(payload)]) {
                Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
                Ok(n) => n,
                Err(e) if matches!(e.kind(), io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted) => 0,
                Err(e) => return Err(e),
            };
        }
        if written < header.len() {
            self.outgoing.extend_from_slice(&header[written..]);
        }
        self.outgoing.extend_from_slice(&payload[written.saturating_sub(header.len())..]);
        Ok(())
    }

    pub fn flush(&mut self) -> io::Result<()> {
        while self.sent < self.outgoing.len() {
            match self.stream.write(&self.outgoing[self.sent..]) {
                Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
                Ok(n) => self.sent += n,
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => return Ok(()),
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(e),
            }
        }
        self.outgoing.clear();
        self.sent = 0;
        Ok(())
    }

    pub fn written(&self) -> bool { self.outgoing.is_empty() }
}

pub fn poll(sockets: &mut [WSAPOLLFD], until: Option<Duration>) -> io::Result<()> {
    let milliseconds = until.map_or(-1, |time| time.as_nanos().div_ceil(1_000_000).min(i32::MAX as _) as i32);
    // WSAPoll only accesses the array during this call. Each stream stays alive until it returns.
    if unsafe { WSAPoll(sockets.as_mut_ptr(), sockets.len() as _, milliseconds) } == -1 {
        return Err(io::Error::from_raw_os_error(unsafe { WSAGetLastError() }));
    }
    Ok(())
}
