//! Warwin.exe: opens itself in the Rio terminal, checks the runtime, lets you pick a phone and its
//! display, boots it through setup/warwin.py with friendly progress, then shows live status with
//! [s]creenshot, [r]estart, [d]etach and [q]uit.

mod job;
mod layout;
mod phone;
mod status;
mod term;
mod ui;

use std::collections::VecDeque;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use job::{Event, Job, Log};
use layout::{Layout, Paths};
use phone::{Action, Phone, Translator};
use term::{Console, Key};
use ui::{ACCENT, BOLD, Choice, DIM, GREEN, Mark, RED, RESET, Steps, TEXT, YELLOW};
use windows_sys::Win32::Foundation::{CloseHandle, ERROR_ALREADY_EXISTS, GetLastError, SYSTEMTIME};
use windows_sys::Win32::System::SystemInformation::GetLocalTime;
use windows_sys::Win32::System::Threading::{CreateMutexW, OpenMutexW, SYNCHRONIZATION_SYNCHRONIZE};
use windows_sys::Win32::UI::WindowsAndMessaging::{FindWindowW, IsIconic, SW_RESTORE, SetForegroundWindow, ShowWindow};

const USAGE: &str = "Warwin.exe [--here]\n\n\
    Opens Warwin in the Rio terminal (C:\\Program Files\\Rio\\rio.exe, or $WARWIN_RIO), or in this\n\
    console when Rio is missing or with --here.";

const RIO_CONFIG: &str = include_str!("../res/rio.toml");

fn in_rio() -> bool {
    env::var_os("WARWIN_IN_RIO").is_some() || env::var("TERM_PROGRAM").is_ok_and(|t| t.eq_ignore_ascii_case("rio"))
}

fn find_rio() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = env::var_os("WARWIN_RIO").map(PathBuf::from).into_iter().collect();
    for (var, sub) in [("ProgramFiles", r"Rio\rio.exe"), ("LOCALAPPDATA", r"Programs\Rio\rio.exe")] {
        if let Some(base) = env::var_os(var) {
            candidates.push(Path::new(&base).join(sub));
        }
    }
    if let Some(path) = env::var_os("PATH") {
        candidates.extend(env::split_paths(&path).map(|d| d.join("rio.exe")));
    }
    candidates.into_iter().find(|p| p.is_file())
}

/// Starts `rio -e Warwin.exe ...` with Warwin's own Rio settings; false if Rio is missing or failed.
fn relaunch_in_rio(args: &[String]) -> bool {
    let (Some(rio), Ok(exe)) = (find_rio(), env::current_exe()) else { return false };
    let Some(dir) = exe.parent() else { return false };
    // Rio reads (and writes its shell integration into) RIO_CONFIG_HOME instead of %LOCALAPPDATA%\rio.
    let config = if dir.join("runtime").is_dir() { dir.join("runtime/rio") } else { dir.join("rio") };
    let file = config.join("config.toml");
    if fs::read_to_string(&file).ok().as_deref() != Some(RIO_CONFIG) {
        let _ = fs::create_dir_all(&config).and_then(|_| fs::write(&file, RIO_CONFIG));
    }
    Command::new(rio)
        .args(["--title-placeholder", "Warwin", "-w"])
        .arg(dir)
        .arg("-e")
        .arg(&exe)
        .args(args)
        .env("WARWIN_IN_RIO", "1")
        .env("RIO_CONFIG_HOME", &config)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .is_ok()
}

fn local_time() -> SYSTEMTIME {
    let mut t: SYSTEMTIME = unsafe { std::mem::zeroed() };
    unsafe { GetLocalTime(&mut t) };
    t
}

fn stamp() -> String {
    let t = local_time();
    format!("{:04}{:02}{:02}-{:02}{:02}{:02}", t.wYear, t.wMonth, t.wDay, t.wHour, t.wMinute, t.wSecond)
}

const INSTANCE: &str = "Local\\Warwin.App\0";

