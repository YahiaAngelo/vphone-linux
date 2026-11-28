//! Detached Windows supervisor for normal boots. The on-disk run is also the API used by Python
//! tools: stop is a file request, and QMP and vphoned are discovered through state/launch.json.

use crate::{layout::Paths, vm_config};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{env, fs, io, thread};
use std::io::{BufRead, BufReader, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpListener, TcpStream};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use windows_sys::Win32::Foundation::{CloseHandle, HANDLE, HWND, WAIT_TIMEOUT};
use windows_sys::Win32::Storage::FileSystem::{LOCKFILE_EXCLUSIVE_LOCK, LOCKFILE_FAIL_IMMEDIATELY, LockFileEx, UnlockFile};
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JobObjectExtendedLimitInformation, SetInformationJobObject,
};
use windows_sys::Win32::System::Threading::{
    CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, DETACHED_PROCESS, OpenProcess, PROCESS_NAME_WIN32,
    PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE, PROCESS_TERMINATE, QueryFullProcessImageNameW,
    TerminateProcess, WaitForSingleObject,
};
use windows_sys::Win32::System::Time::{DYNAMIC_TIME_ZONE_INFORMATION, GetDynamicTimeZoneInformation, TIME_ZONE_ID_INVALID};
use windows_sys::Win32::UI::WindowsAndMessaging::{FindWindowExW, GetWindowThreadProcessId, IsIconic, IsWindowVisible};
use std::os::windows::io::AsRawHandle;

const QMP_TIMEOUT: Duration = Duration::from_secs(1);
const POLL: Duration = Duration::from_millis(200);
const START_TIMEOUT: f64 = 180.0;
pub const PAUSE_READY: &str = "pause-on-minimize";
/// How long a stop request waits with no supervisor holding the bundle lock before it finishes the
/// run itself (startup takes the lock before it writes state.json; shutdown writes stopped right
/// after it lets go).
const ORPHAN_GRACE: Duration = Duration::from_secs(3);

#[derive(Serialize, Deserialize)]
pub struct Launch {
    pub vm: PathBuf,
    pub qemu: PathBuf,
    pub name: String,
    ports: LaunchPorts,
    mode: String,
    // Python represents an explicitly supplied windows_vm.py --timeout as a float.
    timeout: f64,
    no_gfx: bool,
    pub headless: bool,
    inferno_mux: Option<PathBuf>,
    pub cid: u32,
    pub vsock_uds: PathBuf,
    #[serde(default)]
    pub dlls: PathBuf,
    #[serde(default)]
    pub cache: PathBuf,
    #[serde(default)]
    pub icon: PathBuf,
}

#[derive(Serialize, Deserialize)]
struct LaunchPorts { qmp: Option<u16> }

#[derive(Serialize, Deserialize)]
pub struct State {
    vm: PathBuf,
    run: PathBuf,
    pub mode: String,
    ports: Ports,
    ecid: String,
    initial_usb: Option<String>,
    pids: Pids,
}
#[derive(Serialize, Deserialize)]
struct Ports { qmp: u16 }
#[derive(Serialize, Deserialize)]
struct Pids { qemu: u32 }

pub struct Run {
    pub dir: PathBuf,
    pub launch: Launch,
    pub state: State,
}

impl Run {
    pub fn read(dir: &Path) -> io::Result<Self> {
        let state = read_json::<State>(&dir.join("state.json"))?;
        let launch = read_json::<Launch>(&dir.join("launch.json"))?;
        if state.mode != "normal" || launch.mode != "normal" || launch.vm != state.vm || state.run != dir
            || !dir.starts_with(state.vm.join(".windows-runs")) {
            return Err(io::Error::other(format!("not an owned normal run: {}", dir.display())));
        }
        Ok(Self { dir: dir.to_path_buf(), launch, state })
    }

    pub fn qmp(&self) -> io::Result<Qmp> {
        Qmp::connect(self.state.ports.qmp, &self.launch.name)
    }

    pub fn guest(&self) -> crate::guest::Guest<'_> {
        crate::guest::Guest::new(&self.launch.vsock_uds)
    }
}

fn read_json<T: serde::de::DeserializeOwned>(path: &Path) -> io::Result<T> {
    serde_json::from_slice(&fs::read(path)?).map_err(|e| io::Error::other(format!("{}: {e}", path.display())))
}

fn write_json(path: &Path, value: &impl Serialize) -> io::Result<()> {
    let tmp = path.with_extension("tmp");
    let mut f = fs::File::create(&tmp)?;
    serde_json::to_writer_pretty(&mut f, value).map_err(io::Error::other)?;
    f.write_all(b"\n")?;
    drop(f);
    fs::rename(tmp, path)
}

