//! In-process launcher operations. Only QEMU and its detached supervisor outlive boot.

use crate::guest::{self, Guest};
use crate::job::Emitter;
use crate::layout::Paths;
use crate::{vm, vm_config};
use serde_json::{Value, json};
use std::io::{BufRead, BufReader, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::time::{Duration, Instant};
use std::{fs, io, thread};

const SPRINGBOARD: &str = "com.apple.springboard.finishedstartup";
const POLL: Duration = Duration::from_millis(250);
const WATCHDOG: &str = "FBLaunchWatchdogScale";
/// Seconds before declaring a boot failed when iOS has not shown usable display progress.
const HEALTH: u64 = 900;
const DISPLAY_BOOT_GRACE: Duration = Duration::from_secs(90);
const EARLIEST_VPHONED_RESTART: Duration = Duration::from_secs(300);
const VPHONED_REFUSAL_WINDOW: Duration = Duration::from_secs(120);
const FIRST_DATA_UNLOCK: &[u8] = b"Got first unlock unregistering for AKS events";

fn step(out: &Emitter, name: &str) { out.out(format!("[setup] {name}")); }
fn warn(out: &Emitter, message: &str) { out.err(format!("warning: {message}")); }

fn sleep_until(wait: Duration, end: Instant, cancel: &AtomicBool) -> io::Result<()> {
    let end = (Instant::now() + wait).min(end);
    while let Some(remaining) = end.checked_duration_since(Instant::now()) {
        check_cancel(cancel)?;
        thread::sleep(POLL.min(remaining));
    }
    check_cancel(cancel)
}

fn check_cancel(cancel: &AtomicBool) -> io::Result<()> { guest::cancelled(Some(cancel)) }

struct BootWatch<'a> {
    run: &'a Path,
    qemu_log: PathBuf,
    scan: u64,
    buf: Vec<u8>,
    data_unlock_seen: bool,
    frame_seen: bool,
    cancel: &'a AtomicBool,
}

impl<'a> BootWatch<'a> {
    fn new(run: &'a Path, cancel: &'a AtomicBool) -> Self {
        Self { run, qemu_log: run.join("qemu.log"), scan: 0, buf: Vec::new(),
            data_unlock_seen: false, frame_seen: false, cancel }
    }

    fn display_active(&self) -> bool { self.data_unlock_seen && self.frame_seen }

    fn alive(&mut self) -> io::Result<()> {
        check_cancel(self.cancel)?;
        if !crate::status::alive(self.run) {
            return Err(io::Error::other(format!("VM exited; see {} and supervisor.log", self.qemu_log.display())));
        }
        if crate::status::qemu_pid(self.run).is_some_and(|pid| !vm::process_alive(pid)) {
            return Err(io::Error::other(format!("VM exited (QEMU is gone); see {} and supervisor.log", self.qemu_log.display())));
        }
        let mut f = match fs::File::open(&self.qemu_log) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
            file => file?,
        };
        f.seek(SeekFrom::Start(self.scan))?;
        let mut reader = BufReader::new(f);
        loop {
            self.buf.clear();
            let n = reader.read_until(b'\n', &mut self.buf)?;
            if self.buf.last() != Some(&b'\n') { break; }
            self.scan += n as u64;
            if self.buf.starts_with(b"panic(cpu ") {
                vm::power_off(self.run)?;
                return Err(io::Error::other(format!("iOS panicked: {}; the VM was stopped (see {})",
                    String::from_utf8_lossy(&self.buf).trim(), self.qemu_log.display())));
            }
            self.data_unlock_seen |= !self.data_unlock_seen && self.buf.windows(FIRST_DATA_UNLOCK.len())
                .any(|part| part == FIRST_DATA_UNLOCK);
            if !self.frame_seen && self.buf.starts_with(b"reims-vgpu stats: port 0: guest ") {
                self.frame_seen = std::str::from_utf8(&self.buf).ok()
                    .and_then(crate::status::parse_frames).is_some_and(|frames| frames.fps > 0.);
            }
        }
        Ok(())
    }

    fn wait<T>(&mut self, timeout: Duration, interval: Duration, label: &str,
        mut ready: impl FnMut(Duration) -> io::Result<Option<T>>) -> io::Result<T> {
        let end = Instant::now() + timeout;
        let mut last = None;
        while let Some(remaining) = end.checked_duration_since(Instant::now()) {
            self.alive()?;
            match ready(remaining) {
                Ok(Some(value)) => return Ok(value),
                Ok(None) => {},
                Err(e) => last = Some(e),
            }
            sleep_until(interval, end, self.cancel)?;
        }
        Err(io::Error::new(io::ErrorKind::TimedOut, format!("timed out waiting for {label}; see {}{}",
            self.qemu_log.display(), last.map(|e| format!(" ({e})")).unwrap_or_default())))
    }
}