/// One Warwin window at a time: two would drive the same phones.
fn single_instance() -> bool {
    let name: Vec<u16> = INSTANCE.encode_utf16().collect();
    let handle = unsafe { CreateMutexW(std::ptr::null(), 0, name.as_ptr()) };
    // The handle stays open for the life of the process.
    !handle.is_null() && unsafe { GetLastError() } != ERROR_ALREADY_EXISTS
}

/// When Warwin is already open, brings its window to the front instead of opening another.
fn raise_existing() -> bool {
    let name: Vec<u16> = INSTANCE.encode_utf16().collect();
    let mutex = unsafe { OpenMutexW(SYNCHRONIZATION_SYNCHRONIZE, 0, name.as_ptr()) };
    if mutex.is_null() {
        return false;
    }
    unsafe { CloseHandle(mutex) };
    let title: Vec<u16> = "Warwin\0".encode_utf16().collect();
    let window = unsafe { FindWindowW(std::ptr::null(), title.as_ptr()) };
    if window.is_null() {
        return false;
    }
    unsafe {
        if IsIconic(window) != 0 {
            ShowWindow(window, SW_RESTORE);
        }
        SetForegroundWindow(window);
    }
    true
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.iter().any(|a| a == "-h" || a == "--help" || a == "/?") {
        if term::attached() {
            println!("{USAGE}");
        }
        return ExitCode::SUCCESS;
    }
    let here = args.iter().any(|a| a == "--here");
    if !here && !in_rio() && (raise_existing() || relaunch_in_rio(&args)) {
        return ExitCode::SUCCESS;
    }
    std::panic::set_hook(Box::new(|info| {
        eprintln!("\x1b[0m\x1b[?25h\nWarwin crashed: {info}");
        thread::sleep(Duration::from_secs(30));
    }));
    let console = Console::open();
    let code = App::start(&console).map_or(ExitCode::FAILURE, |app| app.run());
    drop(console);
    code
}

struct App<'a> {
    console: &'a Console,
    layout: Layout,
    paths: Paths,
    log: Log,
}

enum Boot {
    Ready(PathBuf),
    Cancelled,
    Failed,
}

enum End {
    Quit,
    Detach,
    Restart,
    Stopped,
}

fn fail_and_wait(console: &Console, steps: &mut Steps, why: &str) {
    steps.fail(why);
    ui::pause(console, "Press any key to close.");
}

/// Runs `qemu-system-aarch64 --version` with its DLL folder first on PATH (as the supervisor
/// does): proves it starts, and gives its version.
fn qemu_version(paths: &Paths) -> Result<String, String> {
    if !paths.qemu.is_file() {
        return Err(format!("not found: {}", paths.qemu.display()));
    }
    let mut search = vec![paths.dlls.clone()];
    search.extend(env::var_os("PATH").map(|p| env::split_paths(&p).collect::<Vec<_>>()).unwrap_or_default());
    let out = Command::new(&paths.qemu)
        .arg("--version")
        .env("PATH", env::join_paths(search).map_err(|e| e.to_string())?)
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .map_err(|e| format!("{}: {e}", paths.qemu.display()))?;
    let text = String::from_utf8_lossy(&out.stdout);
    match text.lines().next().and_then(|l| l.rsplit(' ').next()) {
        Some(version) if out.status.success() => Ok(version.to_string()),
        _ => Err(format!("{} does not start ({}); missing DLLs?", paths.qemu.display(), out.status)),
    }
}