/// The bundle's live normal or setup run, after finishing any run an unclean stop left behind.
pub fn active(vm: &Path) -> io::Result<Option<(PathBuf, State)>> {
    recover_stale(vm)?;
    let entries = match fs::read_dir(vm.join(".windows-runs")) {
        Ok(entries) => entries,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e),
    };
    let mut active = None;
    for entry in entries {
        let dir = entry?.path();
        if !crate::status::alive(&dir) { continue; }
        let state = match read_json::<State>(&dir.join("state.json")) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            other => other?,
        };
        if state.vm != vm || state.run != dir {
            return Err(io::Error::other(format!("supervisor state does not belong to {}", vm.display())));
        }
        if active.is_some() {
            return Err(io::Error::other(format!("multiple active supervisor states in {}", vm.display())));
        }
        active = Some((dir, state));
    }
    Ok(active)
}

struct Handle(HANDLE);
impl Drop for Handle {
    fn drop(&mut self) { unsafe { CloseHandle(self.0) }; }
}

/// Whether process `pid` still runs.
pub fn process_alive(pid: u32) -> bool {
    let raw = unsafe { OpenProcess(PROCESS_SYNCHRONIZE, 0, pid) };
    if raw.is_null() { return false; }
    let process = Handle(raw);
    unsafe { WaitForSingleObject(process.0, 0) == WAIT_TIMEOUT }
}

/// Whether a supervisor (Warwin.exe's or tools/windows_vm.py's) runs for bundle `vm`: each holds
/// an exclusive lock on the first byte of .windows-qemu.lock from before it writes state.json until
/// after QEMU is gone, and Windows drops the lock when the process dies, however it dies.
pub fn supervisor_alive(vm: &Path) -> bool {
    let Ok(file) = fs::OpenOptions::new().read(true).append(true).open(vm.join(".windows-qemu.lock")) else {
        return false;
    };
    let mut overlapped = unsafe { std::mem::zeroed() };
    let handle = file.as_raw_handle();
    if unsafe { LockFileEx(handle, LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY, 0, 1, 0, &mut overlapped) } == 0 {
        return true;
    }
    unsafe { UnlockFile(handle, 0, 0, 1, 0) };
    false
}

/// Powers off a QEMU whose supervisor died: QMP quit, else terminate it, but only a process that
/// is this run's QEMU executable (the PID may have been reused since).
fn end_orphan_qemu(state: &Value, launch: &Value) -> bool {
    let Some(pid) = state["pids"]["qemu"].as_u64().and_then(|pid| u32::try_from(pid).ok()) else { return false };
    let raw = unsafe { OpenProcess(PROCESS_SYNCHRONIZE | PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
    if raw.is_null() { return false; }
    let process = Handle(raw);
    if unsafe { WaitForSingleObject(process.0, 0) } != WAIT_TIMEOUT { return false; }
    if let (Some(port), Some(name)) = (state["ports"]["qmp"].as_u64().and_then(|p| u16::try_from(p).ok()), launch["name"].as_str()) {
        if Qmp::connect(port, name).and_then(|mut qmp| qmp.call("quit", json!({}))).is_ok()
            && unsafe { WaitForSingleObject(process.0, 8000) } != WAIT_TIMEOUT {
            return true;
        }
    }
    let mut image = vec![0u16; 32768];
    let mut size = image.len() as u32;
    if unsafe { QueryFullProcessImageNameW(process.0, PROCESS_NAME_WIN32, image.as_mut_ptr(), &mut size) } == 0 {
        return false;
    }
    let image = PathBuf::from(String::from_utf16_lossy(&image[..size as usize]));
    let ours = launch["qemu"].as_str().is_some_and(|qemu| {
        matches!((fs::canonicalize(&image), fs::canonicalize(qemu)), (Ok(a), Ok(b)) if a == b)
    });
    if !ours { return false; }
    unsafe {
        TerminateProcess(process.0, 1);
        WaitForSingleObject(process.0, 8000);
    }
    true
}

/// Finishes a run whose supervisor is gone: powers off its QEMU if it still runs, then publishes
/// the end state the supervisor would have (no state.json, a stopped marker).
fn recover_run(dir: &Path, reason: &str) -> io::Result<bool> {
    let read = |name: &str| fs::read(dir.join(name)).ok().and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok());
    let ended = match (read("state.json"), read("launch.json")) {
        (Some(state), Some(launch)) => end_orphan_qemu(&state, &launch),
        _ => false,
    };
    let mut log = fs::OpenOptions::new().create(true).append(true).open(dir.join("supervisor.log"))?;
    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs();
    writeln!(log, "unix time {now}: recovered by PID {}: {reason}{}", std::process::id(),
        if ended { "; powered off its QEMU" } else { "" })?;
    match fs::remove_file(dir.join("state.json")) {
        Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e),
        _ => {}
    }
    fs::File::create(dir.join("stopped"))?;
    Ok(ended)
}