fn timeout(seconds: u64) -> Duration { Duration::from_secs(seconds) }
fn unlocked(lock: &Value) -> bool { lock["locked"].as_bool() == Some(false) && lock["screen_off"].as_bool() == Some(false) }
fn locked(lock: &Value) -> bool { lock["locked"].as_bool() == Some(true) }
fn screen_off(lock: &Value) -> bool { lock["screen_off"].as_bool() == Some(true) }

fn qmp_swipe(run: &vm::Run, cancel: &AtomicBool) -> io::Result<()> {
    let mut qmp = run.qmp()?;
    let events = |i| json!([
        {"type":"abs","data":{"axis":"x","value":16384}},
        {"type":"abs","data":{"axis":"y","value":(guest::swipe_y(i) * 32767.).round() as u32}},
    ]);
    let mut first = events(0);
    first.as_array_mut().unwrap().push(json!({"type":"btn","data":{"down":true,"button":"left"}}));
    qmp.call("input-send-event", json!({"events":first}))?;
    let moves = (|| {
        for i in 1..=12 {
            check_cancel(cancel)?;
            thread::sleep(Duration::from_millis(20));
            qmp.call("input-send-event", json!({"events":events(i)}))?;
        }
        thread::sleep(Duration::from_millis(20));
        Ok(())
    })();
    let up = qmp.call("input-send-event", json!({"events":[{"type":"btn","data":{"down":false,"button":"left"}}]}));
    moves.and(up.map(|_| ()))
}

fn initial_lock(watch: &mut BootWatch<'_>, guest: &Guest<'_>, wait: Duration) -> io::Result<Value> {
    let end = Instant::now() + wait;
    while let Some(remaining) = end.checked_duration_since(Instant::now()) {
        watch.alive()?;
        let request = remaining.min(timeout(3));
        let state = match guest.lock(request) {
            Ok(lock) => lock,
            Err(_) => break,
        };
        if locked(&state) || screen_off(&state) { return Ok(state); }
        match guest.rpc("notify.state", json!({"name":SPRINGBOARD}), request) {
            Ok(state_now) if state_now["state"].as_u64() != Some(0) => return Ok(state),
            Err(_) => break,
            _ => {}
        }
        sleep_until(Duration::from_millis(500), end, watch.cancel)?;
    }
    check_cancel(watch.cancel)?;
    Ok(Value::Null)
}

fn home(guest: &Guest<'_>, wait: Duration, rpc_timeout: Duration) -> io::Result<bool> {
    guest.rpc("screen.unlock", json!({"timeout_ms":wait.max(timeout(1)).as_millis() as u64}), rpc_timeout)
        .map(|lock| unlocked(&lock))
}

fn settled(watch: &mut BootWatch<'_>, guest: &Guest<'_>, wait: Duration) -> io::Result<bool> {
    match watch.wait(wait, Duration::from_millis(500), "Lock Screen", |remaining| {
        Ok(unlocked(&guest.lock(remaining)?).then_some(()))
    }) {
        Ok(()) => Ok(true),
        Err(e) if e.kind() == io::ErrorKind::TimedOut => Ok(false),
        Err(e) => Err(e),
    }
}

