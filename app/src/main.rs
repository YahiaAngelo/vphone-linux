//! Warwin.exe: opens itself in the Rio terminal (installing Rio per-user when it is missing),
//! checks the runtime and the GPU, sets up a first phone when there is none, lets you pick a phone
//! and its display, boots it with friendly progress, then shows live status with [s]creenshot,
//! [i]nstall app, [h]eadless mode, [m]cp, register [c]lients, [r]estart, [d]etach and [q]uit.

#![feature(windows_process_extensions_raw_attribute)]

mod bootlog;
mod dialog;
mod guest;
mod job;
mod layout;
mod mcp;
mod native;
mod panel;
mod phone;
mod setup;
mod splash;
mod status;
mod store;
mod term;
mod ui;
mod vm;
mod vm_config;
mod window;
mod window_actions;

use std::collections::VecDeque;
use std::env;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};
use std::sync::mpsc::Receiver;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use job::{Event, Job, Log};
use layout::{Layout, Paths};
use phone::{Action, Creation, Phone, Translator};
use term::{Console, Key};
use ui::{ACCENT, Choice, DIM, GREEN, Mark, RESET, Steps, TEXT};
use windows_sys::Win32::Foundation::{CloseHandle, ERROR_ALREADY_EXISTS, GetLastError, SYSTEMTIME};
use windows_sys::Win32::System::SystemInformation::GetLocalTime;
use windows_sys::Win32::System::Threading::{CreateMutexW, OpenMutexW, SYNCHRONIZATION_SYNCHRONIZE};
use windows_sys::Win32::UI::WindowsAndMessaging::{FindWindowW, IsIconic, SW_RESTORE, SetForegroundWindow, ShowWindow};

const USAGE: &str = "Warwin.exe [--here] [--headless] [APP.ipa ...]\n\
    Warwin.exe --ipatool [options] {search,download} ...\n\n\
    Opens Warwin in the Rio terminal, or in this console with --here. Rio is looked for in\n\
    C:\\Program Files\\Rio, %LOCALAPPDATA%\\Programs\\Rio, PATH and Warwin's runtime\\rio; when it is\n\
    missing, Warwin installs Rio's official portable build there (per-user, no administrator).\n\
    WARWIN_RIO=PATH uses that rio.exe; WARWIN_RIO=none never uses Rio (this console instead);\n\
    WARWIN_RIO=own uses only Warwin's own copy (installing it when missing).\n\
    Existing phones boot and run through Warwin's native launcher and supervisor;\n\
    WARWIN_PYTHON=1 (or WARWIN_NATIVE=0) uses the original Python ones instead.\n\
    WARWIN_SETUP_PROGRESS=1 shows measured progress and named stages during phone creation.\n\
    --headless starts a stopped phone without opening its window (setup still uses a window).\n\
    WARWIN_MCP=1 starts the loopback MCP server when the phone is ready.\n\
    .ipa files given (or dropped on Warwin.exe) are installed into the running phone.";

const RIO_CONFIG: &str = include_str!("../res/rio.toml");

fn in_rio() -> bool {
    env::var_os("WARWIN_IN_RIO").is_some() || env::var("TERM_PROGRAM").is_ok_and(|t| t.eq_ignore_ascii_case("rio"))
}

fn exe_dir() -> Option<PathBuf> {
    env::current_exe().ok()?.parent().map(Path::to_path_buf)
}

/// Warwin's own folder beside Warwin.exe: `runtime\` in the app, the exe's folder otherwise.
fn own_dir(dir: &Path) -> PathBuf {
    if dir.join("runtime").is_dir() { dir.join("runtime") } else { dir.to_path_buf() }
}

/// Warwin's Rio folder: its settings, and rio.exe when Warwin installed it.
fn rio_home(dir: &Path) -> PathBuf {
    own_dir(dir).join("rio")
}

fn rio_setting() -> String {
    env::var("WARWIN_RIO").unwrap_or_default()
}

fn rio_off() -> bool {
    matches!(rio_setting().to_ascii_lowercase().as_str(), "none" | "off" | "0")
}

/// Rio as $WARWIN_RIO selects it (see USAGE).
fn find_rio() -> Option<PathBuf> {
    let setting = rio_setting();
    let own = exe_dir().map(|d| rio_home(&d).join("rio.exe"));
    if rio_off() {
        return None;
    }
    if setting.eq_ignore_ascii_case("own") {
        return own.filter(|p| p.is_file());
    }
    let mut candidates: Vec<PathBuf> = (!setting.is_empty()).then(|| PathBuf::from(&setting)).into_iter().collect();
    for (var, sub) in [("ProgramFiles", r"Rio\rio.exe"), ("LOCALAPPDATA", r"Programs\Rio\rio.exe")] {
        if let Some(base) = env::var_os(var) {
            candidates.push(Path::new(&base).join(sub));
        }
    }
    if let Some(path) = env::var_os("PATH") {
        candidates.extend(env::split_paths(&path).map(|d| d.join("rio.exe")));
    }
    candidates.extend(own);
    candidates.into_iter().find(|p| p.is_file())
}

/// Starts `rio -e Warwin.exe ...` with Warwin's own Rio settings; false if it failed.
/// `installed`: Warwin has just installed this Rio (the new window says so).
fn relaunch_in_rio(rio: &Path, args: &[String], installed: bool) -> bool {
    let (Ok(exe), Some(dir)) = (env::current_exe(), exe_dir()) else { return false };
    // Rio reads (and writes its shell integration into) RIO_CONFIG_HOME instead of %LOCALAPPDATA%\rio.
    let config = rio_home(&dir);
    let file = config.join("config.toml");
    if fs::read_to_string(&file).ok().as_deref() != Some(RIO_CONFIG) {
        let _ = fs::create_dir_all(&config).and_then(|_| fs::write(&file, RIO_CONFIG));
    }
    Command::new(rio)
        .args(["--title-placeholder", window::TITLE, "-w"])
        .arg(&dir)
        .arg("-e")
        .arg(&exe)
        .args(args)
        .env("WARWIN_IN_RIO", "1")
        .envs(installed.then(|| ("WARWIN_RIO_INSTALLED", rio.as_os_str())))
        .env("RIO_CONFIG_HOME", &config)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .is_ok()
}

/// What the window Warwin runs in is, for the start-up list.
enum Terminal {
    Rio,
    /// --here: this console, as asked.
    Here,
    /// This console, and why not Rio.
    Console(String, Mark),
}

/// .ipa files handed to a second Warwin.exe (dropped on it) wait here for the running one.
fn install_queue() -> Option<PathBuf> {
    exe_dir().map(|d| own_dir(&d).join("install-queue.txt"))
}

fn queue_installs(files: &[PathBuf]) {
    if let (Some(queue), false) = (install_queue(), files.is_empty()) {
        if let Ok(mut f) = fs::OpenOptions::new().create(true).append(true).open(queue) {
            for file in files {
                let _ = writeln!(f, "{}", file.display());
            }
        }
    }
}