/// Finishes the runs of bundle `vm` that an unclean stop left behind (a supervisor ended by Task
/// Manager, a logoff or a host crash): with no supervisor alive, a state.json without a stopped
/// marker is stale. Returns the recovered run directories.
pub fn recover_stale(vm: &Path) -> io::Result<Vec<PathBuf>> {
    let entries = match fs::read_dir(vm.join(".windows-runs")) {
        Ok(entries) => entries,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => return Err(e),
    };
    let mut stale = Vec::new();
    for entry in entries {
        let dir = entry?.path();
        if crate::status::alive(&dir) { stale.push(dir); }
    }
    if stale.is_empty() || supervisor_alive(vm) { return Ok(Vec::new()); }
    for dir in &stale {
        recover_run(dir, "its supervisor had exited without finishing the run")?;
    }
    Ok(stale)
}

pub fn remove_pause_marker(dir: &Path) -> io::Result<()> {
    match fs::remove_file(dir.join(PAUSE_READY)) {
        Err(e) if e.kind() != io::ErrorKind::NotFound => Err(e),
        _ => Ok(()),
    }
}

pub fn launch(vm: &Path, paths: &Paths, icon: PathBuf, headless: bool) -> io::Result<(PathBuf, Child)> {
    let cid = vm_config::cid(vm)?;
    let base = vm.join(".windows-runs");
    fs::create_dir_all(&base)?;
    let name = format!("warwin-{}", vm_config::nonce()?);
    let qemu = vm_config::resolve(&paths.qemu)?;
    let dlls = vm_config::resolve(&paths.dlls)?;
    for i in 1.. {
        let run = base.join(format!("normal-{i}"));
        let vsock = run.join("v.sock");
        if vsock.as_os_str().as_encoded_bytes().len() >= 108 {
            return Err(io::Error::other(format!("vsock path exceeds 107 bytes; use a shorter VM path: {}", vsock.display())));
        }
        match fs::create_dir(&run) {
            Ok(()) => {}
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        }
        let launch = Launch { vm: vm.into(), qemu, name, ports: LaunchPorts { qmp: None },
            mode: "normal".into(), timeout: START_TIMEOUT, no_gfx: false, headless,
            inferno_mux: None, cid, vsock_uds: vsock, dlls, icon, cache: paths.app.join("cache") };
        write_json(&run.join("launch.json"), &launch)?;
        let log = fs::File::create(run.join("supervisor.log"))?;
        let child = Command::new(env::current_exe()?).arg("--supervise").arg(&run)
            .current_dir(&run).creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
            .stdin(Stdio::null()).stderr(log.try_clone()?).stdout(log).spawn()?;
        return Ok((run, child));
    }
    unreachable!()
}

/// Asks the run's supervisor to QMP quit. A run whose supervisor is gone is finished here instead.
pub fn power_off(dir: &Path) -> io::Result<()> {
    let launch = fs::read(dir.join("launch.json")).ok().and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
        .ok_or_else(|| io::Error::other(format!("not a Windows VM run: {}", dir.display())))?;
    if dir.join("stopped").is_file() { return Ok(()); }
    let vm = PathBuf::from(launch["vm"].as_str().unwrap_or_default());
    fs::File::create(dir.join("stop"))?;
    let deadline = Instant::now() + Duration::from_secs(40);
    let mut orphaned_since = None;
    while !dir.join("stopped").is_file() {
        let now = Instant::now();
        if supervisor_alive(&vm) {
            orphaned_since = None;
        } else if orphaned_since.is_some_and(|since: Instant| now - since >= ORPHAN_GRACE) {
            recover_run(dir, "stop requested and no supervisor was running")?;
            return Ok(());
        } else if orphaned_since.is_none() {
            orphaned_since = Some(now);
        }
        if now >= deadline {
            return Err(io::Error::new(io::ErrorKind::TimedOut, format!("VM supervisor did not finish stopping; see {}", dir.join("supervisor.log").display())));
        }
        thread::sleep(POLL);
    }
    Ok(())
}

pub fn wait_stopped(dir: &Path, timeout: Duration) -> io::Result<()> {
    let deadline = Instant::now() + timeout;
    while !dir.join("stopped").is_file() {
        if Instant::now() >= deadline {
            return Err(io::Error::new(io::ErrorKind::TimedOut, format!("VM supervisor did not finish stopping; see {}", dir.join("supervisor.log").display())));
        }
        thread::sleep(POLL);
    }
    Ok(())
}

pub struct Qmp(BufReader<TcpStream>);