fn swipe_until_unlocked(watch: &mut BootWatch<'_>, guest: &Guest<'_>, until: Instant,
    probe_timeout: Duration, out: &Emitter) -> io::Result<bool> {
    let remaining = || until.saturating_duration_since(Instant::now());
    while !remaining().is_zero() {
        watch.alive()?;
        // vphoned can be healthy before SpringBoard starts, and snapshot replies can be late.
        let probe = guest.lock(remaining().min(probe_timeout)).and_then(|lock| {
            let state = guest.rpc("notify.state", json!({"name":SPRINGBOARD}), remaining().min(probe_timeout))?;
            Ok((lock, state["state"].as_u64().is_some_and(|value| value != 0)))
        });
        if let Ok((lock, startup_finished)) = probe {
            if lock["passcode_enabled"].as_bool() == Some(true) || remaining().is_zero() { break; }
            if locked(&lock) {
                if screen_off(&lock) {
                    let left = remaining();
                    if home(guest, left.min(timeout(3)), left.min(timeout(8))).unwrap_or(false)
                        && startup_finished && !remaining().is_zero() {
                        return Ok(true);
                    }
                } else if guest.swipe_edge(timeout(5), Some(until)).is_ok()
                    && settled(watch, guest, remaining().min(timeout(4)))?
                    && startup_finished && !remaining().is_zero() {
                    step(out, "unlocked by a vphoned edge swipe");
                    return Ok(true);
                }
                continue;
            }
            // Before finishedstartup the snapshot can incorrectly read "unlocked and lit".
            if startup_finished && unlocked(&lock) { return Ok(true); }
        }
        sleep_until(Duration::from_millis(500), until, watch.cancel)?;
    }
    Ok(false)
}

fn unlock(run: &vm::Run, watch: &mut BootWatch<'_>, budget: Duration, loop_end: Option<Instant>,
    out: &Emitter) -> io::Result<()> {
    step(out, "unlocking the screen");
    let guest = run.guest().with_cancel(watch.cancel);
    let started = Instant::now();
    let deadline = started + budget;
    let mut first_home_end = started + timeout(60);
    // Match the Python launcher's default-on switch: only an exact "0" disables this path.
    if let Some(loop_end) = loop_end.map(|end| end.min(deadline))
        && Instant::now() < loop_end
        && !std::env::var_os("WARWIN_UNLOCK_LOOP").is_some_and(|value| value == "0") {
        step(out, "waiting for the Lock Screen, then swiping up from its bottom edge");
        if swipe_until_unlocked(watch, &guest, loop_end, timeout(15), out)? { return Ok(()); }
    }
    let mut initial = initial_lock(watch, &guest, budget.min(timeout(30)))?;
    if unlocked(&initial) { return Ok(()); }
    if locked(&initial) && initial["passcode_enabled"].as_bool() == Some(false) {
        if screen_off(&initial) {
            if home(&guest, timeout(3), timeout(8)).unwrap_or(false) { return Ok(()); }
            initial = initial_lock(watch, &guest, timeout(1))?;
        }
        if locked(&initial) && initial["screen_off"].as_bool() == Some(false) {
            step(out, "trying a vphoned edge swipe on the Lock Screen");
            if guest.swipe_edge(timeout(3), None).is_ok() && settled(watch, &guest, timeout(3))? {
                step(out, "unlocked by a vphoned edge swipe");
                return Ok(());
            }
        }
    }
    let mut last = None;
    while let Some(remaining) = deadline.checked_duration_since(Instant::now()) {
        watch.alive()?;
        let wait = remaining.min(timeout(60)).min(first_home_end.saturating_duration_since(Instant::now()).max(timeout(10)));
        match home(&guest, wait, wait + timeout(5)) {
            Ok(true) => return Ok(()),
            Ok(false) => {},
            Err(e) => last = Some(e),
        }
        first_home_end = deadline;
        if settled(watch, &guest, deadline.saturating_duration_since(Instant::now()).min(timeout(5)))? { return Ok(()); }
        for (qmp, label) in [(true, "QMP touchscreen swipe"), (false, "vphoned edge swipe")] {
            watch.alive()?;
            if Instant::now() >= deadline { break; }
            step(out, &format!("screen.unlock did not unlock; trying a {label}"));
            if guest.lock(timeout(5)).is_ok_and(|state| screen_off(&state)) {
                let _ = guest.rpc("input.button", json!({"name":"wake"}), timeout(30));
                sleep_until(timeout(2), deadline, watch.cancel)?;
            }
            let attempt = if qmp { qmp_swipe(run, watch.cancel) } else { guest.swipe_edge(timeout(5), None) };
            if let Err(e) = attempt { last = Some(e); }
            if settled(watch, &guest, deadline.saturating_duration_since(Instant::now()).min(timeout(10)))? {
                step(out, &format!("unlocked by a {label}"));
                return Ok(());
            }
        }
        sleep_until(timeout(5), deadline, watch.cancel)?;
    }
    Err(io::Error::new(io::ErrorKind::TimedOut, format!("the screen did not unlock{}",
        last.map(|e| format!("; last error: {e}")).unwrap_or_default())))
}

