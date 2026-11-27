use crate::wire::{descriptor, invalid, le16};
use std::collections::BTreeMap;
use std::io;
use std::time::{Duration, Instant};

pub const RECORD: usize = 312;
const DEVICE_PATH: &[u8] = b"/sys/devices/platform/vusb/usb1/1-1";
pub const BUS_ID: &[u8] = b"1-1";
pub const CONTROL_TIMEOUT: Duration = Duration::from_secs(5);
pub const STAGE_TIMEOUT: Duration = Duration::from_secs(300);
pub const NAK_DELAY: Duration = Duration::from_millis(1);

pub struct Device {
    pub record: [u8; RECORD],
    pub interfaces: Vec<u8>,
    pub packet_size: [usize; 16],
    pub pci: bool,
}

impl Device {
    pub fn parse(d: &[u8; 18], config: &[u8], number: u32) -> io::Result<Self> {
        if config.len() < 9 || config[1] != 2 {
            return Err(invalid("invalid USB configuration descriptor"));
        }
        let mut interfaces = BTreeMap::new();
        let mut packet_size = [512; 16];
        let mut entries = config;
        while entries.len() >= 2 {
            let size = entries[0] as usize;
            if size < 2 || size > entries.len() {
                return Err(invalid("malformed USB configuration descriptor"));
            }
            match entries[1] {
                4 if size >= 9 => {
                    let entry = [entries[5], entries[6], entries[7], 0];
                    if entries[3] == 0 {
                        interfaces.insert(entries[2], entry);
                    } else {
                        interfaces.entry(entries[2]).or_insert(entry);
                    }
                }
                5 if size >= 7 && entries[2] < 16 => {
                    let packet = le16(&entries[4..]) & 0x7ff;
                    if packet == 0 { return Err(invalid("invalid USB endpoint packet size")); }
                    packet_size[entries[2] as usize] = packet as usize;
                }
                _ => {}
            }
            entries = &entries[size..];
        }
        if interfaces.len() != config[4] as usize {
            return Err(invalid("USB configuration interface count mismatch"));
        }
        let mut record = [0; RECORD];
        record[..DEVICE_PATH.len()].copy_from_slice(DEVICE_PATH);
        record[256..256 + BUS_ID.len()].copy_from_slice(BUS_ID);
        record[288..292].copy_from_slice(&1u32.to_be_bytes());
        record[292..296].copy_from_slice(&number.to_be_bytes());
        record[296..300].copy_from_slice(&3u32.to_be_bytes()); // USB_SPEED_HIGH
        for offset in [0, 2, 4] {
            record[300 + offset..302 + offset].copy_from_slice(&le16(&d[8 + offset..]).to_be_bytes());
        }
        record[306..312].copy_from_slice(&[d[4], d[5], d[6], config[5], d[17], config[4]]);
        let pid = le16(&d[10..]);
        eprintln!("USB device discovered: {:04x}:{pid:04x}, {} interface(s)", le16(&d[8..]), interfaces.len());
        Ok(Self { record, interfaces: interfaces.into_values().flatten().collect(), packet_size,
            pci: matches!(pid, 0x12a8 | 0x12ac) })
    }
}

#[derive(Clone, Copy, Debug)]
pub enum Descriptor {
    Reset,
    Device,
    ConfigHeader,
    Config(u16),
}

impl Descriptor {
    pub fn setup(self) -> Option<[u8; 8]> {
        match self {
            Self::Reset => None,
            Self::Device => Some(descriptor(0x100, 18)),
            Self::ConfigHeader => Some(descriptor(0x200, 9)),
            Self::Config(size) => Some(descriptor(0x200, size)),
        }
    }
}

pub struct Discovery {
    pub next: Descriptor,
    pub device: [u8; 18],
    pub deadline: Instant,
    pub retry: Option<Instant>,
}

impl Discovery {
    pub fn new(deadline: Instant) -> Self {
        Self { next: Descriptor::Reset, device: [0; 18], deadline, retry: None }
    }

    pub fn advance(&mut self, payload: &[u8], number: u32, deadline: Instant) -> io::Result<Option<Device>> {
        self.next = match self.next {
            Descriptor::Reset => Descriptor::Device,
            Descriptor::Device => {
                if payload.len() < 18 || payload[1] != 1 {
                    return Err(invalid("invalid USB device descriptor"));
                }
                self.device.copy_from_slice(&payload[..18]);
                Descriptor::ConfigHeader
            }
            Descriptor::ConfigHeader => {
                if payload.len() < 9 {
                    return Err(invalid("short USB configuration descriptor"));
                }
                let size = le16(&payload[2..]);
                if !(9..=4096).contains(&size) {
                    return Err(invalid("invalid USB configuration length"));
                }
                Descriptor::Config(size)
            }
            Descriptor::Config(size) => {
                let config = payload.get(..size as usize).ok_or_else(|| invalid("short USB configuration"))?;
                return Device::parse(&self.device, config, number).map(Some);
            }
        };
        self.deadline = deadline;
        self.retry = None;
        Ok(None)
    }
}