/// The NVIDIA GPU from nvidia-smi, else whether a Vulkan loader is installed.
fn gpu() -> Result<String, String> {
    let smi = Command::new("nvidia-smi")
        .args(["--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output();
    if let Some(out) = smi.ok().filter(|o| o.status.success()) {
        let text = String::from_utf8_lossy(&out.stdout);
        if let Some(line) = text.lines().next() {
            let parts: Vec<&str> = line.split(',').map(str::trim).collect();
            if let [name, driver, memory] = parts.as_slice() {
                let gb = memory.trim_end_matches(" MiB").parse::<f64>().map(|m| format!(" · {:.0} GB", m / 1024.0));
                return Ok(format!("{name} · driver {driver}{}", gb.unwrap_or_default()));
            }
        }
    }
    let system = env::var_os("SystemRoot").map(PathBuf::from).unwrap_or_else(|| r"C:\Windows".into());
    if system.join(r"System32\vulkan-1.dll").is_file() {
        Ok("Vulkan runtime installed".into())
    } else {
        Err("no Vulkan runtime (vulkan-1.dll); install your GPU driver".into())
    }
}

impl App<'_> {
    fn start(console: &Console) -> Option<App<'_>> {
        ui::banner(console);
        let mut steps = Steps::new(console);
        if !single_instance() {
            steps.line(Mark::Warn, "Warwin is already open in another window.");
            ui::pause(console, "Press any key to close.");
            return None;
        }
        // "loading up" while the checks run side by side.
        let layout = match Layout::find() {
            Ok(l) => Arc::new(l),
            Err(e) => {
                fail_and_wait(console, &mut steps, &e);
                return None;
            }
        };
        let found = Arc::new(Mutex::new(None));
        let (layout2, found2) = (layout.clone(), found.clone());
        let checks = thread::spawn(move || {
            let paths = layout2.paths();
            let qemu = paths.as_ref().ok().map(qemu_version);
            *found2.lock().unwrap() = Some((paths, qemu));
        });
        let gpu_check = thread::spawn(gpu);
        let started = Instant::now();
        let mut dots = 0;
        while !checks.is_finished() || !gpu_check.is_finished() || dots < 4 {
            console.write(&format!(
                "\r  {ACCENT}[*]{RESET} {TEXT}loading up {}{RESET}\x1b[K",
                ".".repeat(dots % 8 + 1)
            ));
            dots += 1;
            thread::sleep(Duration::from_millis(120));
        }
        let _ = checks.join();
        let gpu = gpu_check.join().unwrap_or_else(|_| Err("check failed".into()));
        console.write(&format!(
            "\r  {GREEN}[*]{RESET} {TEXT}loading up ....{RESET}  {DIM}{}{RESET}\x1b[K\n",
            ui::elapsed(started.elapsed())
        ));
        let (paths, qemu) = found.lock().unwrap().take().unwrap();
        let row = |steps: &mut Steps, mark, label: &str, text: &str| {
            steps.line(mark, &format!("{label:<8} {text}"));
        };
        let layout = Arc::try_unwrap(layout).ok().unwrap();
        match &layout.runtime {
            Some(r) => row(&mut steps, Mark::Done, "Runtime", &format!("packaged · {}", r.display())),
            None => row(&mut steps, Mark::Done, "Runtime", &format!("developer checkout · {}", layout.scripts.display())),
        }
        let paths = match paths {
            Ok(p) => p,
            Err(e) => {
                fail_and_wait(console, &mut steps, &format!("Python: {e}"));
                return None;
            }
        };
        row(&mut steps, Mark::Done, "Python", &paths.python_version);
        match qemu.unwrap_or_else(|| Err("was not checked".into())) {
            Ok(version) => row(&mut steps, Mark::Done, "QEMU", &version),
            Err(why) => {
                fail_and_wait(console, &mut steps, &format!("QEMU {why}"));
                return None;
            }
        }
        match &gpu {
            Ok(g) => row(&mut steps, Mark::Done, "GPU", g),
            Err(e) => row(&mut steps, Mark::Warn, "GPU", e),
        }
        let logs = paths.app.join("logs");
        let log_file = fs::create_dir_all(&logs).ok().and_then(|_| {
            prune(&logs, "warwin-", 10);
            fs::File::create(logs.join(format!("warwin-{}.log", stamp()))).ok()
        });
        Some(App { console, layout, paths, log: Arc::new(Mutex::new(log_file)) })
    }

    fn phone_dir(&self, name: &str) -> PathBuf {
        self.paths.phones.join(name)
    }

    fn setup(&self, name: Option<&str>) -> Command {
        let mut command = self.layout.python(&self.layout.setup());
        command.args(name).arg("--library").arg(&self.paths.phones);
        command
    }

    fn list(&self) -> Result<Vec<Phone>, String> {
        let out = self.setup(None).arg("--list").stderr(Stdio::piped()).stdout(Stdio::piped()).output();
        let out = out.map_err(|e| e.to_string())?;
        if !out.status.success() {
            let err = String::from_utf8_lossy(&out.stderr);
            return Err(err.lines().last().unwrap_or("warwin.py --list failed").to_string());
        }
        Ok(phone::parse_list(&String::from_utf8_lossy(&out.stdout)))
    }

    fn run(self) -> ExitCode {
        let console = self.console;
        let mut steps = Steps::new(console);
        let mut again: Option<String> = None;
        loop {
            // A restart or a start-again keeps the phone and its display; no menus.
            let (name, extra): (String, &[&str]) = match again.take() {
                Some(name) => (name, &[]),
                None => {
                    let Some(name) = self.pick_phone(&mut steps) else { return ExitCode::SUCCESS };
                    let Some(extra) = self.pick_display(&name) else { return ExitCode::SUCCESS };
                    (name, extra)
                }
            };
            let run = match self.boot(&mut steps, &name, extra) {
                Boot::Ready(run) => run,
                Boot::Cancelled => return self.bye(&mut steps, "Cancelled.", 1500),
                Boot::Failed => {
                    if self.ask(" Enter: try again · q: quit ") {
                        continue;
                    }
                    return ExitCode::FAILURE;
                }
            };
            match self.monitor(&name, &run) {
                End::Quit => {
                    self.stop(&mut steps, &name, Some(&run));
                    return self.bye(&mut steps, "Bye!", 1200);
                }
                End::Detach => {
                    steps.line(Mark::Info, &format!("{name} keeps running. Open Warwin again to reconnect."));
                    return self.bye(&mut steps, "", 2500);
                }
                End::Restart => {
                    self.stop(&mut steps, &name, Some(&run));
                    again = Some(name);
                }
                End::Stopped => {
                    steps.line(Mark::Warn, &format!("{name} stopped (its window was closed or QEMU exited)."));
                    if !self.ask(" Enter: start it again · q: quit ") {
                        return ExitCode::SUCCESS;
                    }
                    again = Some(name);
                }
            }
        }
    }

    fn bye(&self, steps: &mut Steps, text: &str, ms: u64) -> ExitCode {
        if !text.is_empty() {
            steps.line(Mark::Done, text);
        }
        thread::sleep(Duration::from_millis(ms));
        ExitCode::SUCCESS
    }

    /// Enter / r / s: yes; q, Esc, Ctrl+C: no.
    fn ask(&self, prompt: &str) -> bool {
        loop {
            match ui::pause(self.console, prompt) {
                Key::Enter | Key::Char('r' | 's' | 'y') => return true,
                Key::Char('q' | 'n') | Key::Escape | Key::Interrupt => return false,
                _ => {}
            }
        }
    }

    fn pick_phone(&self, steps: &mut Steps) -> Option<String> {
        let phones = match self.list() {
            Ok(p) => p,
            Err(e) => {
                steps.line(Mark::Fail, &format!("Listing phones failed: {e}"));
                ui::pause(self.console, "Press any key to close.");
                return None;
            }
        };
        if phones.is_empty() {
            steps.line(Mark::Warn, &format!("No phones yet in {}", self.paths.phones.display()));
            let create = self.layout.scripts.join("setup/create-phone.py");
            let hint = match &self.layout.runtime {
                None => format!("Create one:  {} {} --name myphone", self.layout.python.display(), create.display()),
                Some(_) => "Create one with setup\\create-phone.py --name myphone in the developer workspace (D:\\warwin\\dev\\warwin)".into(),
            };
            steps.line(Mark::Info, &hint);
            ui::pause(self.console, "Press any key to close.");
            return None;
        }
        let describe = |p: &Phone| match &p.mode {
            None => "stopped".to_string(),
            Some(m) if m == "normal" => "running".to_string(),
            Some(m) => format!("running ({m})"),
        };
        if let [only] = phones.as_slice() {
            steps.line(Mark::Done, &format!("Phone    {} · {}", only.name, describe(only)));
            return Some(only.name.clone());
        }
        let items: Vec<(String, String)> = phones.iter().map(|p| (p.name.clone(), describe(p))).collect();
        let default = phones.iter().position(|p| p.mode.is_some()).unwrap_or(0);
        match ui::menu(self.console, "Phone", &items, default, None, Some(8)) {
            Choice::Picked(i) => Some(phones[i].name.clone()),
            Choice::Quit => None,
        }
    }

    /// The display menu; returns warwin.py's extra arguments (none when the scale stays).
    fn pick_display(&self, name: &str) -> Option<&'static [&'static str]> {
        let current = phone::display(&self.phone_dir(name));
        let items: Vec<(String, String)> =
            phone::DISPLAYS.iter().map(|(label, note, _, _)| (label.to_string(), note.to_string())).collect();
        let at = current.as_ref().map(|(s, _)| (*s as usize).clamp(1, 3) - 1);
        let tag = current.as_ref().map(|(_, size)| format!("current, {size}"));
        let tag = at.zip(tag.as_deref());
        match ui::menu(self.console, "Display", &items, at.unwrap_or(0), tag, Some(6)) {
            Choice::Picked(i) if current.as_ref().is_some_and(|(s, _)| *s == phone::DISPLAYS[i].3) => Some(&[]),
            Choice::Picked(i) => Some(phone::DISPLAYS[i].2),
            Choice::Quit => None,
        }
    }

    fn boot(&self, steps: &mut Steps, name: &str, extra: &[&str]) -> Boot {
        let console = self.console;
        let mut command = self.setup(Some(name));
        command.args(extra);
        if env::var_os("REIMS_VGPU_STATS").is_none() {
            // One stderr line a second in qemu.log: the frame rate in the status line.
            command.env("REIMS_VGPU_STATS", "1");
        }
        let started = Instant::now();
        let already = phone::active_run(&self.phone_dir(name));
        steps.begin(if already.is_some() { "Connecting to the running phone" } else { "Preparing" });
        let mut job = match Job::spawn(command, &self.log) {
            Ok(j) => j,
            Err(e) => {
                steps.fail(&format!("cannot run {}: {e}", self.layout.python.display()));
                return Boot::Failed;
            }
        };
        let mut translator = Translator::default();
        let mut run = already;
        let mut ready = None;
        let mut error = None;
        let mut guest_up = false;
        let mut tail: VecDeque<String> = VecDeque::new();
        console.drain();
        loop {
            while let Some(event) = job.next(Duration::ZERO) {
                let line = match event {
                    Event::Out(l) | Event::Err(l) => l,
                    Event::Exit(code) => {
                        return match (code, ready) {
                            (Some(0), Some(r)) => {
                                steps.done();
                                steps.line(Mark::Done, &format!("{name} is ready  ·  {}", ui::elapsed(started.elapsed())));
                                Boot::Ready(r)
                            }
                            _ => {
                                let why = error.unwrap_or_else(|| {
                                    let lines: Vec<String> = tail.iter().rev().take(6).rev().cloned().collect();
                                    if lines.is_empty() { format!("warwin.py exited with {code:?}") } else { lines.join("\n") }
                                });
                                steps.fail(&why);
                                Boot::Failed
                            }
                        };
                    }
                };
                if !line.trim().is_empty() {
                    tail.push_back(line.trim().to_string());
                    if tail.len() > 12 {
                        tail.pop_front();
                    }
                }
                match translator.line(&line) {
                    Action::Step(label) => {
                        guest_up |= label.starts_with("Unlocking") || label.starts_with("Giving apps");
                        let booting = label == "Booting iOS";
                        steps.begin(label);
                        if booting {
                            steps.detail("usually 1-3 minutes");
                        }
                    }
                    Action::Detail(d) => steps.detail(d),
                    Action::Info(t) => steps.line(Mark::Info, &t),
                    Action::Warn(t) => steps.line(Mark::Warn, &t),
                    Action::Error(t) => error = Some(t),
                    Action::Run(r) => run = Some(r),
                    Action::Ready(r) => ready = Some(r),
                    Action::Ignore => {}
                }
            }
            steps.tick();
            if let Some(Key::Char('q') | Key::Interrupt) = console.key(Duration::from_millis(50)) {
                job.kill();
                steps.fail("Cancelled");
                if let Some(run) = run.filter(|r| status::alive(r)) {
                    if guest_up {
                        self.stop(steps, name, Some(&run));
                    } else {
                        self.power_off(steps, &run);
                    }
                }
                return Boot::Cancelled;
            }
        }
    }

    /// Runs `command` as one step until it exits; true on success. Lines become the step's detail.
    fn step(&self, steps: &mut Steps, label: &str, command: Command) -> Result<(), String> {
        steps.begin(label);
        let mut job = Job::spawn(command, &self.log).map_err(|e| e.to_string())?;
        let mut last = String::new();
        loop {
            match job.next(Duration::from_millis(100)) {
                Some(Event::Out(l) | Event::Err(l)) => {
                    if !l.trim().is_empty() {
                        last = l.trim().trim_start_matches("error: ").to_string();
                        if !l.contains("[setup]") {
                            steps.detail(last.clone());
                        }
                    }
                }
                Some(Event::Exit(Some(0))) => {
                    steps.done();
                    return Ok(());
                }
                Some(Event::Exit(_)) => {
                    steps.fail("");
                    return Err(last);
                }
                None => steps.tick(),
            }
        }
    }

    /// Shuts iOS down through vphoned; powers QEMU off if that fails.
    fn stop(&self, steps: &mut Steps, name: &str, run: Option<&Path>) {
        let mut command = self.setup(Some(name));
        command.arg("--stop");
        if let Err(why) = self.step(steps, "Shutting down iOS", command) {
            steps.line(Mark::Warn, &format!("graceful shutdown failed: {why}"));
            if let Some(run) = run.filter(|r| status::alive(r)) {
                self.power_off(steps, run);
            }
        }
    }

    fn power_off(&self, steps: &mut Steps, run: &Path) {
        let mut command = self.layout.python(&self.layout.tool("windows_vm.py"));
        command.arg("stop").arg(run);
        if let Err(why) = self.step(steps, "Powering QEMU off", command) {
            steps.line(Mark::Fail, &why);
        }
    }

    fn monitor(&self, name: &str, run: &Path) -> End {
        let console = self.console;
        let display = phone::display(&self.phone_dir(name)).map(|(s, size)| format!("{s}x {size}")).unwrap_or_default();
        console.write(&format!(
            "\n  {ACCENT}[s]{RESET} screenshot   {ACCENT}[r]{RESET} restart   {ACCENT}[d]{RESET} detach   \
             {ACCENT}[q]{RESET} quit {DIM}(stops the phone){RESET}\n\n"
        ));
        let mut watch = status::Watch::new(run);
        let mut shot: Option<(Job, PathBuf, String)> = None;
        let mut status = String::new();
        let mut next = Instant::now();
        let say = |status: &str, mark: Mark, text: &str| {
            let (color, sign) = match mark {
                Mark::Done => (GREEN, "*"),
                Mark::Warn => (YELLOW, "!"),
                Mark::Fail => (RED, "x"),
                Mark::Info => (ACCENT, "i"),
            };
            let text = ui::fit(text, console.columns().saturating_sub(8));
            console.write(&format!("\r  {color}[{sign}]{RESET} {TEXT}{text}{RESET}\x1b[K\n{status}"));
        };
        loop {
            if Instant::now() >= next {
                next = (next + Duration::from_secs(1)).max(Instant::now());
                if !watch.alive() {
                    console.write("\r\x1b[K");
                    return End::Stopped;
                }
                status = format!("\r{}\x1b[K", status_line(name, &display, &watch.sample(), console.columns()));
                console.write(&status);
            }
            if let Some((job, file, last)) = &mut shot {
                while let Some(event) = job.next(Duration::ZERO) {
                    match event {
                        Event::Out(line) | Event::Err(line) if !line.trim().is_empty() => {
                            *last = line.trim().trim_start_matches("error: ").to_string();
                        }
                        Event::Exit(Some(0)) => {
                            say(&status, Mark::Done, &format!("Screenshot saved: {}", file.display()));
                            shot = None;
                            break;
                        }
                        Event::Exit(_) => {
                            say(&status, Mark::Warn, &format!("Screenshot failed: {last}"));
                            shot = None;
                            break;
                        }
                        _ => {}
                    }
                }
            }
            // Sleep to the next status update; poll a running screenshot more often.
            let mut wait = next.saturating_duration_since(Instant::now());
            if shot.is_some() {
                wait = wait.min(Duration::from_millis(250));
            }
            match console.key(wait) {
                Some(Key::Char('s')) if shot.is_none() => {
                    let dir = self.paths.app.join("screenshots");
                    let file = dir.join(format!("{name}-{}.png", stamp()));
                    let _ = fs::create_dir_all(&dir);
                    let mut command = self.layout.python(&self.layout.tool("warwin-sim.py"));
                    command.args(["io", "screenshot"]).arg(&file).arg("--vm").arg(run);
                    match Job::spawn(command, &self.log) {
                        Ok(job) => {
                            say(&status, Mark::Info, "Taking a screenshot ...");
                            shot = Some((job, file, String::new()));
                        }
                        Err(e) => say(&status, Mark::Fail, &format!("Screenshot: {e}")),
                    }
                }
                Some(Key::Char('r')) => {
                    console.write("\r\x1b[K");
                    return End::Restart;
                }
                Some(Key::Char('d')) => {
                    console.write("\r\x1b[K");
                    return End::Detach;
                }
                Some(Key::Char('q') | Key::Interrupt) => {
                    console.write("\r\x1b[K");
                    return End::Quit;
                }
                _ => {}
            }
        }
    }
}