fn unlock_for_boot(run: &vm::Run, watch: &mut BootWatch<'_>, loop_end: Instant, out: &Emitter) -> io::Result<()> {
    match unlock(run, watch, timeout(600), Some(loop_end), out) {
        Ok(()) => { step(out, "screen is unlocked"); Ok(()) }
        Err(e) if e.kind() == io::ErrorKind::TimedOut => {
            warn(out, &format!("iOS is up but {e}; swipe up in the window"));
            Ok(())
        }
        Err(e) => Err(e),
    }
}

fn watchdog(run: &vm::Run, watch: &mut BootWatch<'_>, loop_end: Instant, out: &Emitter) -> io::Result<()> {
    let g = run.guest().with_cancel(watch.cancel);
    let domain = "com.apple.springboard";
    let current = g.rpc("settings.get", json!({"domain":domain,"key":WATCHDOG}), timeout(120))?;
    if current["value"].as_f64() == Some(10.0) { return Ok(()); }
    step(out, "FrontBoard launch watchdog x10; restarting SpringBoard once");
    g.rpc("settings.set", json!({"domain":domain,"key":WATCHDOG,"type":"float","value":10.0}), timeout(120))?;
    g.rpc("services.kickstart", json!({"label":"com.apple.SpringBoard","kill":true,"force":true}), timeout(120))?;
    step(out, "waiting for SpringBoard's Lock Screen");
    let result = watch.wait(timeout(120), timeout(3), "SpringBoard's Lock Screen", |remaining| {
        let info = g.rpc("device.info", json!({}), remaining.min(timeout(30)))?;
        Ok(locked(&info["lock"]).then_some(()))
    });
    if let Err(e) = result {
        if e.kind() != io::ErrorKind::TimedOut { return Err(e); }
        warn(out, &e.to_string());
    }
    unlock_for_boot(run, watch, loop_end, out)
}

fn network(run: &vm::Run, watch: &mut BootWatch<'_>, out: &Emitter) -> io::Result<()> {
    let config = plist::Value::from_file(run.launch.vm.join("config.plist")).map_err(io::Error::other)?;
    if !vm_config::network_enabled(&config) { return Ok(()); }
    let g = run.guest().with_cancel(watch.cancel);
    let address = |wait| -> io::Result<Option<String>> {
        let value = g.rpc("device.network", json!({}), wait)?;
        Ok(value["addresses"].as_array().into_iter().flatten().filter_map(Value::as_str).find(|s| {
            s.starts_with("en") && s.split_ascii_whitespace().last().is_some_and(|s| s.contains('.'))
        }).map(str::to_owned))
    };
    if address(timeout(60))?.is_some() { return Ok(()); }
    step(out, "guest NIC has no IPv4 address; creating its network service");
    g.rpc("script.eval", json!({"source":"JSON.stringify(proc.run(\"/usr/sbin/addNetworkInterface\", [], \"\"))"}), timeout(120))?;
    step(out, "waiting for guest IPv4 address");
    match watch.wait(timeout(180), timeout(5), "guest IPv4 address", |remaining| address(remaining.min(timeout(60)))) {
        Ok(address) => step(out, &format!("guest network: {address}")),
        Err(e) if e.kind() == io::ErrorKind::TimedOut => warn(out, "the guest NIC got no IPv4 address; networking is unavailable"),
        Err(e) => return Err(e),
    }
    Ok(())
}

fn start_qemu(vm: &Path, paths: &Paths, icon: PathBuf, headless: bool, out: &Emitter) -> io::Result<PathBuf> {
    step(out, if headless { "starting QEMU without a window" } else { "starting QEMU and the GPU window" });
    let (dir, mut worker) = vm::launch(vm, paths, icon, headless)?;
    loop {
        if check_cancel(out.cancel()).is_err() {
            vm::power_off(&dir)?;
            check_cancel(out.cancel())?;
        }
        if crate::status::alive(&dir) { return Ok(dir); }
        if let Some(status) = worker.try_wait()? {
            let log = dir.join("supervisor.log");
            let message = fs::read_to_string(&log).ok().and_then(|s| s.lines().last().map(str::to_owned));
            return Err(io::Error::other(format!("VM startup failed ({status}): {}; see {}",
                message.as_deref().unwrap_or("no supervisor output"), log.display())));
        }
        thread::sleep(Duration::from_millis(100));
    }
}

enum BootHealth { Ready, DisplayOnly, Restart }

