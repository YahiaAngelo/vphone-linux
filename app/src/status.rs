//! The live status of a running phone: QEMU's CPU and memory (from its process), the guest's
//! frame rate, worst frame gap and GPU time per frame (reims-vgpu's `REIMS_VGPU_STATS` lines in
//! the run's qemu.log), the whole PC's CPU and memory, and uptime.

use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime};

use windows_sys::Win32::Foundation::{CloseHandle, FILETIME, HANDLE, WAIT_TIMEOUT};
use windows_sys::Win32::System::ProcessStatus::{K32GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS};
use windows_sys::Win32::System::SystemInformation::{GlobalMemoryStatusEx, MEMORYSTATUSEX};
use windows_sys::Win32::System::Threading::{
    GetProcessTimes, GetSystemTimes, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE,
    WaitForSingleObject,
};

/// A stats line older than this means the run has no stats (started without REIMS_VGPU_STATS).
const STALE: Duration = Duration::from_secs(4);
const MARK: &str = "reims-vgpu stats: port 0: guest ";

struct Process(HANDLE);

impl Drop for Process {
    fn drop(&mut self) {
        unsafe { CloseHandle(self.0) };
    }
}

/// One `REIMS_VGPU_STATS` line: the guest's frames per second, its longest gap between frames,
/// and the window's average GPU time per frame.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Frames {
    pub fps: f64,
    pub gap_ms: Option<f64>,
    pub gpu_ms: Option<f64>,
}

pub struct Sample {
    pub cpu_percent: Option<f64>,
    /// QEMU's CPU time in whole cores (1.0 = one logical processor busy).
    pub cpu_cores: Option<f64>,
    pub memory_bytes: Option<u64>,
    pub frames: Option<Frames>,
    /// The whole PC: CPU busy percent, and physical memory in use and installed.
    pub host_cpu_percent: Option<f64>,
    pub host_memory: Option<(u64, u64)>,
    pub cpus: usize,
    pub uptime: Duration,
}

pub struct Watch {
    run: PathBuf,
    process: Option<Process>,
    cpus: f64,
    cpu_time: u64,
    /// GetSystemTimes' (idle, kernel + user) at the last sample.
    host_time: Option<(u64, u64)>,
    sampled: Instant,
    log_pos: u64,
    frames: Option<(Frames, Instant)>,
    started: SystemTime,
}

fn ticks(t: FILETIME) -> u64 {
    (u64::from(t.dwHighDateTime) << 32) | u64::from(t.dwLowDateTime)
}

/// The number after `key` up to `unit` in `text` (`"max gap 101.2 ms"` → 101.2).
fn number_after(text: &str, key: &str, unit: &str) -> Option<f64> {
    let rest = &text[text.find(key)? + key.len()..];
    rest[..rest.find(unit)?].trim().parse().ok()
}

/// Parses `reims-vgpu stats: port 0: guest 10.0/s, max gap 101.2 ms; window 10.0/s, ...;
/// window GPU 0.55 ms avg, 0.59 ms max`.
pub fn parse_frames(line: &str) -> Option<Frames> {
    let rest = &line[line.find(MARK)? + MARK.len()..];
    let fps = rest[..rest.find("/s")?].trim().parse().ok()?;
    let guest = rest.split(';').next().unwrap_or(rest);
    Some(Frames { fps, gap_ms: number_after(guest, "max gap ", " ms"), gpu_ms: number_after(rest, "window GPU ", " ms") })
}

/// The run's QEMU process id, from the supervisor's state.json (`"pids": {"qemu": N, ...}`).
pub fn qemu_pid(run: &Path) -> Option<u32> {
    let state = fs::read_to_string(run.join("state.json")).ok()?;
    let pids = &state[state.find("\"pids\"")?..];
    let rest = &pids[pids.find("\"qemu\"")? + 6..];
    let digits: String = rest.trim_start_matches([':', ' ']).chars().take_while(char::is_ascii_digit).collect();
    digits.parse().ok()
}
/// Whether the run's supervisor is still up (it writes `stopped` and removes state.json on exit).
pub fn alive(run: &Path) -> bool {
    run.join("state.json").is_file() && !run.join("stopped").exists()
}

/// Surface the last explicit fatal from the serial log without loading the whole file.
pub fn exit_diagnostic(run: &Path) -> Option<String> {
    let mut file = File::open(run.join("qemu.log")).ok()?;
    let start = file.metadata().ok()?.len().saturating_sub(16384);
    file.seek(SeekFrom::Start(start)).ok()?;
    let mut tail = Vec::new();
    file.read_to_end(&mut tail).ok()?;
    String::from_utf8_lossy(&tail).lines().rev()
        .find(|line| line.starts_with("reims-vgpu: fatal:") || line.starts_with("qemu: fatal:")
            || line.starts_with("panic(cpu "))
        .map(str::to_owned)
}

fn host_times() -> Option<(u64, u64)> {
    let zero = FILETIME { dwLowDateTime: 0, dwHighDateTime: 0 };
    let (mut idle, mut kernel, mut user) = (zero, zero, zero);
    // Kernel time includes idle time.
    (unsafe { GetSystemTimes(&mut idle, &mut kernel, &mut user) } != 0)
        .then(|| (ticks(idle), ticks(kernel) + ticks(user)))
}