fn take_queued_installs() -> Vec<PathBuf> {
    let Some(queue) = install_queue() else { return Vec::new() };
    let Ok(text) = fs::read_to_string(&queue) else { return Vec::new() };
    let _ = fs::remove_file(&queue);
    text.lines().map(str::trim).filter(|l| !l.is_empty()).map(PathBuf::from).collect()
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

/// The single-instance mutex: one per Warwin folder (two copies of Warwin keep separate phones).
fn instance() -> Vec<u16> {
    let folder = exe_dir().map(|d| d.display().to_string().to_lowercase()).unwrap_or_default();
    // FNV-1a of the folder: mutex names cannot hold backslashes.
    let hash = folder.bytes().fold(0xcbf29ce484222325u64, |h, b| (h ^ u64::from(b)).wrapping_mul(0x100000001b3));
    format!("Local\\Warwin.App.{hash:016x}").encode_utf16().chain([0]).collect()
}

/// One Warwin window per Warwin folder: two would drive the same phones.
fn single_instance() -> bool {
    let name = instance();
    let handle = unsafe { CreateMutexW(std::ptr::null(), 0, name.as_ptr()) };
    // The handle stays open for the life of the process.
    !handle.is_null() && unsafe { GetLastError() } != ERROR_ALREADY_EXISTS
}

/// Checks for the running instance and brings its window forward if it has one.
fn raise_existing() -> bool {
    let name = instance();
    let mutex = unsafe { OpenMutexW(SYNCHRONIZATION_SYNCHRONIZE, 0, name.as_ptr()) };
    if mutex.is_null() {
        return false;
    }
    unsafe { CloseHandle(mutex) };
    let title: Vec<u16> = window::TITLE.encode_utf16().chain([0]).collect();
    let window = unsafe { FindWindowW(std::ptr::null(), title.as_ptr()) };
    if !window.is_null() {
        unsafe {
            if IsIconic(window) != 0 {
                ShowWindow(window, SW_RESTORE);
            }
            SetForegroundWindow(window);
        }
    }
    true
}

fn is_ipa(arg: &str) -> bool {
    arg.to_ascii_lowercase().ends_with(".ipa")
}

fn main() -> ExitCode {
    let mut args: Vec<String> = env::args().skip(1).collect();
    if let [flag, dir] = args.as_slice() && flag == "--supervise" {
        return match vm::supervise(Path::new(dir)) {
            Ok(()) => ExitCode::SUCCESS,
            Err(e) => { eprintln!("error: {e}"); ExitCode::FAILURE }
        };
    }
    if args.first().is_some_and(|arg| arg == "--ipatool") {
        return match Layout::find().and_then(|layout| {
            layout.python(&layout.tool("warwin-ipatool.py"))
                .args(&args[1..]).stdin(Stdio::inherit()).status().map_err(|e| e.to_string())
        }) {
            Ok(status) => ExitCode::from(status.code().and_then(|code| u8::try_from(code).ok()).unwrap_or(1)),
            Err(e) => { eprintln!("error: {e}"); ExitCode::FAILURE }
        };
    }
    if args.iter().any(|a| a == "-h" || a == "--help" || a == "/?") {
        if term::attached() {
            println!("{USAGE}");
        }
        return ExitCode::SUCCESS;
    }
    // .ipa files (dropped on Warwin.exe) as absolute paths: Rio starts Warwin in its own folder.
    for arg in args.iter_mut().filter(|a| is_ipa(a)) {
        if let Ok(path) = std::path::absolute(&*arg) {
            *arg = path.display().to_string();
        }
    }
    let ipas: Vec<PathBuf> = args.iter().filter(|a| is_ipa(a)).map(PathBuf::from).collect();
    let here = args.iter().any(|a| a == "--here");
    let headless = args.iter().any(|a| a == "--headless");
    let mut console = None;
    let mut terminal = if here { Terminal::Here } else { Terminal::Rio };
    let open_in_rio = !here && !in_rio();
    // A second invocation with IPAs must forward them even from an existing Rio terminal.
    if (open_in_rio || !ipas.is_empty()) && raise_existing() {
        queue_installs(&ipas);
        return ExitCode::SUCCESS;
    }
    if open_in_rio {
        terminal = match find_rio() {
            Some(rio) if relaunch_in_rio(&rio, &args, false) => return ExitCode::SUCCESS,
            Some(rio) => Terminal::Console(format!("Windows console ({} did not start)", rio.display()), Mark::Warn),
            None if rio_off() => Terminal::Console("Windows console (Rio is off: WARWIN_RIO=none)".into(), Mark::Quiet),
            None => {
                // A new user: install Rio for this user, then reopen in it.
                let console = console.insert(Console::open());
                ui::banner(console);
                let mut steps = Steps::new(console);
                steps.begin(format!("Installing the Rio terminal {} (for this user, no administrator)", setup::RIO_VERSION));
                let installed = exe_dir()
                    .ok_or_else(|| "Warwin.exe has no folder".to_string())
                    .and_then(|dir| setup::install_rio(&rio_home(&dir), &mut steps));
                match installed {
                    Ok(rio) => {
                        steps.done();
                        if relaunch_in_rio(&rio, &args, true) {
                            return ExitCode::SUCCESS;
                        }
                        Terminal::Console("Windows console (the installed Rio did not start)".into(), Mark::Warn)
                    }
                    Err(why) => {
                        steps.fail("");
                        Terminal::Console(format!("Windows console (Rio could not be installed: {why})"), Mark::Warn)
                    }
                }
            }
        };
    }
    std::panic::set_hook(Box::new(|info| {
        eprintln!("\x1b[0m\x1b[?25h\nWarwin crashed: {info}");
        thread::sleep(Duration::from_secs(30));
    }));
    let bannered = console.is_some();
    let console = console.unwrap_or_else(Console::open);
    window::brand(in_rio());
    let waves = !here && !headless && env::var_os("WARWIN_SPLASH").is_none_or(|value| value != "0");
    let code = App::start(&console, terminal, bannered, ipas, waves).map_or(ExitCode::FAILURE, |app| app.run(headless));
    drop(console);
    code
}

struct App<'a> {
    console: &'a Console,
    layout: Layout,
    paths: Paths,
    log: Log,
    log_path: Option<PathBuf>,
    /// .ipa files waiting to be installed into the running phone.
    installs: Mutex<VecDeque<PathBuf>>,
}

enum Boot {
    Ready(PathBuf, bool),
    Cancelled,
    Failed,
}

enum End {
    Quit,
    Detach,
    Restart { headless: bool },
    Stopped { headless: bool },
}

#[derive(Clone, Copy)]
enum InstallStage { Installing, Registering, Opening, Protected }

struct InstallJob {
    job: Job,
    file: String,
    started: Instant,
    stage: InstallStage,
    error: String,
}

impl InstallJob {
    fn status(&self, panel: &str, width: usize) -> String {
        let action = match self.stage {
            InstallStage::Installing => "Installing",
            InstallStage::Registering => "Waiting for iOS to list",
            InstallStage::Opening => "Opening",
            InstallStage::Protected => "Installed",
        };
        let elapsed = ui::elapsed(self.started.elapsed());
        let label = ui::fit(&format!("{action} {}", self.file), width.saturating_sub(elapsed.len() + 11));
        format!("  {ACCENT}[i]{RESET} {TEXT}{label}{RESET}  {DIM}{elapsed}{RESET}\n{panel}\x1b[1A\r")
    }
}