impl Qmp {
    fn connect(port: u16, name: &str) -> io::Result<Self> {
        let sock = TcpStream::connect_timeout(&SocketAddr::from((Ipv4Addr::LOCALHOST, port)), QMP_TIMEOUT)?;
        sock.set_read_timeout(Some(QMP_TIMEOUT))?;
        sock.set_write_timeout(Some(QMP_TIMEOUT))?;
        sock.set_nodelay(true)?;
        let mut qmp = Self(BufReader::new(sock));
        if qmp.reply(None)?.get("QMP").is_none() { return Err(io::Error::other("missing QMP greeting")); }
        qmp.call("qmp_capabilities", json!({}))?;
        if qmp.call("query-name", json!({}))?["name"].as_str() != Some(name) {
            return Err(io::Error::other("the QMP listener is not this VM"));
        }
        Ok(qmp)
    }

    fn reply(&mut self, id: Option<&str>) -> io::Result<Value> {
        let mut line = String::new();
        let deadline = Instant::now() + QMP_TIMEOUT;
        loop {
            line.clear();
            if self.0.read_line(&mut line)? == 0 {
                return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "QMP closed the connection"));
            }
            let obj: Value = serde_json::from_str(&line).map_err(io::Error::other)?;
            if id.is_none() && obj.get("QMP").is_some() { return Ok(obj); }
            if id.is_some() && obj["id"].as_str() == id {
                if let Value::Object(mut obj) = obj {
                    if let Some(value) = obj.remove("return") { return Ok(value); }
                    return Err(io::Error::other(format!("QMP {}: {:?}", id.unwrap(), obj.get("error"))));
                }
            }
            if Instant::now() >= deadline { return Err(io::Error::new(io::ErrorKind::TimedOut, "no matching QMP reply")); }
        }
    }

    pub fn call(&mut self, command: &str, arguments: Value) -> io::Result<Value> {
        let sock = self.0.get_mut();
        serde_json::to_writer(&mut *sock, &json!({"execute":command,"id":command,"arguments":arguments}))
            .map_err(io::Error::other)?;
        sock.write_all(b"\n")?;
        self.reply(Some(command))
    }
}

