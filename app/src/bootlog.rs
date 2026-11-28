//! Follows a booting phone's console (the run's qemu.log: iBoot's and the kernel's serial output)
//! and names the boot stages it reaches, so "Booting iOS" shows what iOS is doing.

use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use crate::ui::{self, Mark, Steps};

/// A console line that marks a stage, and what to call it, in boot order.
const STAGES: [(&str, &str); 8] = [
    ("Start of iBoot serial output", "iBoot, the bootloader, is loading iOS"),
    ("End of iBoot serial output", "iBoot started the iOS kernel"),
    ("BSD root: ", "The kernel found the system disk"),
    ("Darwin Bootstrapper Version", "launchd is starting iOS's system services"),
    ("found boot container", "Mounted the data volume"),
    ("grafting volume", "Attaching Apple's cryptex add-ons"),
    ("apfs is now UN-locked", "The Secure Enclave unlocked the data volume"),
    ("IOMobileFramebufferUserClient", "The display server connected to the GPU"),
];

#[derive(Default)]
pub struct BootLog {
    path: Option<PathBuf>,
    pos: u64,
    reached: [bool; STAGES.len()],
    /// The newest console line worth showing, without its log prefix.
    pub last: String,
    pub lines: u64,
}

/// `com.apple.xpc.launchd|2026-11-28 05:32:46.74 <Notice>: text` → `text`; drops QEMU's own
/// `info:` notes and reims-vgpu's stats lines (not iOS).
fn shown(line: &str) -> Option<&str> {
    let line = line.trim();
    if line.is_empty() || line.starts_with("info:") || line.starts_with("reims-vgpu") || line.starts_with("====") {
        return None;
    }
    let text = match line.split_once(">: ") {
        Some((head, rest)) if head.contains('|') => rest,
        _ => line,
    };
    (text.chars().any(char::is_alphabetic)).then_some(text)
}

impl BootLog {
    pub fn attached(&self) -> bool {
        self.path.is_some()
    }

    /// Follows `run`'s console; `from_start` false skips what it already logged (a phone that
    /// was already running).
    pub fn attach(&mut self, run: &Path, from_start: bool) {
        let path = run.join("qemu.log");
        self.pos = if from_start { 0 } else { std::fs::metadata(&path).map_or(0, |m| m.len()) };
        if !from_start {
            self.reached = [true; STAGES.len()];
        }
        self.path = Some(path);
    }

    /// Reads what the console logged since the last call; returns the stages it newly reached.
    pub fn poll(&mut self) -> Vec<&'static str> {
        let Some(path) = &self.path else { return Vec::new() };
        let Ok(mut file) = File::open(path) else { return Vec::new() };
        let len = file.metadata().map_or(0, |m| m.len());
        if len <= self.pos || file.seek(SeekFrom::Start(self.pos)).is_err() {
            return Vec::new();
        }
        let mut data = Vec::new();
        if file.take(1 << 20).read_to_end(&mut data).is_err() {
            return Vec::new();
        }
        // Up to the last complete line; a partial one is read again next time.
        let end = data.iter().rposition(|&b| b == b'\n').map_or(0, |i| i + 1);
        self.pos += end as u64;
        self.scan(&String::from_utf8_lossy(&data[..end]))
    }

    fn scan(&mut self, text: &str) -> Vec<&'static str> {
        let mut new = Vec::new();
        for line in text.lines() {
            self.lines += 1;
            for (i, (marker, name)) in STAGES.iter().enumerate() {
                if !self.reached[i] && line.contains(marker) {
                    self.reached[i] = true;
                    new.push(*name);
                }
            }
            if let Some(text) = shown(line) {
                self.last = text.to_string();
            }
        }
        new
    }
}

/// Shows a phone's boot in a step list: each stage as a quiet line once it is reached, and,
/// while `live`, the newest console line as the active step's detail.
pub struct Follow {
    phone: PathBuf,
    log: BootLog,
    from_start: bool,
    since: Instant,
    next: Instant,
    shown: String,
    pub live: bool,
}

impl Follow {
    /// `from_start` false: the phone was already running; only new console lines count.
    pub fn new(phone: &Path, from_start: bool) -> Follow {
        let now = Instant::now();
        Follow { phone: phone.to_path_buf(), log: BootLog::default(), from_start, since: now, next: now, shown: String::new(),
                 live: false }
    }

    /// Call often; reads the console at most twice a second.
    pub fn tick(&mut self, steps: &mut Steps) {
        let now = Instant::now();
        if now < self.next {
            return;
        }
        self.next = now + Duration::from_millis(500);
        if !self.log.attached() {
            let normal = |r: &PathBuf| r.file_name().is_some_and(|n| n.to_string_lossy().starts_with("normal-"));
            let Some(run) = crate::phone::active_run(&self.phone).filter(normal) else { return };
            self.log.attach(&run, self.from_start);
            self.since = now;
        }
        for stage in self.log.poll() {
            steps.line(Mark::Quiet, &format!("iOS  {stage}  ({})", ui::elapsed(self.since.elapsed())));
        }
        if self.live && !self.log.last.is_empty() && self.log.last != self.shown {
            self.shown = self.log.last.clone();
            steps.detail(self.shown.clone());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stages_in_console_order_once_each() {
        let mut log = BootLog::default();
        let console = "info: apple-gfx: -display none\n\
                       ======== Start of iBoot serial output. ========\n\
                       ======== End of iBoot serial output. ========\n\
                       BSD root: disk0s1, major 1, minor 1\n\
                       com.apple.xpc.launchd|2026-11-28 05:32:46.740779 <Notice>: Darwin Bootstrapper Version 7.0.0\n\
                       BSD root: disk0s1, major 1, minor 1\n\
                       reims-vgpu stats: port 0: guest 1.0/s\n";
        assert_eq!(log.scan(console), [STAGES[0].1, STAGES[1].1, STAGES[2].1, STAGES[3].1]);
        assert_eq!(log.last, "BSD root: disk0s1, major 1, minor 1");
        assert_eq!(shown("com.apple.xpc.launchd|2026-11-28 05:32:46.74 <Notice>: Darwin Bootstrapper"), Some("Darwin Bootstrapper"));
        assert_eq!(log.lines, 7);
        assert!(log.scan("mount: found boot container: /dev/disk2, data volume: /dev/disk2s2\n").len() == 1);
        assert!(log.scan("BSD root: again\n").is_empty());
    }
}