/// The display menu's answer.
enum Display {
    /// warwin.py's extra arguments (none when the scale stays).
    Args(&'static [&'static str]),
    /// "New phone…": set up another phone.
    NewPhone,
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

impl App<'_> {
    fn start(console: &Console, terminal: Terminal, bannered: bool, ipas: Vec<PathBuf>, waves: bool) -> Option<App<'_>> {
        let mut steps = Steps::new(console);
        if !single_instance() {
            steps.line(Mark::Warn, "Warwin is already open in another window.");
            ui::pause(console, "Press any key to close.");
            return None;
        }
        if !bannered {
            if waves {
                splash::show(console);
            }
            ui::banner(console);
        }
        let layout = match Layout::find() {
            Ok(l) => l,
            Err(e) => {
                fail_and_wait(console, &mut steps, &e);
                return None;
            }
        };
        console.write(&format!("\r  {ACCENT}[*]{RESET} {TEXT}loading up{RESET}\x1b[K"));
        let started = Instant::now();
        let (paths, qemu, gpu) = thread::scope(|scope| {
            let gpu = scope.spawn(setup::vulkan);
            let paths = layout.paths();
            let qemu = paths.as_ref().ok().map(qemu_version);
            (paths, qemu, gpu.join().unwrap_or_else(|_| Err("check failed".into())))
        });
        console.write(&format!(
            "\r  {GREEN}[*]{RESET} {TEXT}loading up{RESET}  {DIM}{}{RESET}\x1b[K\n",
            ui::elapsed(started.elapsed())
        ));
        let row = |steps: &mut Steps, mark, label: &str, text: &str| {
            steps.line(mark, &format!("{label:<8} {text}"));
        };
        match &layout.runtime {
            Some(r) => row(&mut steps, Mark::Done, "Runtime", &format!("packaged · {}", r.display())),
            None => row(&mut steps, Mark::Done, "Runtime", &format!("developer checkout · {}", layout.scripts.display())),
        }
        match terminal {
            Terminal::Rio => match env::var("WARWIN_RIO_INSTALLED") {
                Ok(path) => row(
                    &mut steps,
                    Mark::Done,
                    "Terminal",
                    &format!("Rio {} · installed for this user: {path}", setup::RIO_VERSION),
                ),
                Err(_) => row(&mut steps, Mark::Quiet, "Terminal", "Rio"),
            },
            Terminal::Here => {}
            Terminal::Console(text, mark) => row(&mut steps, mark, "Terminal", &text),
        }
        let paths = match paths {
            Ok(p) => p,
            Err(e) => {
                fail_and_wait(console, &mut steps, &e);
                return None;
            }
        };
        if layout::python_fallback() {
            row(&mut steps, Mark::Done, "Python", &paths.python_version);
        }
        match qemu.unwrap_or_else(|| Err("was not checked".into())) {
            Ok(version) => row(&mut steps, Mark::Done, "QEMU", &version),
            Err(why) => {
                fail_and_wait(console, &mut steps, &format!("QEMU {why}"));
                return None;
            }
        }
        match &gpu {
            Ok(g) => row(&mut steps, Mark::Done, "GPU", g),
            Err(e) => {
                fail_and_wait(console, &mut steps, e);
                return None;
            }
        }
        let logs = paths.app.join("logs");
        let log_path = logs.join(format!("warwin-{}.log", stamp()));
        let log_file = fs::create_dir_all(&logs).ok().and_then(|_| {
            prune(&logs, "warwin-", 10);
            fs::File::create(&log_path).ok()
        });
        Some(App {
            console,
            layout,
            paths,
            log_path: log_file.is_some().then_some(log_path),
            log: Arc::new(Mutex::new(log_file)),
            installs: Mutex::new(ipas.into()),
        })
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
        if !layout::python_fallback() {
            return self.native_list().map_err(|e| e.to_string());
        }
        let out = self.setup(None).arg("--list").stderr(Stdio::piped()).stdout(Stdio::piped()).output();
        let out = out.map_err(|e| e.to_string())?;
        if !out.status.success() {
            let err = String::from_utf8_lossy(&out.stderr);
            return Err(err.lines().last().unwrap_or("warwin.py --list failed").to_string());
        }
        Ok(phone::parse_list(&String::from_utf8_lossy(&out.stdout)))
    }

    fn native_list(&self) -> std::io::Result<Vec<Phone>> {
        let entries = match fs::read_dir(&self.paths.phones) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
            other => other?,
        };
        let mut phones = Vec::new();
        for entry in entries {
            let entry = entry?;
            let path = entry.path();
            if !path.join("Disk.img").is_file() { continue; }
            let state = match fs::read_to_string(path.join(".create-state")) {
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
                other => other?,
            };
            if !state.lines().any(|line| line == "booted") { continue; }
            let mode = vm::active(&vm_config::resolve(&path)?)?.map(|(_, state)| state.mode);
            phones.push(Phone::new(entry.file_name().to_string_lossy().into_owned(), mode));
        }
        phones.sort_unstable_by(|a, b| a.name.cmp(&b.name));
        Ok(phones)
    }

    fn run(self, initial_headless: bool) -> ExitCode {
        let console = self.console;
        let mut steps = Steps::new(console);
        let mut again: Option<(String, bool)> = None;
        loop {
            // A restart keeps the phone and scale and carries the selected window mode.
            let (name, extra, headless): (String, &[&str], bool) = match again.take() {
                Some((name, headless)) => (name, &[], headless),
                None => {
                    let Some((name, created)) = self.pick_phone(&mut steps) else { return ExitCode::SUCCESS };
                    // A phone just set up is running already, at the display it was made with.
                    let extra = if created { &[][..] } else {
                        match self.pick_display(&name) {
                            None => return ExitCode::SUCCESS,
                            Some(Display::Args(extra)) => extra,
                            Some(Display::NewPhone) => {
                                let Some(name) = self.new_phone(&mut steps) else { return ExitCode::SUCCESS };
                                again = Some((name, initial_headless));
                                continue;
                            }
                        }
                    };
                    (name, extra, initial_headless)
                }
            };
            let (run, tools_ready) = match self.boot(&mut steps, &name, extra, headless) {
                Boot::Ready(run, tools_ready) => (run, tools_ready),
                Boot::Cancelled => return self.bye(&mut steps, "Cancelled.", 1500),
                Boot::Failed => {
                    if self.ask(" Enter: try again · q: quit ") {
                        continue;
                    }
                    return ExitCode::FAILURE;
                }
            };
            match self.monitor(&name, &run, tools_ready) {
                End::Quit => {
                    self.stop(&mut steps, &name, Some(&run));
                    return self.bye(&mut steps, "Bye!", 1200);
                }
                End::Detach => {
                    steps.line(Mark::Info, &format!("{name} keeps running. Open Warwin again to reconnect."));
                    return self.bye(&mut steps, "", 2500);
                }
                End::Restart { headless } => {
                    self.stop(&mut steps, &name, Some(&run));
                    again = Some((name, headless));
                }
                End::Stopped { headless } => {
                    if let Some(reason) = status::exit_diagnostic(&run) {
                        steps.line(Mark::Warn, &format!("{name} stopped: {reason}"));
                        steps.line(Mark::Info, &format!("Full log: {}", run.join("qemu.log").display()));
                    } else {
                        steps.line(Mark::Warn, &format!("{name} stopped (its window was closed or QEMU exited)."));
                    }
                    if !self.ask(" Enter: start it again · q: quit ") {
                        return ExitCode::SUCCESS;
                    }
                    again = Some((name, headless));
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

    /// The phone to start, and whether it was just set up (then it is running already).
    fn pick_phone(&self, steps: &mut Steps) -> Option<(String, bool)> {
        let mut phones = match self.list() {
            Ok(p) => p,
            Err(e) => {
                steps.line(Mark::Fail, &format!("Listing phones failed: {e}"));
                ui::pause(self.console, "Press any key to close.");
                return None;
            }
        };
        for p in phones.iter_mut().filter(|p| p.ios.is_none()) {
            p.ios = phone::ios_label(&self.phone_dir(&p.name));
        }
        let unfinished = phone::unfinished(&self.paths.phones);
        if phones.is_empty() {
            return self.first_phone(steps, unfinished.first().map(String::as_str)).map(|name| (name, true));
        }
        let describe = |p: &Phone| {
            let state = match &p.mode {
                None => "stopped".to_string(),
                Some(m) if m == "normal" => "running".to_string(),
                Some(m) => format!("running ({m})"),
            };
            p.ios.as_ref().map_or(state.clone(), |ios| format!("{state} · {ios}"))
        };
        if let ([only], []) = (phones.as_slice(), unfinished.as_slice()) {
            steps.line(Mark::Done, &format!("Phone    {} · {}", only.name, describe(only)));
            return Some((only.name.clone(), false));
        }
        let mut items: Vec<(String, String)> = phones.iter().map(|p| (p.name.clone(), describe(p))).collect();
        items.extend(unfinished.iter().map(|name| {
            let ios = phone::ios_label(&self.phone_dir(name)).map(|l| format!(" · {l}")).unwrap_or_default();
            (name.clone(), format!("setup unfinished: continue it{ios}"))
        }));
        let default = phones.iter().position(|p| p.mode.is_some()).unwrap_or(0);
        match ui::menu(self.console, "Phone", &items, default, None, Some(8)) {
            Choice::Picked(i) if i < phones.len() => Some((phones[i].name.clone(), false)),
            Choice::Picked(i) => self.set_up(steps, &unfinished[i - phones.len()], None).map(|name| (name, true)),
            Choice::Quit => None,
        }
    }

    /// No phone yet: continues an interrupted setup, or asks which iOS to set up (the default
    /// after a countdown). Returns the phone's name once it runs.
    fn first_phone(&self, steps: &mut Steps, resume: Option<&str>) -> Option<String> {
        if let Some(name) = resume {
            let ios = phone::ios_label(&self.phone_dir(name)).map(|l| format!(" ({l})")).unwrap_or_default();
            steps.line(Mark::Info, &format!("Setting up {name}{ios} was interrupted; Warwin continues where it stopped."));
            let items = [
                ("Continue setting it up".to_string(), "download, install and start iOS".to_string()),
                ("Quit".to_string(), String::new()),
            ];
            if !matches!(ui::menu(self.console, "Setup", &items, 0, None, Some(15)), Choice::Picked(0)) {
                return None;
            }
            return self.set_up(steps, name, None);
        }
        steps.line(Mark::Info, &format!("No phone yet in {}. Warwin sets one up for you:", self.paths.phones.display()));
        steps.line(Mark::Info, "the iOS you choose is downloaded from Apple (12-14 GB) and installed;");
        steps.line(Mark::Info, "it takes about 3 hours. Close Warwin any time: it continues where it stopped.");
        self.new_phone_as(steps, "Which iOS?")
    }

    /// "New phone…" from the display menu: another phone, with the iOS the user picks.
    fn new_phone(&self, steps: &mut Steps) -> Option<String> {
        steps.line(Mark::Info, "A new phone downloads its iOS from Apple (12-14 GB, once per version) and takes");
        steps.line(Mark::Info, "about 3 hours to set up. Close Warwin any time: it continues where it stopped.");
        self.new_phone_as(steps, "New phone")
    }

    /// The iOS menu (create-phone.py's pairings; its default is picked after the countdown),
    /// then the setup of a phone named after the choice.
    fn new_phone_as(&self, steps: &mut Steps, title: &str) -> Option<String> {
        let script = self.layout.scripts.join("setup/create-phone.py");
        let out = self.layout.python(&script).args(["--list", "--tsv"]).stderr(Stdio::piped()).output();
        let pairings = match out {
            Ok(out) if out.status.success() => phone::parse_pairings(&String::from_utf8_lossy(&out.stdout)),
            Ok(out) => {
                let err = String::from_utf8_lossy(&out.stderr).lines().last().unwrap_or_default().to_string();
                steps.line(Mark::Fail, &format!("Listing the iOS versions failed: {err}"));
                Vec::new()
            }
            Err(e) => {
                steps.line(Mark::Fail, &format!("Listing the iOS versions failed: {e}"));
                Vec::new()
            }
        };
        if pairings.is_empty() {
            ui::pause(self.console, "Press any key to close.");
            return None;
        }
        let items: Vec<(String, String)> = pairings
            .iter()
            .map(|p| (format!("iOS {} · {}", p.ios, p.device_name), format!("{} · {} · {}", p.build, p.device, p.tested)))
            .collect();
        let default = pairings.iter().position(|p| p.default).unwrap_or(0);
        let Choice::Picked(i) = ui::menu(self.console, title, &items, default, Some((default, "default")), Some(15)) else {
            return None;
        };
        let name = phone::new_name(&self.paths.phones, &pairings[i]);
        self.set_up(steps, &name, Some(&pairings[i]))
    }

    /// Sets up (or, without a pairing, continues setting up) the phone `name` with
    /// setup/create-phone.py, which resumes an interrupted setup. Returns `name` once it runs.
    fn set_up(&self, steps: &mut Steps, name: &str, pairing: Option<&phone::Pairing>) -> Option<String> {
        loop {
            if !self.creation_checks(steps, pairing.is_none()) {
                ui::pause(self.console, "Press any key to close.");
                return None;
            }
            match self.create(steps, name, pairing) {
                Boot::Ready(..) => return Some(name.to_string()),
                Boot::Cancelled => return None,
                Boot::Failed => {
                    if !self.ask(" Enter: try again · q: quit ") {
                        return None;
                    }
                }
            }
        }
    }

    /// Free disk space (fails below what a setup needs) and internet reachability (a warning:
    /// the downloads may be complete already).
    fn creation_checks(&self, steps: &mut Steps, resuming: bool) -> bool {
        const GB: u64 = 1_000_000_000;
        let downloaded = setup::folder_bytes(&self.paths.downloads);
        let need = if resuming { 25 * GB } else { (60 * GB).saturating_sub(downloaded).max(25 * GB) };
        let drive = self.paths.phones.ancestors().last().unwrap_or(&self.paths.phones).display().to_string();
        match setup::free_bytes(&self.paths.phones) {
            Some(free) if free < need => {
                steps.line(Mark::Fail, &format!("Disk     {} GB free on {drive}; your iPhone needs about {} GB.", free / GB, need / GB));
                steps.line(Mark::Info, "Free up space (or move the Warwin folder to a drive with more room), then open Warwin again.");
                return false;
            }
            Some(free) => steps.line(Mark::Done, &format!("Disk     {} GB free on {drive} (needs about {} GB)", free / GB, need / GB)),
            None => steps.line(Mark::Warn, &format!("Disk     cannot read the free space on {drive}")),
        }
        steps.begin("Internet: reaching Apple's and GitHub's download servers");
        let check = thread::spawn(|| {
            ["updates.cdn-apple.com", "github.com"].into_iter().filter(|h| !setup::reachable(h)).collect::<Vec<_>>()
        });
        while !check.is_finished() {
            steps.tick();
            thread::sleep(Duration::from_millis(50));
        }
        let unreachable = check.join().unwrap_or_default();
        if unreachable.is_empty() {
            steps.done();
        } else {
            steps.fail("");
            steps.line(
                Mark::Warn,
                &format!("Internet: cannot reach {}; downloads wait until this PC is online", unreachable.join(", ")),
            );
        }
        true
    }

    /// Runs setup/create-phone.py for the phone `name` as steps; `pairing` picks its device and iOS
    /// (a resumed setup keeps its own). q (or Ctrl+C) stops it safely: Ctrl+Break lets it stop its
    /// setup VM; the next run continues from its last finished step.
    fn create(&self, steps: &mut Steps, name: &str, pairing: Option<&phone::Pairing>) -> Boot {
        let console = self.console;
        let progress = env::var("WARWIN_SETUP_PROGRESS").as_deref() == Ok("1");
        let mut command = self.layout.python(&self.layout.scripts.join("setup/create-phone.py"));
        command.args(["--name", name, "--library"]).arg(&self.paths.phones).env("VPHONE_PROGRESS", "lines");
        if let Some(p) = pairing {
            command.args(["--device", &p.device, "--ios", &p.ios]);
        }
        if env::var_os("REIMS_VGPU_STATS").is_none() {
            command.env("REIMS_VGPU_STATS", "1");
        }
        steps.line(Mark::Quiet, "Press q to stop; Warwin continues where it stopped next time.");
        let started = Instant::now();
        let mut job = match Job::spawn_group(command, &self.log) {
            Ok(j) => j,
            Err(e) => {
                steps.line(Mark::Fail, &format!("cannot run {}: {e}", self.layout.python.display()));
                return Boot::Failed;
            }
        };
        let mut creation = Creation::with_progress(progress);
        // The first boot ("booted" step) runs as a normal-* run of the new phone.
        let mut first_boot = bootlog::Follow::new(&self.phone_dir(name), true);
        let mut error = None;
        let mut tail: VecDeque<String> = VecDeque::new();
        let mut stopping: Option<Instant> = None;
        console.drain();
        loop {
            while let Some(event) = job.next(Duration::ZERO) {
                let line = match event {
                    Event::Out(l) | Event::Err(l) => l,
                    Event::Exit(code) => {
                        if stopping.is_some() {
                            self.after_stop(steps, name);
                            return Boot::Cancelled;
                        }
                        if code == Some(0) {
                            steps.done();
                            steps.line(Mark::Done, &format!("Your iPhone is ready  ·  set up in {}", ui::elapsed(started.elapsed())));
                            return Boot::Ready(PathBuf::new(), true);
                        }
                        let why = error.take().unwrap_or_else(|| {
                            tail.iter().rev().take(6).rev().cloned().collect::<Vec<_>>().join("\n")
                        });
                        steps.fail(&why);
                        let log = self.log_path.as_ref().map(|p| format!(" Details: {}", p.display())).unwrap_or_default();
                        steps.line(Mark::Info, &format!("Open Warwin again to continue where it stopped.{log}"));
                        if progress {
                            steps.line(Mark::Quiet, "Warwin keeps completed steps and partial firmware downloads.");
                        }
                        return Boot::Failed;
                    }
                };
                if !line.trim().is_empty() {
                    tail.push_back(line.trim().to_string());
                    if tail.len() > 12 {
                        tail.pop_front();
                    }
                }
                if stopping.is_some() {
                    continue;
                }
                if progress && line.starts_with("setup-progress: ") {
                    // Keep the named setup task in the active line.
                    first_boot.live = false;
                }
                match creation.line(&line) {
                    Action::Step(label) => {
                        let hint = phone::create_hint(&label);
                        first_boot.live = label == phone::CREATE_STEPS[phone::CREATE_STEPS.len() - 1].1;
                        match phone::CREATE_STEPS.iter().position(|(_, l, _)| *l == label) {
                            Some(i) => steps.begin(format!("{}/{}  {label}", i + 1, phone::CREATE_STEPS.len())),
                            None => steps.begin(label),
                        }
                        if !hint.is_empty() {
                            steps.detail(hint);
                        }
                    }
                    Action::Detail(d) => steps.detail(d),
                    Action::Info(t) => steps.line(Mark::Info, &t),
                    Action::Warn(t) => steps.line(Mark::Warn, &t),
                    Action::Error(t) => error = Some(t),
                    Action::Run(_) | Action::Ready(..) | Action::Ignore => {}
                }
            }
            if stopping.is_none() {
                first_boot.tick(steps);
            }
            steps.tick();
            match stopping {
                Some(since) if since.elapsed() > Duration::from_secs(180) => {
                    job.kill();
                    self.after_stop(steps, name);
                    return Boot::Cancelled;
                }
                Some(_) => thread::sleep(Duration::from_millis(50)),
                None => {
                    if let Some(Key::Char('q') | Key::Interrupt) = console.key(Duration::from_millis(50)) {
                        stopping = Some(Instant::now());
                        job.interrupt();
                        steps.begin("Stopping safely");
                        steps.detail("stopping the setup's VM; this can take a minute");
                    }
                }
            }
        }
    }

    /// After a stopped setup: a VM it left running is shut down (iOS) or powered off (setup modes).
    fn after_stop(&self, steps: &mut Steps, name: &str) {
        if let Some(run) = phone::active_run(&self.phone_dir(name)).filter(|r| status::alive(r)) {
            let normal = run.file_name().is_some_and(|n| n.to_string_lossy().starts_with("normal-"));
            if normal {
                self.stop(steps, name, Some(&run));
            } else {
                self.power_off(steps, &run);
            }
        }
        steps.done();
        steps.line(Mark::Info, &format!("Stopped. Open Warwin again to continue setting up {name}."));
    }

    /// The display menu: the scales the phone's iOS renders (iOS 27 starts at 2x), and
    /// "New phone…".
    fn pick_display(&self, name: &str) -> Option<Display> {
        let path = self.phone_dir(name);
        let current = phone::display(&path);
        let low = phone::min_scale(&path);
        let shown: Vec<usize> = (0..phone::DISPLAYS.len()).filter(|&i| phone::DISPLAYS[i].3 >= low).collect();
        let mut items: Vec<(String, String)> =
            shown.iter().map(|&i| (phone::DISPLAYS[i].0.to_string(), phone::DISPLAYS[i].1.to_string())).collect();
        items.push(("New phone…".to_string(), "set up another phone, with the iOS you choose".to_string()));
        let at = current.as_ref().and_then(|(s, _)| shown.iter().position(|&i| phone::DISPLAYS[i].3 == *s));
        let tag = current.as_ref().map(|(_, size)| format!("current, {size}"));
        let tag = at.zip(tag.as_deref());
        match ui::menu(self.console, "Display", &items, at.unwrap_or(0), tag, Some(6)) {
            Choice::Picked(i) if i == shown.len() => Some(Display::NewPhone),
            Choice::Picked(i) if current.as_ref().is_some_and(|(s, _)| *s == phone::DISPLAYS[shown[i]].3) => {
                Some(Display::Args(&[]))
            }
            Choice::Picked(i) => Some(Display::Args(phone::DISPLAYS[shown[i]].2)),
            Choice::Quit => None,
        }
    }

    fn boot(&self, steps: &mut Steps, name: &str, extra: &[&str], headless: bool) -> Boot {
        let console = self.console;
        let python = layout::python_fallback() || !extra.is_empty();
        let path = self.phone_dir(name);
        let started = Instant::now();
        let already = phone::active_run(&path);
        let mut ios = bootlog::Follow::new(&path, already.is_none());
        steps.begin(if already.is_some() { "Connecting to the running phone" } else { "Preparing" });
        let spawn = if python {
            let mut command = self.setup(Some(name));
            command.args(extra);
            if headless {
                command.arg("--no-window");
            }
            if env::var_os("REIMS_VGPU_STATS").is_none() {
                command.env("REIMS_VGPU_STATS", "1");
            }
            Job::spawn(command, &self.log)
        } else {
            let paths = self.paths.clone();
            let icon = self.layout.scripts.join("app/assets/warwin.png");
            Job::native("boot", &self.log, move |out| native::boot(&path, &paths, icon, headless, out))
        };
        let mut job = match spawn {
            Ok(j) => j,
            Err(e) => {
                steps.fail(&format!("cannot start {name}: {e}"));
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
                            (Some(0), Some((r, tools_ready))) => {
                                steps.done();
                                let elapsed = ui::elapsed(started.elapsed());
                                if tools_ready {
                                    job::log_line(&self.log, &format!("ready: {name}"));
                                    steps.line(Mark::Done, &format!("{name} is ready  ·  {elapsed}"));
                                } else {
                                    job::log_line(&self.log, &format!("running without guest tools: {name}"));
                                    steps.line(Mark::Done, &format!("{name} is running  ·  guest tools unavailable"));
                                }
                                Boot::Ready(r, tools_ready)
                            }
                            _ => {
                                let why = error.unwrap_or_else(|| {
                                    let lines: Vec<String> = tail.iter().rev().take(6).rev().cloned().collect();
                                    if lines.is_empty() { format!("boot exited with {code:?}") } else { lines.join("\n") }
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
                        ios.live = booting;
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
                    Action::Ready(r, tools_ready) => ready = Some((r, tools_ready)),
                    Action::Ignore => {}
                }
            }
            ios.tick(steps);
            steps.tick();
            if let Some(Key::Char('q') | Key::Interrupt) = console.key(Duration::from_millis(50)) {
                if job.cancel_native() {
                    steps.begin("Stopping safely");
                    loop {
                        match job.next(Duration::from_millis(100)) {
                            Some(Event::Exit(Some(0))) => {
                                // The task may have finished between the last poll and q.
                                if let Some(run) = phone::active_run(&self.phone_dir(name)) {
                                    self.stop(steps, name, Some(&run));
                                }
                                break;
                            }
                            Some(Event::Exit(_)) => break,
                            Some(Event::Err(line)) if line != "error: cancelled" => steps.detail(line),
                            _ => steps.tick(),
                        }
                    }
                    return Boot::Cancelled;
                }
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

    /// Runs a background task as one step until it exits. Lines become the step's detail.
    fn step(&self, steps: &mut Steps, label: &str, job: std::io::Result<Job>) -> Result<(), String> {
        steps.begin(label);
        let mut job = job.map_err(|e| e.to_string())?;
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
        let job = if layout::python_fallback() {
            let mut command = self.setup(Some(name));
            command.arg("--stop");
            Job::spawn(command, &self.log)
        } else {
            let Some(dir) = run.map(Path::to_path_buf).or_else(|| phone::active_run(&self.phone_dir(name))) else { return; };
            Job::native("shutdown", &self.log, move |out| native::shutdown(&dir, out))
        };
        if let Err(why) = self.step(steps, "Shutting down iOS", job) {
            steps.line(Mark::Warn, &format!("graceful shutdown failed: {why}"));
            if let Some(run) = run.filter(|r| status::alive(r)) {
                self.power_off(steps, run);
            }
        }
    }

    fn power_off(&self, steps: &mut Steps, run: &Path) {
        let run = run.to_path_buf();
        let job = if layout::python_fallback() {
            let mut command = self.layout.python(&self.layout.tool("windows_vm.py"));
            command.arg("stop").arg(run);
            Job::spawn(command, &self.log)
        } else {
            Job::native("power off", &self.log, move |_| vm::power_off(&run))
        };
        if let Err(why) = self.step(steps, "Powering QEMU off", job) {
            steps.line(Mark::Fail, &why);
        }
    }

    fn monitor(&self, name: &str, run: &Path, mut tools_ready: bool) -> End {
        let console = self.console;
        let display = phone::display(&self.phone_dir(name)).map(|(s, size)| format!("{s}x {size}")).unwrap_or_default();
        let ios = phone::ios_label(&self.phone_dir(name));
        let pause_setting = env::var("WARWIN_PAUSE_ON_MINIMIZE").as_deref() != Ok("0");
        let launch = vm::Run::read(run).ok().map(|vm| vm.launch);
        let headless = launch.as_ref().is_some_and(|vm| vm.headless);
        let window_actions = launch.as_ref().filter(|_| !headless)
            .and_then(|vm| window_actions::token(&vm.name))
            .and_then(|token| match window_actions::WindowActions::listen(token) {
                Ok(actions) => Some(actions),
                Err(e) => {
                    job::log_line(&self.log, &format!("Phone window actions unavailable: {e}"));
                    None
                }
            });
        let window_mode = if headless { "restart with window" } else { "restart headless" };
        console.write(&format!(
            "\n  {ACCENT}[s]{RESET} screenshot   {ACCENT}[i]{RESET} install app   \
             {ACCENT}[m]{RESET} MCP server   {ACCENT}[c]{RESET} register MCP clients\n\
             \x20 {ACCENT}[h]{RESET} {window_mode}   {ACCENT}[r]{RESET} restart   \
             {ACCENT}[d]{RESET} detach   {ACCENT}[q]{RESET} quit\n\n"
        ));
        let mut watch = status::Watch::new(run);
        let mut health = if tools_ready { None } else {
            let dir = run.to_path_buf();
            match Job::native("guest tools", &self.log, move |out| native::wait_for_guest_tools(&dir, out)) {
                Ok(job) => Some(job),
                Err(e) => {
                    job::log_line(&self.log, &format!("Could not monitor guest tools: {e}"));
                    None
                }
            }
        };
        let mut shot: Option<(Job, PathBuf, String)> = None;
        let mut mcp = mcp::Server::new(&self.layout, &self.log, name, &self.paths.phones, headless);
        let mut mcp_install: Option<Job> = None;
        let mut install: Option<InstallJob> = None;
        let mut picking: Option<Receiver<Result<dialog::Install, String>>> = None;
        // Dialog choices belong to this run; explorer drop requests can survive a restart.
        let mut run_installs = VecDeque::new();
        let python = layout::python_fallback();
        let mut glass_job: Option<(Job, String, String)> = None;
        let mut status = String::new();
        let mut next = Instant::now();
        // Messages go above the live panel; the cursor waits at the panel's top-left corner.
        let say = |status: &str, mark: Mark, text: &str| {
            let (color, sign, text_color) = mark.style();
            let text = ui::fit(text, console.columns().saturating_sub(8));
            console.write(&format!("{}  {color}[{sign}]{RESET} {text_color}{text}{RESET}\n{status}", panel::ERASE));
        };
        let say_mcp = |status: &str, notice| match notice {
            mcp::Notice::Starting => say(status, Mark::Info, "Starting MCP server ..."),
            mcp::Notice::On(addr) => say(status, Mark::Done, &format!("MCP on: http://{addr}/mcp")),
            mcp::Notice::Off => say(status, Mark::Done, "MCP off"),
            mcp::Notice::Failed(error) => say(status, Mark::Warn, &format!("MCP: {error}")),
        };
        let auto_mcp = env::var_os("WARWIN_MCP").is_some_and(|value| value == "1");
        if tools_ready && auto_mcp {
            say_mcp(&status, mcp.toggle());
        }
        let end = loop {
            let mut stopped = false;
            if Instant::now() >= next {
                next = (next + Duration::from_secs(1)).max(Instant::now());
                stopped = !watch.alive();
                if !stopped {
                    self.installs.lock().unwrap().extend(take_queued_installs());
                    let info = panel::Info {
                        name,
                        ios: ios.as_deref(),
                        display: &display,
                        headless,
                        pauses_when_minimized: !headless && pause_setting && run.join(vm::PAUSE_READY).is_file(),
                    };
                    status = panel::draw(&info, &watch.sample(), console.columns());
                    if let Some(job) = &install {
                        console.write(&format!("{}{}", panel::ERASE, job.status(&status, console.columns())));
                    } else {
                        console.write(&format!("{}{status}", panel::ERASE));
                    }
                }
            }
            while let Some(event) = health.as_mut().and_then(|job| job.next(Duration::ZERO)) {
                if let Event::Exit(code) = event {
                    health = None;
                    if code == Some(0) && !stopped {
                        tools_ready = true;
                        if !headless && let Err(e) = fs::File::create(run.join(vm::PAUSE_READY)) {
                            job::log_line(&self.log, &format!("Could not enable pause on minimize: {e}"));
                        }
                        say(&status, Mark::Done, "Guest tools connected. App installation and MCP are available.");
                        if auto_mcp { say_mcp(&status, mcp.toggle()); }
                    }
                }
            }
            if let Some(notice) = mcp.poll() {
                say_mcp(&status, notice);
            }
            if let Some(job) = &mut mcp_install {
                while let Some(event) = job.next(Duration::ZERO) {
                    match event {
                        Event::Out(line) => say(&status, Mark::Info, &line),
                        Event::Err(line) => say(&status, Mark::Warn, &line),
                        Event::Exit(code) => {
                            if code != Some(0) {
                                say(&status, Mark::Warn, "MCP client registration failed.");
                            }
                            mcp_install = None;
                            break;
                        }
                    }
                }
            }
            if let Some((job, out, last)) = &mut glass_job {
                while let Some(event) = job.next(Duration::ZERO) {
                    match event {
                        Event::Out(line) => out.push_str(&line),
                        Event::Err(line) if !line.trim().is_empty() => {
                            *last = line.trim().trim_start_matches("error: ").to_string();
                        }
                        Event::Exit(code) => {
                            let state = glass_state(out).filter(|_| code == Some(0));
                            if let Some(on) = state {
                                say(&status, Mark::Done, if on { "Liquid Glass is on" } else { "Liquid Glass is off" });
                            } else {
                                say(&status, Mark::Warn, &format!("Liquid Glass: {last}"));
                            }
                            glass_job = None;
                            break;
                        }
                        _ => {}
                    }
                }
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
            if let Some(result) = picking.as_ref().and_then(|rx| rx.try_recv().ok()) {
                picking = None;
                match result {
                    Ok(dialog::Install::Cancel) => say(&status, Mark::Quiet, "No app chosen."),
                    Ok(dialog::Install::Local(files)) => run_installs.extend(files),
                    Ok(dialog::Install::Store) if !stopped => {
                        let terminal = window::dialog_owner(in_rio());
                        if !terminal.is_null() {
                            unsafe {
                                if IsIconic(terminal) != 0 { ShowWindow(terminal, SW_RESTORE); }
                                SetForegroundWindow(terminal);
                            }
                        }
                        match store::browse(console, &self.layout, &self.paths.app, run) {
                            Ok(Some(ipa)) if watch.alive() => {
                                run_installs.push_back(ipa);
                                if !tools_ready {
                                    say(&status, Mark::Info, "App queued · waiting for the guest tools.");
                                }
                            }
                            Ok(Some(ipa)) => say(&status, Mark::Info,
                                &format!("Phone stopped. The downloaded IPA is still at {}.", ipa.display())),
                            Ok(None) => {}
                            Err(e) => say(&status, Mark::Warn, &format!("App Store: {e}")),
                        }
                        // The Store is modal. Do not execute a restart or quit queued behind it.
                        if let Some(actions) = &window_actions {
                            while actions.take().is_some() {}
                        }
                        next = Instant::now();
                        continue;
                    }
                    Ok(dialog::Install::Store) => {}
                    Err(error) => {
                        job::log_line(&self.log, &error);
                        say(&status, Mark::Warn, &error);
                    }
                }
            }
            if !stopped && tools_ready && install.is_none() {
                if let Some(ipa) = run_installs.pop_front().or_else(|| self.installs.lock().unwrap().pop_front()) {
                    let run = run.to_path_buf();
                    let job = if python {
                        let mut command = self.layout.python(&self.layout.tool("warwin-sim.py"));
                        command.arg("install").arg(&ipa).arg("--launch").arg("--vm").arg(run);
                        Job::spawn(command, &self.log)
                    } else {
                        let source = ipa.clone();
                        Job::native("install IPA", &self.log, move |out| {
                            let vm = vm::Run::read(&run)?;
                            let guest = vm.guest().with_cancel(out.cancel());
                            let bundle = guest.install(&source)?;
                            out.out(format!("installed {bundle}"));
                            if guest.wait_for_app(&bundle, Duration::from_secs(60))? {
                                out.out(format!("protected {bundle}"));
                                return Ok(());
                            }
                            out.out(format!("registered {bundle}"));
                            guest.rpc("apps.launch", serde_json::json!({"bundle_id": bundle}), Duration::from_secs(90))?;
                            out.out(format!("launched {bundle}"));
                            Ok(())
                        })
                    };
                    let file = ipa.file_name().map_or_else(|| ipa.display().to_string(), |n| n.to_string_lossy().into_owned());
                    match job {
                        Ok(job) => {
                            install = Some(InstallJob {
                                job, file, started: Instant::now(), stage: InstallStage::Installing, error: String::new(),
                            });
                            next = Instant::now();
                        }
                        Err(e) => say(&status, Mark::Fail, &format!("Installing {file}: {e}")),
                    }
                }
            }
            if let Some(current) = &mut install {
                while let Some(event) = current.job.next(Duration::ZERO) {
                    match event {
                        Event::Out(line) if line.starts_with("installed ") => {
                            current.stage = InstallStage::Registering;
                            next = Instant::now();
                        }
                        Event::Out(line) if line.starts_with("registered ") => {
                            current.stage = InstallStage::Opening;
                            next = Instant::now();
                        }
                        Event::Out(line) if line.starts_with("protected ") => {
                            current.stage = InstallStage::Protected;
                        }
                        Event::Err(line) if !line.trim().is_empty() => {
                            current.error = line.trim().trim_start_matches("error: ").to_string();
                        }
                        Event::Exit(code) => {
                            let file = &current.file;
                            let (mark, result) = match (current.stage, code) {
                                (InstallStage::Protected, _) => (Mark::Warn, format!("Installed {file} · protected by App Store FairPlay; not opened")),
                                (InstallStage::Opening, Some(0)) => (Mark::Done, format!("Installed {file} · launch requested")),
                                (InstallStage::Opening, _) => (Mark::Done, format!("Installed {file} · open it from App Library")),
                                (InstallStage::Registering, _) => (Mark::Warn, format!("iOS accepted {file} · check App Library in a moment")),
                                (InstallStage::Installing, _) => (Mark::Warn, format!("Could not confirm install of {file}: {}", current.error)),
                            };
                            say(&status, mark, &result);
                            install = None;
                            break;
                        }
                        _ => {}
                    }
                }
            }
            if stopped {
                console.write(panel::ERASE);
                break End::Stopped { headless };
            }
            // Sleep to the next status update; poll running jobs and the Open dialog more often.
            let mut wait = next.saturating_duration_since(Instant::now());
            if mcp.starting() {
                wait = wait.min(Duration::from_millis(50));
            } else if window_actions.is_some() {
                wait = wait.min(Duration::from_millis(80));
            } else if shot.is_some() || install.is_some() || picking.is_some() || glass_job.is_some() || mcp_install.is_some() {
                wait = wait.min(Duration::from_millis(250));
            }
            let terminal_key = console.key(wait);
            let phone_key = if terminal_key.is_none() { window_actions.as_ref().and_then(|actions| actions.take()) } else { None };
            match terminal_key.or(phone_key.map(Key::Char)) {
                Some(Key::Char('s')) if shot.is_none() => {
                    let dir = self.paths.app.join("screenshots");
                    let file = dir.join(format!("{name}-{}.png", stamp()));
                    let _ = fs::create_dir_all(&dir);
                    let job = if !tools_ready {
                        let dest = file.clone();
                        let run = run.to_path_buf();
                        Job::native("display screenshot", &self.log, move |_| {
                            vm::Run::read(&run)?.qmp()?.call("screendump",
                                serde_json::json!({"filename": dest, "format": "png"})).map(|_| ())
                        })
                    } else if python {
                        let mut command = self.layout.python(&self.layout.tool("warwin-sim.py"));
                        command.args(["io", "screenshot"]).arg(&file).arg("--vm").arg(run);
                        Job::spawn(command, &self.log)
                    } else {
                        let dest = file.clone();
                        let run = run.to_path_buf();
                        Job::native("screenshot", &self.log, move |out| {
                            vm::Run::read(&run)?.guest().with_cancel(out.cancel()).screenshot(&dest)
                        })
                    };
                    match job {
                        Ok(job) => {
                            say(&status, Mark::Info, "Taking a screenshot ...");
                            shot = Some((job, file, String::new()));
                        }
                        Err(e) => say(&status, Mark::Fail, &format!("Screenshot: {e}")),
                    }
                }
                Some(Key::Char('g' | 'm')) if !tools_ready => {
                    say(&status, Mark::Info, "Waiting for Warwin's guest tools.");
                }
                Some(Key::Char('g')) if glass_job.is_none() => {
                    let job = if python {
                        let mut command = self.layout.python(&self.layout.tool("warwin-sim.py"));
                        command.arg("--vm").arg(run).args(["--json", "ui", "liquid-glass", "toggle"]);
                        Job::spawn(command, &self.log)
                    } else {
                        let dir = run.to_path_buf();
                        Job::native("liquid glass", &self.log, move |out| native::glass(&dir, out))
                    };
                    match job {
                        Ok(job) => glass_job = Some((job, String::new(), String::new())),
                        Err(e) => say(&status, Mark::Fail, &format!("Liquid Glass: {e}")),
                    }
                }
                Some(Key::Char('i')) if picking.is_none() => {
                    let mut owner = std::ptr::null_mut();
                    if phone_key.is_some() && let Some(pid) = status::qemu_pid(run) {
                        owner = window::phone_window(pid);
                    }
                    if owner.is_null() {
                        owner = window::dialog_owner(in_rio());
                    }
                    if tools_ready {
                        say(&status, Mark::Info, "Choose where to get the app ...");
                    } else {
                        say(&status, Mark::Info, "Choose an app; installation will wait for the guest tools.");
                    }
                    picking = Some(dialog::choose_install(owner));
                }
                Some(Key::Char('m')) => say_mcp(&status, mcp.toggle()),
                Some(Key::Char('c')) if mcp_install.is_none() => {
                    match Job::spawn(mcp::install_command(&self.layout), &self.log) {
                        Ok(job) => {
                            say(&status, Mark::Info, "Registering MCP clients ...");
                            mcp_install = Some(job);
                        }
                        Err(e) => say(&status, Mark::Warn, &format!("MCP registration: {e}")),
                    }
                }
                Some(Key::Char('q' | 'r')) if phone_key.is_some() && (install.is_some() || picking.is_some()) => {
                    say(&status, Mark::Info, "Finish the current install action first.");
                }
                Some(Key::Char('r')) => {
                    console.write(panel::ERASE);
                    break End::Restart { headless };
                }
                Some(Key::Char('h')) if install.is_none() && picking.is_none() && glass_job.is_none() => {
                    console.write(panel::ERASE);
                    break End::Restart { headless: !headless };
                }
                Some(Key::Char('h')) => say(&status, Mark::Info, "Finish the current phone action before restarting."),
                Some(Key::Char('d')) => {
                    console.write(panel::ERASE);
                    break End::Detach;
                }
                Some(Key::Char('q') | Key::Interrupt) => {
                    console.write(panel::ERASE);
                    break End::Quit;
                }
                _ => {}
            }
        };
        if let Some(job) = health { job.cancel_native(); }
        end
    }
}

/// `"liquid_glass": "on"|"off"` in warwin-sim's JSON: whether Liquid Glass is on.
fn glass_state(json: &str) -> Option<bool> {
    let value = json.split_once("\"liquid_glass\"")?.1.trim_start().strip_prefix(':')?.trim_start();
    if value.starts_with("\"on\"") {
        Some(true)
    } else if value.starts_with("\"off\"") {
        Some(false)
    } else {
        None
    }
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