struct OwnedQemu { child: Child, port: u16, name: String }
impl Drop for OwnedQemu {
    fn drop(&mut self) {
        if self.child.try_wait().is_ok_and(|status| status.is_some()) { return; }
        if let Err(e) = Qmp::connect(self.port, &self.name).and_then(|mut qmp| qmp.call("quit", json!({}))) {
            eprintln!("QMP quit: {e}");
        }
        let end = Instant::now() + Duration::from_secs(8);
        while Instant::now() < end {
            if self.child.try_wait().is_ok_and(|status| status.is_some()) { return; }
            thread::sleep(POLL);
        }
        eprintln!("QMP did not stop QEMU; terminating owned process");
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// A job object that ends its processes when its handle closes. Only the supervisor holds it and
/// Windows closes it when the supervisor exits for any reason, so QEMU cannot outlive its
/// supervisor and keep the phone's disk open. Without one (an error is logged) the run goes on.
struct KillOnClose(Handle);
impl KillOnClose {
    fn new() -> Option<Self> {
        let raw = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
        if raw.is_null() {
            eprintln!("No kill-on-close job ({}); QEMU could outlive this supervisor", io::Error::last_os_error());
            return None;
        }
        let job = Handle(raw);
        let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if unsafe { SetInformationJobObject(job.0, JobObjectExtendedLimitInformation, (&raw const limits).cast(),
            size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32) } == 0 {
            eprintln!("No kill-on-close job ({}); QEMU could outlive this supervisor", io::Error::last_os_error());
            return None;
        }
        Some(Self(job))
    }

    fn assign(&self, child: &Child) {
        if unsafe { AssignProcessToJobObject((self.0).0, child.as_raw_handle()) } == 0 {
            eprintln!("Could not tie PID {} to the supervisor ({})", child.id(), io::Error::last_os_error());
        }
    }
}

struct PhoneWindow { pid: u32, hwnd: HWND }
impl PhoneWindow {
    fn owns(&self, hwnd: HWND) -> bool {
        let mut owner = 0;
        !hwnd.is_null() && unsafe {
            GetWindowThreadProcessId(hwnd, &mut owner) != 0 && owner == self.pid && IsWindowVisible(hwnd) != 0
        }
    }
    fn minimized(&mut self) -> bool {
        const SDL_APP: &[u16] = &[83, 68, 76, 95, 97, 112, 112, 0];
        if !self.owns(self.hwnd) {
            let mut hwnd = std::ptr::null_mut();
            loop {
                hwnd = unsafe { FindWindowExW(std::ptr::null_mut(), hwnd, SDL_APP.as_ptr(), std::ptr::null()) };
                if hwnd.is_null() || self.owns(hwnd) { break; }
            }
            self.hwnd = hwnd;
        }
        !self.hwnd.is_null() && unsafe { IsIconic(self.hwnd) != 0 }
    }
}

fn sync_clock(target: PathBuf) {
    for attempt in 0..3 {
        let seconds = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64();
        match crate::guest::Guest::new(&target).rpc("time.clock", json!({"time": seconds}), Duration::from_secs(30)) {
            Ok(result) => {
                if result["changed"].as_bool() == Some(true) {
                    println!("Moved the iOS clock {:.0} s to the host's time", result["offset"].as_f64().unwrap_or(0.0));
                }
                return;
            }
            Err(e) if attempt == 2 => eprintln!("Could not give iOS the host's time: {e}"),
            Err(_) => thread::sleep(Duration::from_secs(2)),
        }
    }
}

#[link(name = "icu")]
unsafe extern "C" {
    fn ucal_getTimeZoneIDForWindowsID(
        windows_id: *const u16, len: i32, region: *const u8, id: *mut u16, capacity: i32, error: *mut i32,
    ) -> i32;
}

fn windows_time_zone() -> io::Result<String> {
    let mut zone = DYNAMIC_TIME_ZONE_INFORMATION::default();
    if unsafe { GetDynamicTimeZoneInformation(&mut zone) } == TIME_ZONE_ID_INVALID {
        return Err(io::Error::last_os_error());
    }
    if zone.TimeZoneKeyName[0] == 0 {
        return Err(io::Error::other("Windows has no dynamic time-zone key"));
    }
    if zone.DynamicDaylightTimeDisabled {
        let bias = zone.Bias + zone.StandardBias;
        return match bias {
            0 => Ok("Etc/UTC".into()),
            // Etc/GMT names reverse the sign. IANA has no generic fractional-offset fixed zones.
            -840..=720 if bias % 60 == 0 => Ok(format!("Etc/GMT{:+}", bias / 60)),
            _ => Err(io::Error::other(format!("iOS has no fixed time zone for Windows bias {bias} minutes"))),
        };
    }
    let mut id = [0; 128];
    let mut error = 0;
    let n = unsafe {
        ucal_getTimeZoneIDForWindowsID(zone.TimeZoneKeyName.as_ptr(), -1, std::ptr::null(),
            id.as_mut_ptr(), id.len() as i32, &mut error)
    };
    if error > 0 || n <= 0 || n as usize >= id.len() {
        return Err(io::Error::other(format!("Windows ICU could not map the time zone (status {error})")));
    }
    String::from_utf16(&id[..n as usize]).map_err(io::Error::other)
}

#[derive(Default)]
struct HostClockState {
    capabilities: Option<(bool, bool)>,
    clock_error: Option<String>,
    zone: Option<String>,
}

impl HostClockState {
    fn sync(mut self, target: &Path) -> Self {
        let guest = crate::guest::Guest::new(target);
        let (clock, timezone) = match self.capabilities {
            Some(caps) => caps,
            None => {
                let Ok(caps) = guest.clock_capabilities(Duration::from_secs(4)) else { return self };
                self.capabilities = Some(caps);
                caps
            }
        };
        if clock {
            let seconds = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64();
            match guest.rpc("time.clock", json!({"time": seconds}), Duration::from_secs(30)) {
                Ok(result) => {
                    self.clock_error = None;
                    if result["changed"].as_bool() == Some(true) {
                        println!("Moved the iOS clock {:.3} s to the host's time", result["offset"].as_f64().unwrap_or(0.0));
                    }
                }
                Err(e) => {
                    let error = e.to_string();
                    if self.clock_error.as_ref() != Some(&error) {
                        eprintln!("Could not give iOS the host's time: {error}");
                        self.clock_error = Some(error);
                    }
                }
            }
        }
        if timezone {
            let apply = || -> io::Result<Option<String>> {
                let zone = windows_time_zone()?;
                if self.zone.as_ref() == Some(&zone) { return Ok(None); }
                let reply = guest.rpc("time.timezone", json!({"identifier": zone}), Duration::from_secs(15))?;
                if reply["identifier"].as_str() != Some(&zone) {
                    return Err(io::Error::other(format!("iOS did not report requested zone {zone:?}: {reply}")));
                }
                Ok(Some(zone))
            };
            match apply() {
                Ok(Some(zone)) => {
                    println!("iOS time zone follows Windows: {zone}");
                    self.zone = Some(zone);
                }
                Ok(None) => {}
                Err(e) => eprintln!("Could not give iOS the Windows time zone: {e}"),
            }
        }
        self
    }
}

struct HostClock {
    due: Instant,
    state: HostClockState,
    job: Option<thread::JoinHandle<HostClockState>>,
}

impl HostClock {
    fn new() -> Self {
        Self { due: Instant::now(), state: HostClockState::default(), job: None }
    }

    fn resume(&mut self) {
        self.due = Instant::now();
    }

    fn update(&mut self, target: &Path) {
        let now = Instant::now();
        if self.job.as_ref().is_some_and(|job| job.is_finished()) {
            self.state = self.job.take().unwrap().join().unwrap_or_default();
        }
        if now < self.due || self.job.is_some() { return; }
        self.due = now + Duration::from_secs(if self.state.capabilities.is_none() { 5 } else { 60 });
        let state = std::mem::take(&mut self.state);
        let target = target.to_owned();
        self.job = Some(thread::spawn(move || state.sync(&target)));
    }
}

fn pause_loop(run: &Run, qemu: &mut Child) -> io::Result<()> {
    let pause = !run.launch.headless && env::var("WARWIN_PAUSE_ON_MINIMIZE").as_deref() != Ok("0");
    let mut window = PhoneWindow { pid: qemu.id(), hwnd: std::ptr::null_mut() };
    let mut owned = false;
    let mut previous = false;
    let mut retry_at = Instant::now();
    let mut clock_job: Option<thread::JoinHandle<()>> = None;
    let mut host_clock = (env::var("WARWIN_HOST_CLOCK").as_deref() != Ok("0")).then(HostClock::new);
    let marker = run.dir.join(PAUSE_READY);
    let stop = run.dir.join("stop");
    while qemu.try_wait()?.is_none() && !stop.is_file() {
        if pause && Instant::now() >= retry_at {
            let minimized = marker.is_file() && window.minimized();
            if (minimized != previous || !minimized && owned) && (minimized || owned) {
                let mut update = || -> io::Result<bool> {
                    let mut qmp = run.qmp()?;
                    let state = qmp.call("query-status", json!({}))?;
                    match (minimized, state["status"].as_str()) {
                        (true, Some("running")) => {
                            owned = true; // Keep ownership if we lose the reply.
                            qmp.call("stop", json!({}))?;
                            println!("Paused iOS while its window is minimized");
                            Ok(false)
                        }
                        (false, Some("paused")) => {
                            qmp.call("cont", json!({}))?;
                            println!("Resumed iOS");
                            Ok(true)
                        }
                        (false, Some("running")) if host_clock.is_some() => Ok(true),
                        _ => Ok(false),
                    }
                };
                match update() {
                    Ok(resumed) => {
                        previous = minimized;
                        if !minimized { owned = false; }
                        if resumed {
                            if let Some(clock) = host_clock.as_mut() {
                                clock.resume();
                            } else if clock_job.as_ref().is_none_or(|job| job.is_finished()) {
                                let target = run.launch.vsock_uds.clone();
                                clock_job = Some(thread::spawn(move || sync_clock(target)));
                            }
                        }
                    }
                    Err(e) => {
                        eprintln!("Could not {} iOS: {e}", if minimized { "pause" } else { "resume" });
                        retry_at = Instant::now() + Duration::from_secs(2);
                    }
                }
            } else {
                previous = minimized;
            }
        }
        if !owned {
            if let Some(clock) = host_clock.as_mut() {
                clock.update(&run.launch.vsock_uds);
            }
        }
        thread::sleep(POLL);
    }
    Ok(())
}

fn run_supervisor(dir: &Path, launch: Launch) -> io::Result<()> {
    let deadline = Duration::try_from_secs_f64(launch.timeout).ok()
        .and_then(|timeout| Instant::now().checked_add(timeout))
        .ok_or_else(|| io::Error::other("invalid supervisor startup timeout"))?;
    let lock = fs::OpenOptions::new().read(true).append(true).create(true).open(launch.vm.join(".windows-qemu.lock"))?;
    let mut overlapped = unsafe { std::mem::zeroed() };
    if unsafe { LockFileEx(lock.as_raw_handle(), LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
        0, 1, 0, &mut overlapped) } == 0 {
        return Err(io::Error::other(format!("bundle locked by another launcher: {} ({})", launch.vm.display(), io::Error::last_os_error())));
    }
    let stop = dir.join("stop");
    if stop.is_file() { return Ok(()); }
    let reserve = TcpListener::bind((Ipv4Addr::LOCALHOST, launch.ports.qmp.unwrap_or(0)))?;
    let port = reserve.local_addr()?.port();
    let (mut cmd, ecid) = vm_config::qemu(&launch, dir, port)?;
    let log = fs::File::create(dir.join("qemu.log"))?;
    let log2 = log.try_clone()?;
    println!("$ {cmd:?}");
    drop(reserve);
    // Declared before `qemu`, so it closes (ending a QEMU that is somehow left) after OwnedQemu's quit.
    let job = KillOnClose::new();
    let child = cmd.stdin(Stdio::null()).stdout(log).stderr(log2).creation_flags(CREATE_NO_WINDOW).spawn()?;
    if let Some(job) = &job { job.assign(&child); }
    let mut qemu = OwnedQemu { child, port, name: launch.name.clone() };
    loop {
        if stop.is_file() { return Ok(()); }
        if let Some(code) = qemu.child.try_wait()? {
            return Err(io::Error::other(format!("QEMU exited with {code}; see {}", dir.join("qemu.log").display())));
        }
        match Qmp::connect(port, &launch.name) {
            Ok(_) => break,
            Err(e) if Instant::now() >= deadline => return Err(io::Error::other(format!("QMP did not become ready: {e}"))),
            Err(_) => thread::sleep(Duration::from_millis(100)),
        }
    }
    let state = State { vm: launch.vm.clone(), run: dir.into(), mode: "normal".into(), ports: Ports { qmp: port },
        ecid: format!("0x{ecid:016x}"), initial_usb: None, pids: Pids { qemu: qemu.child.id() } };
    write_json(&dir.join("state.json"), &state)?;
    let run = Run { dir: dir.into(), launch, state };
    pause_loop(&run, &mut qemu.child)
}

pub fn supervise(dir: &Path) -> io::Result<()> {
    let launch = read_json::<Launch>(&dir.join("launch.json"))?;
    if launch.mode != "normal" || launch.no_gfx
        || dir.parent() != Some(launch.vm.join(".windows-runs").as_path())
        || launch.vsock_uds != dir.join("v.sock") || !launch.name.starts_with("warwin-")
        || launch.dlls.as_os_str().is_empty() || dir.join("stopped").is_file() {
        return Err(io::Error::other("not a native Warwin normal boot"));
    }
    // A competing launch can only clean up its own run, never the state of a live worker.
    fs::OpenOptions::new().write(true).create_new(true).open(dir.join("supervisor.started"))?;
    let result = run_supervisor(dir, launch);
    // Clear state before publishing stopped, just as the Python supervisor does. Do this for
    // every exit after claiming the run, including launch errors and the stop-before-ready race.
    if let Err(e) = fs::remove_file(dir.join("state.json")) {
        if e.kind() != io::ErrorKind::NotFound { eprintln!("Could not remove state.json: {e}"); }
    }
    fs::File::create(dir.join("stopped"))?;
    result
}

/// Runs and supervisors without QEMU for the lifecycle tests: a scratch bundle, a sleeping
/// stand-in "QEMU" and a supervisor thread that follows the run-directory protocol.
#[cfg(test)]
pub(crate) mod test_support {
    use super::*;

    pub struct Scratch(pub PathBuf);
    impl Drop for Scratch {
        fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); }
    }