fn host_memory() -> Option<(u64, u64)> {
    let mut status: MEMORYSTATUSEX = unsafe { std::mem::zeroed() };
    status.dwLength = size_of::<MEMORYSTATUSEX>() as u32;
    (unsafe { GlobalMemoryStatusEx(&mut status) } != 0)
        .then(|| (status.ullTotalPhys.saturating_sub(status.ullAvailPhys), status.ullTotalPhys))
}

impl Watch {
    pub fn new(run: &Path) -> Watch {
        let process = qemu_pid(run)
            .map(|pid| unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE, 0, pid) })
            .filter(|h| !h.is_null())
            .map(Process);
        let log_pos = fs::metadata(run.join("qemu.log")).map(|m| m.len().saturating_sub(4096)).unwrap_or(0);
        let started = fs::metadata(run.join("launch.json")).and_then(|m| m.modified()).unwrap_or_else(|_| SystemTime::now());
        let mut watch = Watch {
            run: run.to_path_buf(),
            process,
            cpus: std::thread::available_parallelism().map_or(1, |n| n.get()) as f64,
            cpu_time: 0,
            host_time: host_times(),
            sampled: Instant::now(),
            log_pos,
            frames: None,
            started,
        };
        watch.cpu_time = watch.cpu_ticks().unwrap_or(0);
        watch
    }

    fn cpu_ticks(&self) -> Option<u64> {
        let process = self.process.as_ref()?;
        let zero = FILETIME { dwLowDateTime: 0, dwHighDateTime: 0 };
        let (mut created, mut exited, mut kernel, mut user) = (zero, zero, zero, zero);
        (unsafe { GetProcessTimes(process.0, &mut created, &mut exited, &mut kernel, &mut user) } != 0)
            .then(|| ticks(kernel) + ticks(user))
    }

    /// Whether QEMU is still running (falls back to the supervisor's files without a handle).
    pub fn alive(&self) -> bool {
        match &self.process {
            Some(p) => (unsafe { WaitForSingleObject(p.0, 0) }) == WAIT_TIMEOUT && alive(&self.run),
            None => alive(&self.run),
        }
    }

    fn read_log(&mut self) {
        let Ok(mut file) = File::open(self.run.join("qemu.log")) else { return };
        let len = file.metadata().map(|m| m.len()).unwrap_or(0);
        if len < self.log_pos {
            self.log_pos = 0;
        }
        if len == self.log_pos || file.seek(SeekFrom::Start(self.log_pos)).is_err() {
            return;
        }
        let mut data = Vec::with_capacity((len - self.log_pos).min(1 << 20) as usize);
        if file.take(1 << 20).read_to_end(&mut data).is_err() {
            return;
        }
        // Up to the last complete line; a partial one is read again next time.
        let end = data.iter().rposition(|&b| b == b'\n').map_or(0, |i| i + 1);
        self.log_pos += end as u64;
        let text = String::from_utf8_lossy(&data[..end]);
        if let Some(frames) = text.lines().rev().find_map(parse_frames) {
            self.frames = Some((frames, Instant::now()));
        }
    }

    pub fn sample(&mut self) -> Sample {
        let now = Instant::now();
        let wall = now.duration_since(self.sampled).as_secs_f64();
        // The first sample comes right after the baseline: too short to mean anything.
        let cores = self.cpu_ticks().and_then(|t| {
            let busy = t.saturating_sub(self.cpu_time) as f64 / 1e7;
            self.cpu_time = t;
            (wall >= 0.5).then(|| busy / wall)
        });
        let host_cpu_percent = host_times().and_then(|(idle, total)| {
            let previous = self.host_time.replace((idle, total))?;
            let span = total.saturating_sub(previous.1);
            (wall >= 0.5 && span > 0).then(|| (span - idle.saturating_sub(previous.0).min(span)) as f64 / span as f64 * 100.0)
        });
        self.sampled = now;
        let memory_bytes = self.process.as_ref().and_then(|p| {
            let mut counters: PROCESS_MEMORY_COUNTERS = unsafe { std::mem::zeroed() };
            let size = size_of::<PROCESS_MEMORY_COUNTERS>() as u32;
            counters.cb = size;
            (unsafe { K32GetProcessMemoryInfo(p.0, &mut counters, size) } != 0).then_some(counters.WorkingSetSize as u64)
        });
        self.read_log();
        Sample {
            cpu_percent: cores.map(|c| c / self.cpus * 100.0),
            cpu_cores: cores,
            memory_bytes,
            frames: self.frames.filter(|(_, at)| at.elapsed() < STALE).map(|(f, _)| f),
            host_cpu_percent,
            host_memory: host_memory(),
            cpus: self.cpus as usize,
            uptime: SystemTime::now().duration_since(self.started).unwrap_or_default(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn frames_from_a_stats_line() {
        let line = "reims-vgpu stats: port 0: guest 24.0/s, max gap 101.2 ms; window 24.0/s, max gap 99.0 ms; \
                    window GPU 0.55 ms avg, 0.59 ms max";
        assert_eq!(parse_frames(line), Some(Frames { fps: 24.0, gap_ms: Some(101.2), gpu_ms: Some(0.55) }));
        let bare = "reims-vgpu stats: port 0: guest 3.5/s";
        assert_eq!(parse_frames(bare), Some(Frames { fps: 3.5, gap_ms: None, gpu_ms: None }));
        assert_eq!(parse_frames("reims-vgpu stats: port 1: guest 9/s"), None);
    }
}