fn boot_health(run: &vm::Run, watch: &mut BootWatch<'_>, allow_restart: bool,
    display_grace: Duration, out: &Emitter) -> io::Result<BootHealth> {
    let g = run.guest().with_cancel(watch.cancel);
    if !display_grace.is_zero() {
        step(out, "waiting for vphoned health");
    }
    let started = Instant::now();
    let end = started + timeout(HEALTH);
    let mut refused_since = None;
    let mut last_error = None;
    let mut noted = false;
    let mut display_noted = false;
    while let Some(remaining) = end.checked_duration_since(Instant::now()) {
        watch.alive()?;
        let display = watch.display_active();
        if display && !display_noted {
            step(out, "iOS is drawing; connecting to the Warwin guest tools");
            display_noted = true;
        }
        if !noted && started.elapsed() >= timeout(180) {
            step(out, &format!("still waiting for vphoned health after 3 min; giving up after {} min", HEALTH / 60));
            noted = true;
        }
        let probe = if display && display_grace.is_zero() { timeout(3) } else { timeout(10) };
        let answer = g.healthy(remaining.min(probe));
        if answer.as_ref().is_ok_and(|ready| *ready) {
            return Ok(BootHealth::Ready);
        }
        if display && !allow_restart && started.elapsed() >= display_grace {
            let why = answer.err().map_or_else(|| "not ready".to_owned(), |e| e.to_string());
            warn(out, &format!("Guest tools: {why}; app installation and MCP will wait"));
            return Ok(BootHealth::DisplayOnly);
        }
        if allow_restart && answer.as_ref().is_err_and(guest::port_refused) {
            let now = Instant::now();
            let first = *refused_since.get_or_insert(now);
            if watch.data_unlock_seen && now.duration_since(started) >= EARLIEST_VPHONED_RESTART
                && now.duration_since(first) >= VPHONED_REFUSAL_WINDOW {
                return Ok(BootHealth::Restart);
            }
        } else {
            refused_since = None;
        }
        last_error = answer.err();
        sleep_until(timeout(1), end, watch.cancel)?;
    }
    if watch.display_active() {
        warn(out, "Guest tools did not respond; keeping the running phone open");
        return Ok(BootHealth::DisplayOnly);
    }
    step(out, "vphoned never answered; powering the VM off");
    vm::power_off(&run.dir)?;
    let why = if last_error.as_ref().is_some_and(guest::port_refused) {
        "it never accepted a connection on vphoned's vsock port 1339".to_owned()
    } else if let Some(error) = last_error {
        format!("vphoned did not answer ({error})")
    } else {
        "vphoned did not return a ready health status".to_owned()
    };
    Err(io::Error::new(io::ErrorKind::TimedOut, format!("iOS did not come up within {} min: {why}. \
        The phone was powered off; start it again (iOS replays its file system journal, which takes seconds). \
        If this repeats, see {}", HEALTH / 60, watch.qemu_log.display())))
}

pub fn boot(path: &Path, paths: &Paths, icon: PathBuf, headless: bool, out: &Emitter) -> io::Result<()> {
    let mut unlock_loop_end = Instant::now() + timeout(150);
    let vm = vm_config::resolve(path)?;
    let active = vm::active(&vm)?;
    check_cancel(out.cancel())?;
    let attaching = active.is_some();
    let mut retry_icon = (active.is_none() && std::env::var("WARWIN_VPHONED_BOOT_RETRY").as_deref() == Ok("1"))
        .then(|| icon.clone());
    let mut dir = if let Some((dir, state)) = active {
        if state.mode != "normal" { return Err(io::Error::other(format!("VM is still in {} mode: {}", state.mode, dir.display()))); }
        dir
    } else {
        start_qemu(&vm, paths, icon, headless, out)?
    };
    loop {
        let mut guest_up = false;
        let result = (|| {
            let run = vm::Run::read(&dir)?;
            if vm_config::cid(&vm)? != run.launch.cid || run.launch.vsock_uds.as_os_str().is_empty() {
                return Err(io::Error::other(format!("running VM's vsock settings differ; stop {} first", dir.display())));
            }
            vm::remove_pause_marker(&dir)?;
            let mut watch = BootWatch::new(&dir, out.cancel());
            let grace = if attaching { Duration::ZERO } else { DISPLAY_BOOT_GRACE };
            let readiness = boot_health(&run, &mut watch, retry_icon.is_some(), grace, out)?;
            match readiness {
                BootHealth::Restart => return Ok(readiness),
                BootHealth::DisplayOnly => {
                    out.out(format!("{}: running without guest tools; log: {}",
                        vm.file_name().unwrap_or_default().to_string_lossy(), dir.join("qemu.log").display()));
                    return Ok(readiness);
                }
                BootHealth::Ready => {}
            }
            guest_up = true;
            unlock_for_boot(&run, &mut watch, unlock_loop_end, out)?;
            watchdog(&run, &mut watch, unlock_loop_end, out)?;
            network(&run, &mut watch, out)?;
            check_cancel(out.cancel())?;
            if !run.launch.headless { fs::File::create(dir.join(vm::PAUSE_READY))?; }
            out.out(format!("{}: running; log: {}", vm.file_name().unwrap_or_default().to_string_lossy(), dir.join("qemu.log").display()));
            Ok(BootHealth::Ready)
        })();
        match result {
            Ok(BootHealth::Restart) => {
                step(out, &format!("{}: vphoned's vsock has repeatedly refused after iOS unlocked its data volume; \
                    powering off and restarting once", dir.display()));
                vm::power_off(&dir)?;
                check_cancel(out.cancel())?;
                unlock_loop_end = Instant::now() + timeout(150);
                dir = start_qemu(&vm, paths, retry_icon.take().expect("restart was enabled"), headless, out)?;
            }
            outcome => {
                if check_cancel(out.cancel()).is_err() && crate::status::alive(&dir) {
                    if guest_up { shutdown(&dir, out)?; } else { vm::power_off(&dir)?; }
                }
                return outcome.map(|_| ());
            }
        }
    }
}