fn clock(d: Duration) -> String {
    let s = d.as_secs();
    format!("{}:{:02}:{:02}", s / 3600, s / 60 % 60, s % 60)
}

/// `● final-1 1x 448x932 │ 24 fps │ QEMU 17% CPU · 3.4 GB │ up 0:12:31`, cut to the window width.
fn status_line(name: &str, display: &str, s: &status::Sample, columns: usize) -> String {
    let fps = match s.guest_fps {
        Some(f) if f >= 0.5 => {
            let color = if f >= 30.0 { GREEN } else if f >= 12.0 { YELLOW } else { TEXT };
            (format!("{f:.0} fps"), color)
        }
        Some(_) => ("idle".to_string(), DIM),
        None => ("– fps".to_string(), DIM),
    };
    let cpu = s.cpu_percent.map_or("–".into(), |c| format!("{c:.0}%"));
    let memory = s.memory_bytes.map_or(String::new(), |m| format!(" · {:.1} GB", m as f64 / (1u64 << 30) as f64));
    let parts: [(String, &str); 4] = [
        (format!("{name} {display}"), TEXT),
        fps,
        (format!("QEMU {cpu} CPU{memory}"), TEXT),
        (format!("up {}", clock(s.uptime)), DIM),
    ];
    let mut out = format!("  {GREEN}●{RESET} ");
    let mut width = 4;
    for (i, (text, color)) in parts.iter().enumerate() {
        let sep = if i == 0 { "" } else { "  │  " };
        let w = sep.chars().count() + text.chars().count();
        if width + w >= columns {
            break;
        }
        width += w;
        let bold = if i == 0 { BOLD } else { "" };
        out += &format!("{DIM}{sep}{RESET}{bold}{color}{text}{RESET}");
    }
    out
}

/// Keeps the newest `keep` files named `prefix*` in `dir`.
fn prune(dir: &Path, prefix: &str, keep: usize) {
    let Ok(entries) = fs::read_dir(dir) else { return };
    let mut files: Vec<PathBuf> = entries
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.file_name().is_some_and(|n| n.to_string_lossy().starts_with(prefix)))
        .collect();
    files.sort();
    let excess = files.len().saturating_sub(keep.saturating_sub(1));
    for old in &files[..excess] {
        let _ = fs::remove_file(old);
    }
}