    /// A bundle with an empty run normal-1 (short paths: the run's v.sock must fit 107 bytes).
    pub fn scratch() -> (Scratch, PathBuf) {
        let vm = env::current_dir().unwrap().join(format!(".lc-{}", &vm_config::nonce().unwrap()[..8]));
        let run = vm.join(".windows-runs").join("normal-1");
        fs::create_dir_all(&run).unwrap();
        (Scratch(vm), run)
    }

    pub fn ping() -> PathBuf {
        PathBuf::from(env::var_os("SystemRoot").unwrap()).join("System32").join("PING.EXE")
    }

    pub fn sleeper() -> Child {
        Command::new(ping()).args(["-n", "120", "127.0.0.1"]).stdout(Stdio::null()).spawn().unwrap()
    }

    pub fn wait_exit(child: &mut Child, timeout: Duration) -> bool {
        let end = Instant::now() + timeout;
        while Instant::now() < end {
            if child.try_wait().unwrap().is_some() { return true; }
            thread::sleep(Duration::from_millis(50));
        }
        false
    }

    /// launch.json and state.json as a supervisor writes them, with `qemu` as the run's QEMU.
    pub fn write_run(run: &Path, qemu: &Child) {
        let vm = run.parent().unwrap().parent().unwrap();
        fs::write(run.join("launch.json"), json!({
            "vm": vm, "qemu": ping(), "name": "warwin-test", "ports": {"qmp": null}, "mode": "normal",
            "timeout": 180.0, "no_gfx": false, "headless": true, "inferno_mux": null, "cid": 3,
            "vsock_uds": run.join("v.sock"),
        }).to_string()).unwrap();
        fs::write(run.join("state.json"), json!({
            "vm": vm, "run": run, "mode": "normal", "ports": {"qmp": 1}, "ecid": "0x1",
            "initial_usb": null, "pids": {"qemu": qemu.id()},
        }).to_string()).unwrap();
    }