/// Wait for the control socket to come up without blocking or shutting down a displayed phone.
pub fn wait_for_guest_tools(dir: &Path, out: &Emitter) -> io::Result<()> {
    let run = vm::Run::read(dir)?;
    let guest = run.guest().with_cancel(out.cancel());
    while crate::status::alive(dir) {
        check_cancel(out.cancel())?;
        if guest.healthy(timeout(3)).is_ok_and(|ready| ready) {
            return Ok(());
        }
        sleep_until(timeout(3), Instant::now() + timeout(3), out.cancel())?;
    }
    Err(io::Error::new(io::ErrorKind::NotConnected, "phone stopped"))
}

/// Whether launchd has begun shutting iOS down in this run (its serial log says so).
fn shutting_down(dir: &Path) -> bool {
    let Ok(log) = fs::read(dir.join("qemu.log")) else { return false };
    let has = |needle: &[u8]| log.windows(needle.len()).any(|w| w == needle);
    has(b"<Notice>: shutdown ") || has(b"System reboot initiated by")
}

/// Shuts iOS down through vphoned; powers QEMU off if that fails. A refused vsock connection never
/// reached vphoned, so nothing is shutting iOS down unless launchd already is (an earlier shutdown
/// ends vphoned first): then the power-off comes at once instead of after two minutes.
pub fn shutdown(dir: &Path, out: &Emitter) -> io::Result<()> {
    if dir.join("stopped").is_file() { return Ok(()); }
    vm::remove_pause_marker(dir)?;
    let run = vm::Run::read(dir)?;
    let failure = run.guest().rpc("system.shutdown", json!({"force":true}), timeout(120)).err();
    let unreachable = failure.as_ref().is_some_and(|e| e.kind() == io::ErrorKind::ConnectionRefused) && !shutting_down(dir);
    if let Err(e) = vm::wait_stopped(dir, if unreachable { Duration::ZERO } else { timeout(120) }) {
        let why = match failure {
            Some(failure) if unreachable => format!("vphoned is not running ({failure})"),
            Some(failure) => failure.to_string(),
            None => e.to_string(),
        };
        warn(out, &format!("graceful shutdown failed: {why}; powering the VM off"));
        vm::power_off(dir)?;
    }
    Ok(())
}

