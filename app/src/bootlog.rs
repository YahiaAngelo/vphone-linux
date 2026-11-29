//! Reads iBoot and XNU milestones as temporary detail on the active boot line.

use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use crate::ui::Steps;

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
struct BootLog {
    path: Option<PathBuf>,
    pos: u64,
    stage: Option<usize>,
}

impl BootLog {
    fn poll(&mut self) -> Option<&'static str> {
        let mut file = File::open(self.path.as_ref()?).ok()?;
        let len = file.metadata().ok()?.len();
        if len <= self.pos || file.seek(SeekFrom::Start(self.pos)).is_err() {
            return None;
        }
        let mut data = Vec::new();
        file.take(1 << 20).read_to_end(&mut data).ok()?;
        // Leave a partial line for the next poll.
        let end = data.iter().rposition(|&b| b == b'\n')? + 1;
        self.pos += end as u64;
        self.scan(&String::from_utf8_lossy(&data[..end]))
    }

    fn scan(&mut self, text: &str) -> Option<&'static str> {
        let (i, (_, name)) = STAGES.iter().enumerate().skip(self.stage.map_or(0, |i| i + 1))
            .rev().find(|(_, (marker, _))| text.contains(marker))?;
        self.stage = Some(i);
        Some(name)
    }
}

/// Poll only during a fresh boot; `Steps` discards the detail when it finishes the line.
pub struct Follow {
    phone: PathBuf,
    log: BootLog,
    from_start: bool,
    next: Instant,
    pub live: bool,
}

impl Follow {
    /// Do not replay hardware milestones when reconnecting to a running phone.
    pub fn new(phone: &Path, from_start: bool) -> Follow {
        Follow { phone: phone.to_path_buf(), log: BootLog::default(), from_start, next: Instant::now(), live: false }
    }

    /// Call often; reads the console at most twice a second.
    pub fn tick(&mut self, steps: &mut Steps) {
        let now = Instant::now();
        if !self.live || !self.from_start || now < self.next {
            return;
        }
        self.next = now + Duration::from_millis(500);
        let normal = |r: &PathBuf| r.file_name().is_some_and(|n| n.to_string_lossy().starts_with("normal-"));
        if let Some(path) = crate::phone::active_run(&self.phone).filter(normal).map(|run| run.join("qemu.log")) {
            if self.log.path.as_ref() != Some(&path) {
                self.log = BootLog { path: Some(path), ..BootLog::default() };
            }
            if let Some(stage) = self.log.poll() {
                steps.detail(stage);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_latest_new_milestone_replaces_boot_detail() {
        let mut log = BootLog::default();
        assert_eq!(log.scan("==== Start of iBoot serial output\nBSD root: disk0s1\n"), Some(STAGES[2].1));
        assert_eq!(log.scan("BSD root: disk0s1\nreims-vgpu stats: port 0: guest 1.0/s\n"), None);
        assert_eq!(log.scan("mount: found boot container: /dev/disk2\n"), Some(STAGES[4].1));
        assert_eq!(log.scan("End of iBoot serial output\n"), None);
    }
}