    pub fn hold_lock(vm: &Path) -> fs::File {
        let lock = fs::OpenOptions::new().read(true).append(true).create(true).open(vm.join(".windows-qemu.lock")).unwrap();
        let mut overlapped = unsafe { std::mem::zeroed() };
        assert_ne!(unsafe { LockFileEx(lock.as_raw_handle(), LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
            0, 1, 0, &mut overlapped) }, 0);
        lock
    }

    /// A supervisor that holds the bundle lock until a stop request, then ends its QEMU and
    /// publishes stopped, as Warwin.exe's and windows_vm.py's do.
    pub fn fake_supervisor(run: PathBuf, mut qemu: Child) -> thread::JoinHandle<()> {
        let lock = hold_lock(run.parent().unwrap().parent().unwrap());
        thread::spawn(move || {
            while !run.join("stop").is_file() { thread::sleep(Duration::from_millis(50)); }
            let _ = qemu.kill();
            let _ = qemu.wait();
            drop(lock);
            let _ = fs::remove_file(run.join("state.json"));
            fs::File::create(run.join("stopped")).unwrap();
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use super::test_support::*;

    #[test]
    fn a_live_supervisor_keeps_its_run() {
        let (scratch, run) = scratch();
        let mut qemu = sleeper();
        write_run(&run, &qemu);
        let lock = hold_lock(&scratch.0);
        assert!(supervisor_alive(&scratch.0));
        assert!(recover_stale(&scratch.0).unwrap().is_empty());
        assert!(run.join("state.json").is_file() && process_alive(qemu.id()));
        drop(lock);
        assert!(!supervisor_alive(&scratch.0));
        let _ = qemu.kill();
        let _ = qemu.wait();
    }

    #[test]
    fn a_stale_run_is_finished_and_its_qemu_powered_off() {
        let (scratch, run) = scratch();
        let mut qemu = sleeper();
        write_run(&run, &qemu);
        assert_eq!(recover_stale(&scratch.0).unwrap(), vec![run.clone()]);
        assert!(run.join("stopped").is_file() && !run.join("state.json").exists());
        assert!(wait_exit(&mut qemu, Duration::from_secs(10)), "the orphaned QEMU still runs");
        assert!(fs::read_to_string(run.join("supervisor.log")).unwrap().contains("recovered by PID"));
        assert!(active(&scratch.0).unwrap().is_none());
    }

    #[test]
    fn a_process_that_is_not_the_runs_qemu_is_left_alone() {
        let (scratch, run) = scratch();
        let mut other = Command::new(env::var_os("ComSpec").unwrap()).args(["/c", "pause"]).stdin(Stdio::piped())
            .stdout(Stdio::null()).spawn().unwrap();
        write_run(&run, &other);
        assert_eq!(recover_stale(&scratch.0).unwrap().len(), 1);
        assert!(process_alive(other.id()), "a reused PID was terminated");
        let _ = other.kill();
        let _ = other.wait();
    }

    #[test]
    fn power_off_finishes_a_run_without_supervisor() {
        let (_scratch, run) = scratch();
        let mut qemu = sleeper();
        write_run(&run, &qemu);
        let started = Instant::now();
        power_off(&run).unwrap();
        assert!(started.elapsed() < Duration::from_secs(15));
        assert!(run.join("stopped").is_file() && !run.join("state.json").exists());
        assert!(wait_exit(&mut qemu, Duration::from_secs(10)));
    }

    #[test]
    fn power_off_asks_a_live_supervisor() {
        let (_scratch, run) = scratch();
        let qemu = sleeper();
        let pid = qemu.id();
        write_run(&run, &qemu);
        let supervisor = fake_supervisor(run.clone(), qemu);
        power_off(&run).unwrap();
        supervisor.join().unwrap();
        assert!(run.join("stopped").is_file() && !process_alive(pid));
        assert!(!run.join("supervisor.log").exists(), "a live supervisor's run was recovered");
    }

    #[test]
    fn the_job_ends_qemu_with_its_supervisor() {
        let mut qemu = sleeper();
        let job = KillOnClose::new().unwrap();
        job.assign(&qemu);
        assert!(process_alive(qemu.id()));
        drop(job);
        assert!(wait_exit(&mut qemu, Duration::from_secs(5)), "QEMU outlived its job");
    }

    #[test]
    fn accepts_existing_python_launch_files() {
        let config = json!({
            "vm": "D:\\phones\\final-1",
            "qemu": "D:\\runtime\\qemu\\qemu-system-aarch64.exe",
            "name": "warwin-python-boot",
            "ports": {"qmp": null},
            "mode": "normal",
            "timeout": 180.5,
            "no_gfx": false,
            "headless": false,
            "inferno_mux": "D:\\runtime\\create\\inferno-muxd",
            "cid": 3,
            "vsock_uds": "D:\\phones\\final-1\\.windows-runs\\normal-1\\v.sock"
        });
        let launch: Launch = serde_json::from_value(config).unwrap();
        assert_eq!(launch.cid, 3);
        assert_eq!(launch.timeout, 180.5);
        assert!(launch.dlls.as_os_str().is_empty());
    }
}