pub fn glass(dir: &Path, out: &Emitter) -> io::Result<()> {
    let run = vm::Run::read(dir)?;
    let g = run.guest().with_cancel(out.cancel());
    let restore_pause = dir.join(vm::PAUSE_READY).is_file();
    vm::remove_pause_marker(dir)?;
    let result = (|| {
        let enabled = g.toggle_glass()?;
        let mut watch = BootWatch::new(dir, out.cancel());
        let deadline = Instant::now() + timeout(90);
        sleep_until(timeout(3), deadline, out.cancel())?;
        let wait = watch.wait(deadline.saturating_duration_since(Instant::now()), timeout(3), "SpringBoard's Lock Screen", |remaining| {
            Ok(locked(&g.lock(remaining.min(timeout(30)))?).then_some(()))
        });
        if let Err(e) = wait {
            if e.kind() != io::ErrorKind::TimedOut { return Err(e); }
        }
        unlock(&run, &mut watch, timeout(300), None, out)?;
        Ok::<_, io::Error>(enabled)
    })();
    if restore_pause && crate::status::alive(dir) {
        fs::File::create(dir.join(vm::PAUSE_READY))?;
    }
    let enabled = result?;
    out.out(format!("{{\"liquid_glass\":\"{}\"}}", if enabled { "on" } else { "off" }));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::job::{Event, Job, Log};
    use crate::vm::test_support::*;
    use socket2::{Domain, SockAddr, Socket, Type};
    use std::io::{Read, Write};
    use std::net::TcpStream;
    use std::sync::{Arc, Mutex};

    /// virtio-vsock-uds's host side for a guest port nobody listens on: it reads CONNECT and
    /// closes the connection without "OK".
    fn refusing_vsock(path: &Path) -> thread::JoinHandle<()> {
        let listener = Socket::new(Domain::UNIX, Type::STREAM, None).unwrap();
        listener.bind(&SockAddr::unix(path).unwrap()).unwrap();
        listener.listen(4).unwrap();
        thread::spawn(move || {
            let (sock, _) = listener.accept().unwrap();
            let _ = TcpStream::from(sock).read(&mut [0; 13]);
        })
    }

    fn run_shutdown(run: &Path) -> (Option<i32>, Vec<String>, Duration) {
        let log: Log = Arc::new(Mutex::new(None));
        let dir = run.to_path_buf();
        let started = Instant::now();
        let mut job = Job::native("shutdown", &log, move |out| shutdown(&dir, out)).unwrap();
        let mut errors = Vec::new();
        loop {
            match job.next(Duration::from_secs(1)) {
                Some(Event::Exit(code)) => return (code, errors, started.elapsed()),
                Some(Event::Err(line)) => errors.push(line),
                _ => assert!(started.elapsed() < Duration::from_secs(150), "shutdown hung"),
            }
        }
    }

    #[test]
    fn unlock_retries_a_late_snapshot_and_swipes_after_startup() {
        let (_scratch, run) = scratch();
        fs::write(run.join("state.json"), "{}").unwrap();
        let path = run.join("v.sock");
        let listener = Socket::new(Domain::UNIX, Type::STREAM, None).unwrap();
        listener.bind(&SockAddr::unix(&path).unwrap()).unwrap();
        listener.listen(4).unwrap();
        let server = thread::spawn(move || {
            let rpc = |method, result: Option<Value>| {
                let (sock, _) = listener.accept().unwrap();
                sock.set_read_timeout(Some(timeout(3))).unwrap();
                let mut wire = BufReader::new(TcpStream::from(sock));
                let mut line = String::new();
                wire.read_line(&mut line).unwrap();
                assert_eq!(line, "CONNECT 1339\n");
                wire.get_mut().write_all(b"OK 7\n").unwrap();
                let mut length = None;
                loop {
                    line.clear();
                    assert_ne!(wire.read_line(&mut line).unwrap(), 0);
                    if line == "\r\n" { break; }
                    if let Some(value) = line.strip_prefix("Content-Length: ") {
                        length = Some(value.trim().parse::<usize>().unwrap());
                    }
                }
                let mut body = vec![0; length.unwrap()];
                wire.read_exact(&mut body).unwrap();
                let request: Value = serde_json::from_slice(&body).unwrap();
                assert_eq!(request["method"], method);
                if let Some(result) = result {
                    let body = json!({"result":result}).to_string();
                    write!(wire.get_mut(), "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{body}", body.len()).unwrap();
                } else {
                    // No response: keep the socket open until the guest helper times out.
                    assert_eq!(wire.read(&mut [0]).unwrap(), 0);
                }
                request
            };
            let unlocked = json!({"lock":{"locked":false,"screen_off":false}});
            rpc("device.snapshot", None);
            rpc("device.snapshot", Some(unlocked.clone()));
            assert_eq!(rpc("notify.state", Some(json!({"state":0})))["params"]["name"], SPRINGBOARD);
            rpc("device.snapshot", Some(json!({"lock":{"locked":true,"screen_off":false}})));
            assert_eq!(rpc("notify.state", Some(json!({"state":1})))["params"]["name"], SPRINGBOARD);
            for phase in ["down"].into_iter().chain(["move"; 12]).chain(["up"]) {
                let req = rpc("input.touch", Some(json!({})));
                assert_eq!(req["params"]["phase"], phase);
                assert_eq!(req["params"]["edge"], 2);
            }
            rpc("device.snapshot", Some(unlocked));
        });
        let log: Log = Arc::new(Mutex::new(None));
        let mut job = Job::native("unlock", &log, move |out| {
            let mut watch = BootWatch::new(&run, out.cancel());
            let guest = Guest::new(&path).with_cancel(out.cancel());
            assert!(swipe_until_unlocked(&mut watch, &guest, Instant::now() + timeout(6),
                Duration::from_millis(500), out)?);
            Ok(())
        }).unwrap();
        assert!(matches!(job.next(timeout(7)), Some(Event::Out(line)) if line.contains("unlocked by a vphoned edge swipe")));
        assert!(matches!(job.next(timeout(1)), Some(Event::Exit(Some(0)))));
        server.join().unwrap();
    }

    #[test]
    fn an_unlocked_guest_presenting_frames_is_available_even_when_vphoned_refuses() {
        let (_scratch, run) = scratch();
        let mut qemu = sleeper();
        write_run(&run, &qemu);
        fs::write(run.join("qemu.log"), b"Got first unlock unregistering for AKS events\n\
            reims-vgpu stats: port 0: guest 2.0/s, max gap 820.0 ms; window 2.0/s, max gap 21923.4 ms\n").unwrap();
        let vsock = refusing_vsock(&run.join("v.sock"));
        let dir = run.clone();
        let log: Log = Arc::new(Mutex::new(None));
        let mut job = Job::native("health", &log, move |out| {
            let run = vm::Run::read(&dir)?;
            let mut watch = BootWatch::new(&dir, out.cancel());
            assert!(matches!(boot_health(&run, &mut watch, false, Duration::ZERO, out)?, BootHealth::DisplayOnly));
            Ok(())
        }).unwrap();
        let end = Instant::now() + timeout(3);
        let mut code = None;
        while Instant::now() < end {
            if let Some(Event::Exit(exit)) = job.next(Duration::from_millis(50)) {
                code = exit;
                break;
            }
        }
        job.kill();
        let still_running = qemu.try_wait().unwrap().is_none();
        if still_running { qemu.kill().unwrap(); }
        qemu.wait().unwrap();
        vsock.join().unwrap();
        assert_eq!(code, Some(0));
        assert!(still_running && !run.join("stop").exists());
    }

    #[test]
    fn a_refused_vsock_powers_off_at_once() {
        let (_scratch, run) = scratch();
        let qemu = sleeper();
        let pid = qemu.id();
        write_run(&run, &qemu);
        let vsock = refusing_vsock(&run.join("v.sock"));
        let supervisor = fake_supervisor(run.clone(), qemu);
        let (code, errors, took) = run_shutdown(&run);
        supervisor.join().unwrap();
        vsock.join().unwrap();
        assert_eq!(code, Some(0), "{errors:?}");
        assert!(errors.iter().any(|l| l.contains("vphoned is not running")), "{errors:?}");
        assert!(took < Duration::from_secs(20), "took {took:?}");
        assert!(run.join("stopped").is_file() && !vm::process_alive(pid));
    }

    #[test]
    fn a_guest_already_shutting_down_gets_its_time() {
        let (_scratch, run) = scratch();
        let qemu = sleeper();
        write_run(&run, &qemu);
        fs::write(run.join("qemu.log"),
            "com.apple.xpc.launchd|2026-11-28 06:44:00.0 (system) <Notice>: System reboot initiated by: vphoned[93]\n").unwrap();
        let vsock = refusing_vsock(&run.join("v.sock"));
        let supervisor = fake_supervisor(run.clone(), qemu);
        let stop = run.join("stop");
        let guest = thread::spawn(move || { thread::sleep(Duration::from_secs(2)); fs::File::create(stop).unwrap(); });
        let (code, errors, took) = run_shutdown(&run);
        for job in [supervisor, vsock, guest] { job.join().unwrap(); }
        assert_eq!(code, Some(0), "{errors:?}");
        assert!(errors.is_empty(), "powered off a guest that was shutting down: {errors:?}");
        assert!(took >= Duration::from_secs(2));
    }
}
