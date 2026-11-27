//! The live status of a running phone: QEMU's CPU and memory (from its process), the guest's
//! frame rate (reims-vgpu's `REIMS_VGPU_STATS` lines in the run's qemu.log) and uptime.

use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime};

use windows_sys::Win32::Foundation::{CloseHandle, FILETIME, HANDLE, WAIT_TIMEOUT};
use windows_sys::Win32::System::ProcessStatus::{K32GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS};
use windows_sys::Win32::System::Threading::{
    GetProcessTimes, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE, WaitForSingleObject,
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

pub struct Sample {
    pub cpu_percent: Option<f64>,
    pub memory_bytes: Option<u64>,
    pub guest_fps: Option<f64>,
    pub uptime: Duration,
}

pub struct Watch {
    run: PathBuf,
    process: Option<Process>,
    cpus: f64,
    cpu_time: u64,
    sampled: Instant,
    log_pos: u64,
    fps: Option<(f64, Instant)>,
    started: SystemTime,
}

fn ticks(t: FILETIME) -> u64 {
    (u64::from(t.dwHighDateTime) << 32) | u64::from(t.dwLowDateTime)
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
            sampled: Instant::now(),
            log_pos,
            fps: None,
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
        if let Some(fps) = text.lines().rev().find_map(|line| {
            let rest = &line[line.find(MARK)? + MARK.len()..];
            rest[..rest.find("/s")?].trim().parse::<f64>().ok()
        }) {
            self.fps = Some((fps, Instant::now()));
        }
    }

    pub fn sample(&mut self) -> Sample {
        let now = Instant::now();
        let wall = now.duration_since(self.sampled).as_secs_f64();
        let cpu_percent = self.cpu_ticks().and_then(|t| {
            let busy = t.saturating_sub(self.cpu_time) as f64 / 1e7;
            self.cpu_time = t;
            // The first sample comes right after the baseline: too short to mean anything.
            (wall >= 0.5).then(|| busy / wall / self.cpus * 100.0)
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
            cpu_percent,
            memory_bytes,
            guest_fps: self.fps.filter(|(_, at)| at.elapsed() < STALE).map(|(f, _)| f),
            uptime: SystemTime::now().duration_since(self.started).unwrap_or_default(),
        }
    }
}
