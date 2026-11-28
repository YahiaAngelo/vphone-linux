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
use windows_sys::Win32::Foundation::HWND;
use windows_sys::Win32::Storage::FileSystem::{LOCKFILE_EXCLUSIVE_LOCK, LOCKFILE_FAIL_IMMEDIATELY, LockFileEx};
use windows_sys::Win32::System::Threading::{CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, DETACHED_PROCESS};
use windows_sys::Win32::System::Time::{DYNAMIC_TIME_ZONE_INFORMATION, GetDynamicTimeZoneInformation, TIME_ZONE_ID_INVALID};
use windows_sys::Win32::UI::WindowsAndMessaging::{FindWindowExW, GetWindowThreadProcessId, IsIconic, IsWindowVisible};
use std::os::windows::io::AsRawHandle;

const QMP_TIMEOUT: Duration = Duration::from_secs(1);
const POLL: Duration = Duration::from_millis(200);
const START_TIMEOUT: f64 = 180.0;
pub const PAUSE_READY: &str = "pause-on-minimize";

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

pub fn active(vm: &Path) -> io::Result<Option<(PathBuf, State)>> {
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

pub fn power_off(dir: &Path) -> io::Result<()> {
    if !dir.join("launch.json").is_file() {
        return Err(io::Error::other(format!("not a Windows VM run: {}", dir.display())));
    }
    if !dir.join("stopped").is_file() {
        fs::File::create(dir.join("stop"))?;
        wait_stopped(dir, Duration::from_secs(40))?;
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
            if let Ok(result) = guest.rpc("time.clock", json!({"time": seconds}), Duration::from_secs(30)) {
                if result["changed"].as_bool() == Some(true) {
                    println!("Moved the iOS clock {:.3} s to the host's time", result["offset"].as_f64().unwrap_or(0.0));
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
    let mut host_clock = (env::var("WARWIN_HOST_CLOCK").as_deref() == Ok("1")).then(HostClock::new);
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
    let child = cmd.stdin(Stdio::null()).stdout(log).stderr(log2).creation_flags(CREATE_NO_WINDOW).spawn()?;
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

#[cfg(test)]
mod tests {
    use super::*;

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
