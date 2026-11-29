//! Phones (VM bundles): the list `setup/warwin.py --list` prints, their display scale, and the
//! translation of warwin.py's output into steps.

use std::fs;
use std::path::{Path, PathBuf};

pub struct Phone {
    pub name: String,
    /// `None` when stopped, else the run mode (`normal`, ...).
    pub mode: Option<String>,
    /// "iOS 26.6.2 · iPhone17,3", from the bundle (`ios_label`); `None` until read.
    pub ios: Option<String>,
}

impl Phone {
    pub fn new(name: String, mode: Option<String>) -> Phone {
        Phone { name, mode, ios: None }
    }
}

/// The string value of `"key"` after `from` in a small JSON text (vphone-cli's restore-info.json).
fn json_string<'a>(text: &'a str, from: usize, key: &str) -> Option<&'a str> {
    let at = from + text[from..].find(&format!("\"{key}\""))? + key.len() + 2;
    let rest = text[at..].trim_start().strip_prefix(':')?.trim_start().strip_prefix('"')?;
    rest.split('"').next()
}

/// The phone's iOS version and source device: setup/create-phone.py's .create-pairing
/// ("iPhone17,3 27.0.1"), else (phones made before it) restore-info.json, which vphone-cli's
/// `fw prepare` writes into every bundle, and the FirmwareOriginals/<device>_<version>_<build>_Restore
/// folder it keeps.
pub fn ios(phone: &Path) -> Option<(String, Option<String>)> {
    if let Ok(text) = fs::read_to_string(phone.join(".create-pairing")) {
        if let Some((device, version)) = text.trim().split_once(' ') {
            return Some((version.to_string(), Some(device.to_string())));
        }
    }
    let info = fs::read_to_string(phone.join("restore-info.json")).ok()?;
    let version = json_string(&info, info.find("\"ios\"")?, "version")?.to_string();
    let device = fs::read_dir(phone.join("FirmwareOriginals")).ok().and_then(|entries| {
        entries.flatten().find_map(|e| {
            let name = e.file_name().to_string_lossy().into_owned();
            let first = name.split('_').next()?.split(',').take(2).collect::<Vec<_>>().join(",");
            (name.ends_with("_Restore") && first.contains(',')).then_some(first)
        })
    });
    Some((version, device))
}

/// "iOS 26.6.2 · iPhone17,3" (see `ios`).
pub fn ios_label(phone: &Path) -> Option<String> {
    let (version, device) = ios(phone)?;
    Some(match device {
        Some(d) => format!("iOS {version} · {d}"),
        None => format!("iOS {version}"),
    })
}

/// The lowest display scale the phone's iOS renders correctly: iOS 27 does not go below 2x, the
/// iPhone Duo needs 3x (create-phone.py's min_scale).
pub fn min_scale(phone: &Path) -> u32 {
    let Some((version, device)) = ios(phone) else { return 1 };
    let major: u32 = version.split('.').next().and_then(|m| m.parse().ok()).unwrap_or(0);
    if device.as_deref() == Some("iPhone19,4") {
        3
    } else if major >= 27 {
        2
    } else {
        1
    }
}

/// Phones whose creation started but did not finish (create-phone.py resumes them).
pub fn unfinished(phones: &Path) -> Vec<String> {
    let Ok(entries) = fs::read_dir(phones) else { return Vec::new() };
    let mut names: Vec<String> = entries
        .flatten()
        .filter(|e| {
            fs::read_to_string(e.path().join(".create-state")).is_ok_and(|s| !s.lines().any(|l| l.trim() == "booted"))
        })
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    names.sort_unstable();
    names
}

/// One device and iOS version setup/create-phone.py creates (`--list --tsv`).
pub struct Pairing {
    pub device: String,
    pub device_name: String,
    pub ios: String,
    pub build: String,
    pub tested: String,
    pub default: bool,
}

pub fn parse_pairings(text: &str) -> Vec<Pairing> {
    text.lines()
        .filter_map(|line| {
            let f: Vec<&str> = line.trim_end_matches('\r').split('\t').collect();
            let [device, device_name, ios, build, tested, default] = f.as_slice() else { return None };
            Some(Pairing {
                device: device.to_string(),
                device_name: device_name.to_string(),
                ios: ios.to_string(),
                build: build.to_string(),
                tested: tested.to_string(),
                default: *default == "1",
            })
        })
        .collect()
}

/// A folder name for a new phone of this pairing that is not taken yet: "iPhone 27.0.1", "iPad 26.6.2 (2)".
pub fn new_name(phones: &Path, pairing: &Pairing) -> String {
    let kind = if pairing.device.starts_with("iPad") { "iPad" } else { "iPhone" };
    let base = format!("{kind} {}", pairing.ios);
    (1..).map(|n| if n == 1 { base.clone() } else { format!("{base} ({n})") })
        .find(|name| !phones.join(name).exists())
        .unwrap_or(base)
}

/// Parses `NAME  stopped, vsock CID 3` / `NAME  normal (QEMU PID 123), vsock CID 3`.
pub fn parse_list(text: &str) -> Vec<Phone> {
    text.lines()
        .filter_map(|line| {
            let (left, _) = line.rsplit_once(", vsock CID ")?;
            let left = left.trim_end();
            if let Some(name) = left.strip_suffix("stopped") {
                return Some(Phone::new(name.trim_end().to_string(), None));
            }
            let at = left.rfind(" (QEMU PID ")?;
            let (name, mode) = left[..at].trim_end().rsplit_once(' ')?;
            Some(Phone::new(name.trim_end().to_string(), Some(mode.to_string())))
        })
        .collect()
}

/// The display choices: (label, warwin.py arguments, iOS scale).
pub const DISPLAYS: [(&str, &str, &[&str], u32); 3] = [
    ("Smooth 1x", "fastest · about 50 frames/s scrolling", &["--scale", "1", "--align32"], 1),
    ("Sharp 2x", "sharper text · about 40 frames/s", &["--scale", "2"], 2),
    ("Full 3x", "the real iPhone's pixels · about 24 frames/s", &["--scale", "3"], 3),
];

fn size(path: &Path) -> Option<(u32, u32)> {
    let text = fs::read_to_string(path).ok()?;
    let (w, h) = text.trim().split_once('x')?;
    Some((w.parse().ok()?, h.parse().ok()?))
}

/// The phone's current iOS scale (1-3) and display size, from its gfx-res and gfx-res.3x.
pub fn display(phone: &Path) -> Option<(u32, String)> {
    let (w, h) = size(&phone.join("gfx-res"))?;
    let (_, h3) = size(&phone.join("gfx-res.3x")).unwrap_or((1290, 2796));
    let scale = ((h * 3 + h3 / 2) / h3.max(1)).clamp(1, 3);
    Some((scale, format!("{w}x{h}")))
}

/// The phone's active supervisor run, if any, after finishing any run an unclean stop left behind.
pub fn active_run(phone: &Path) -> Option<PathBuf> {
    // Best effort here (a UI query); vm::active, which every boot goes through, reports failures.
    let _ = crate::vm::recover_stale(phone);
    fs::read_dir(phone.join(".windows-runs"))
        .ok()?
        .flatten()
        .map(|e| e.path())
        .find(|run| run.join("state.json").is_file() && !run.join("stopped").exists())
}

pub enum Action {
    Step(String),
    Detail(String),
    Info(String),
    Warn(String),
    Error(String),
    /// The run directory (from windows_vm.py's state or warwin.py's last line).
    Run(PathBuf),
    /// Normal boot completed, with its run directory and whether guest tools are ready.
    Ready(PathBuf, bool),
    Ignore,
}

fn script(note: &str) -> Option<&str> {
    let end = note.find(".py")? + 3;
    let start = note[..end].rfind(['\\', '/', ' ', '"']).map_or(0, |i| i + 1);
    Some(&note[start..end])
}

/// Turns one `[setup] ...` note of windows_setup.py into a step.
fn note(text: &str) -> Action {
    let starts = |p: &str| text.starts_with(p);
    if let Some(name) = script(text) {
        let args = &text[text.find(name).map_or(0, |i| i + name.len())..];
        return Action::Step(match name {
            "windows_vm.py" if args.trim_start().starts_with("start") => "Starting QEMU and the GPU window".into(),
            "windows_vm.py" if args.trim_start().starts_with("stop") => "Stopping QEMU".into(),
            "display-scale.py" if args.trim_end().trim_end_matches('"').ends_with(".bin") => "Reading the display settings".into(),
            "display-scale.py" => "Writing the boot display scale".into(),
            "guest-dt-scale.py" => "Changing iOS's screen scale".into(),
            "service-profile.py" => "Applying the service profile".into(),
            "guest-1x-logo.py" => "Drawing the 1x boot logo".into(),
            other => format!("Running {other}"),
        });
    }
    if starts("waiting for vphoned health") {
        Action::Step("Booting iOS".into())
    } else if starts("iOS is drawing; connecting to the Warwin guest tools") {
        Action::Step("Connecting to guest tools".into())
    } else if starts("unlocking the screen") {
        Action::Step("Unlocking the screen".into())
    } else if let Some(rest) = text.strip_prefix("screen.unlock did not unlock") {
        Action::Detail(match rest.rsplit_once("trying a ") {
            Some((_, how)) => format!("still locked, trying a {how}"),
            None => "still locked, retrying".into(),
        })
    } else if starts("unlocked by a") {
        Action::Detail(text.into())
    } else if starts("FrontBoard launch watchdog") {
        Action::Step("Giving apps more time to launch (one time)".into())
    } else if starts("waiting for SpringBoard") {
        Action::Detail("waiting for SpringBoard to restart".into())
    } else if starts("guest NIC has no IPv4 address") {
        Action::Step("Setting up the phone's network".into())
    } else if starts("waiting for guest IPv4") {
        Action::Detail("waiting for an IP address".into())
    } else if let Some(address) = text.strip_prefix("guest network: ") {
        Action::Info(format!("Network: {address}"))
    } else if let Some(rest) = text.strip_prefix("waiting for ") {
        Action::Detail(format!("waiting for {}", rest.split(';').next().unwrap_or(rest)))
    } else {
        Action::Detail(text.into())
    }
}

/// Follows warwin.py's start output. windows_vm.py's JSON state is swallowed (its "run" kept).
#[derive(Default)]
pub struct Translator {
    json_depth: i32,
}

impl Translator {
    pub fn line(&mut self, line: &str) -> Action {
        let trimmed = line.trim();
        if self.json_depth > 0 || (trimmed.starts_with('{') && !trimmed.contains("[setup]")) {
            self.json_depth += trimmed.matches('{').count() as i32 - trimmed.matches('}').count() as i32;
            if let Some(rest) = trimmed.strip_prefix("\"run\": \"") {
                let path = rest.trim_end_matches(',').trim_end_matches('"').replace("\\\\", "\\");
                return Action::Run(PathBuf::from(path));
            }
            return Action::Ignore;
        }
        if let Some(text) = trimmed.strip_prefix("[setup] ").or_else(|| trimmed.strip_prefix("[dry-run] ")) {
            return note(text);
        }
        if let Some(text) = trimmed.strip_prefix("warning: ") {
            return Action::Warn(text.into());
        }
        if let Some(text) = trimmed.strip_prefix("error: ") {
            return Action::Error(text.into());
        }
        for (separator, tools_ready) in [(": running; log: ", true), (": running without guest tools; log: ", false)] {
            if let Some((_, log)) = trimmed.split_once(separator) {
                return Action::Ready(Path::new(log).parent().map(Path::to_path_buf).unwrap_or_default(), tools_ready);
            }
        }
        if let Some((_, rest)) = trimmed.split_once(": display ") {
            if let Some((size, _)) = rest.split_once("; restarting") {
                return Action::Info(format!("Display set to {size}; restarting the phone"));
            }
        }
        if trimmed.is_empty() || trimmed == "interrupted" {
            return Action::Ignore;
        }
        Action::Detail(trimmed.into())
    }
}

/// setup/create-phone.py's steps: (its name, the step line, what to expect).
pub const CREATE_STEPS: [(&str, &str, &str); 9] = [
    ("sanity", "Checking Warwin's tools and free space", ""),
    ("bundle", "Making the phone's storage", ""),
    ("firmware", "Downloading iOS and cloudOS 26.4 from Apple", "12-14 GB"),
    ("gpu-driver", "Getting Apple's GPU driver from cloudOS", "reads it from the cloudOS download; a few minutes"),
    ("prepare", "Preparing the iOS firmware", "a few minutes"),
    ("patch", "Patching the firmware for the virtual iPhone", "a few minutes"),
    ("restore", "Installing iOS on the phone", "about an hour"),
    ("cfw", "Installing Warwin's helpers into iOS", "can take an hour"),
    ("booted", "Starting iOS for the first time", "the first boot sets iOS up; 10-40 minutes"),
];

/// What to expect from a creation step line (empty if nothing to say).
pub fn create_hint(label: &str) -> &'static str {
    CREATE_STEPS.iter().find(|(_, l, _)| *l == label).map_or("", |(_, _, hint)| hint)
}

/// Follows create-phone.py: its `==> step` lines are the steps; what runs inside a step (QEMU
/// starts, downloads, restores) is that step's detail.
#[derive(Default)]
pub struct Creation {
    inner: Translator,
    progress: bool,
    has_phase: bool,
}

impl Creation {
    pub fn with_progress(progress: bool) -> Self {
        Self { progress, ..Self::default() }
    }

    pub fn line(&mut self, line: &str) -> Action {
        let trimmed = line.trim();
        if let Some(step) = trimmed.strip_prefix("==> ") {
            self.has_phase = false;
            let label = CREATE_STEPS.iter().find(|(s, ..)| *s == step).map_or(step, |(_, l, _)| l);
            return Action::Step(label.to_string());
        }
        if self.progress {
            if let Some(phase) = trimmed.strip_prefix("setup-progress: ") {
                self.has_phase = true;
                return Action::Detail(phase.replace(" | ", " · "));
            }
            if let Some(rest) = trimmed.strip_prefix("download: ") {
                return Action::Detail(transfer_detail(rest, false));
            }
            if let Some(rest) = trimmed.strip_prefix("verify: ") {
                return Action::Detail(transfer_detail(rest, true));
            }
        }
        if let Some(rest) = trimmed.strip_prefix("download: ") {
            return Action::Detail(rest.into());
        }
        if let Some(rest) = trimmed.strip_prefix("verify: ") {
            return Action::Detail(format!("checking {rest}"));
        }
        if (trimmed.starts_with("[setup] ") && trimmed.ends_with("(already done)"))
            || trimmed.starts_with("VM: ")
            || trimmed.starts_with("Creation complete")
            || trimmed.starts_with("Re-run the same command")
        {
            return Action::Ignore;
        }
        match self.inner.line(line) {
            Action::Step(_) | Action::Detail(_) if self.has_phase => Action::Ignore,
            Action::Step(s) => Action::Detail(s),
            Action::Ready(..) => Action::Ignore,
            other => other,
        }
    }
}

/// Put progress before the long firmware name so a narrow terminal retains the percent and ETA.
fn transfer_detail(text: &str, verify: bool) -> String {
    if let Some((name, rest)) = text.rsplit_once(" (")
        && let Some((percent, rates)) = rest.split_once("%)")
        && !percent.is_empty() && percent.bytes().all(|b| b.is_ascii_digit())
    {
        let eta = rates.rsplit(", ").next().filter(|part| part.ends_with(" left"));
        let prefix = if verify { "Checking " } else { "" };
        return if let Some(eta) = eta {
            format!("{percent}% · {eta} · {prefix}{name}")
        } else {
            format!("{percent}% · {prefix}{name}{rates}")
        };
    }
    if verify { format!("Checking {text}") } else { text.to_owned() }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn list() {
        let phones = parse_list(
            "final-1                          stopped, vsock CID 3\n\
             my phone                         normal (QEMU PID 4242), vsock CID 4\n\
             No completed phones in D:\\x\n",
        );
        assert_eq!(phones.len(), 2);
        assert_eq!((phones[0].name.as_str(), phones[0].mode.as_deref()), ("final-1", None));
        assert_eq!((phones[1].name.as_str(), phones[1].mode.as_deref()), ("my phone", Some("normal")));
    }

    #[test]
    fn ios() {
        let dir = std::env::temp_dir().join(format!("warwin-ios-label-{}", std::process::id()));
        fs::create_dir_all(dir.join("FirmwareOriginals/iPad16,1,iPad16,2_27.0.1_24A446_Restore")).unwrap();
        fs::write(
            dir.join("restore-info.json"),
            "{\n  \"cloudOS\" : {\n    \"build\" : \"23E5207q\",\n    \"version\" : \"26.4\"\n  },\n  \"device\" : \"iPhone99,11\",\n  \"ios\" : {\n    \"build\" : \"24A446\",\n    \"version\" : \"27.0.1\"\n  }\n}",
        )
        .unwrap();
        assert_eq!(ios_label(&dir).as_deref(), Some("iOS 27.0.1 · iPad16,1"));
        assert_eq!(min_scale(&dir), 2);
        fs::remove_dir_all(dir.join("FirmwareOriginals")).unwrap();
        assert_eq!(ios_label(&dir).as_deref(), Some("iOS 27.0.1"));
        fs::write(dir.join(".create-pairing"), "iPhone19,4 27.1\n").unwrap();
        assert_eq!(ios_label(&dir).as_deref(), Some("iOS 27.1 · iPhone19,4"));
        assert_eq!(min_scale(&dir), 3);
        fs::write(dir.join(".create-state"), "sanity\nbundle\n").unwrap();
        let parent = dir.parent().unwrap();
        assert!(unfinished(parent).iter().any(|n| dir.ends_with(n)));
        fs::write(dir.join(".create-state"), "sanity\nbooted\n").unwrap();
        assert!(!unfinished(parent).iter().any(|n| dir.ends_with(n)));
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn pairings() {
        let list = parse_pairings(
            "iPhone17,3\tiPhone 16\t26.6.2\t23G90\ttested on Windows\t1\r\n\
             iPad16,1\tiPad mini (A17 Pro)\t27.0.1\t24A446\ttested on macOS only\t0\n\
             warning: something else\n",
        );
        assert_eq!(list.len(), 2);
        assert!(list[0].default && !list[1].default);
        assert_eq!((list[1].device.as_str(), list[1].ios.as_str()), ("iPad16,1", "27.0.1"));
        let dir = std::env::temp_dir().join(format!("warwin-new-name-{}", std::process::id()));
        fs::create_dir_all(dir.join("iPad 27.0.1")).unwrap();
        assert_eq!(new_name(&dir, &list[0]), "iPhone 26.6.2");
        assert_eq!(new_name(&dir, &list[1]), "iPad 27.0.1 (2)");
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn translate() {
        let mut t = Translator::default();
        let start = r#"  [setup] D:\p\python.exe -B -u D:\w\tools\windows_vm.py start D:\vms\final-1 D:\vms\final-1\.windows-runs\normal-30 --mode normal --gfx"#;
        assert!(matches!(t.line(start), Action::Step(s) if s.starts_with("Starting QEMU")));
        assert!(matches!(t.line("{"), Action::Ignore));
        assert!(matches!(t.line(r#"  "vm": "D:\\vms\\final-1","#), Action::Ignore));
        assert!(matches!(t.line(r#"  "run": "D:\\vms\\final-1\\.windows-runs\\normal-30","#),
            Action::Run(p) if p == Path::new(r"D:\vms\final-1\.windows-runs\normal-30")));
        assert!(matches!(t.line(r#"  "pids": {"#), Action::Ignore));
        assert!(matches!(t.line(r#"    "qemu": 12"#), Action::Ignore));
        assert!(matches!(t.line("  }"), Action::Ignore));
        assert!(matches!(t.line("}"), Action::Ignore));
        assert!(matches!(t.line("  [setup] waiting for vphoned health; guest log: D:\\x\\qemu.log"), Action::Step(s) if s == "Booting iOS"));
        assert!(matches!(t.line(r#"  [setup] D:\p\python.exe -B -u D:\w\tools\display-scale.py D:\vms\final-1\nvram.bin"#),
            Action::Step(s) if s == "Reading the display settings"));
        assert!(matches!(t.line(r#"  [setup] D:\p\python.exe -B -u D:\w\tools\display-scale.py D:\vms\final-1\nvram.bin 1"#),
            Action::Step(s) if s == "Writing the boot display scale"));
        assert!(matches!(t.line("final-1: display 448x932 at 1x; restarting"), Action::Info(_)));
        assert!(matches!(t.line("warning: the guest NIC got no IPv4 address"), Action::Warn(_)));
        assert!(matches!(t.line(r"final-1: running; log: D:\vms\final-1\.windows-runs\normal-30\qemu.log"),
            Action::Ready(p, true) if p == Path::new(r"D:\vms\final-1\.windows-runs\normal-30")));
        assert!(matches!(t.line(r"final-1: running without guest tools; log: D:\vms\final-1\.windows-runs\normal-30\qemu.log"),
            Action::Ready(p, false) if p == Path::new(r"D:\vms\final-1\.windows-runs\normal-30")));
    }

    #[test]
    fn creation() {
        let mut c = Creation::default();
        assert!(matches!(c.line("==> firmware"), Action::Step(s) if s.starts_with("Downloading iOS")));
        assert_eq!(create_hint("Downloading iOS and cloudOS 26.4 from Apple"), "12-14 GB");
        assert!(matches!(c.line("download: cloudOS-26.4-23E5207q.ipsw 0.5 of 1.2 GB (41%), 30.1 MB/s, 24 s left"),
            Action::Detail(d) if d.starts_with("cloudOS-26.4")));
        assert!(matches!(c.line("  [setup] sanity (already done)"), Action::Ignore));
        let start = r#"  [setup] D:\p\python.exe -B -u D:\w\tools\windows_vm.py start D:\vms\x D:\vms\x\.windows-runs\dfu-1 --mode dfu --no-gfx"#;
        assert!(matches!(c.line(start), Action::Detail(s) if s.starts_with("Starting QEMU")));
        assert!(matches!(c.line("error: restore failed: boom"), Action::Error(_)));
    }

    #[test]
    fn focused_creation_progress() {
        let mut c = Creation::with_progress(true);
        assert!(matches!(c.line("==> firmware"), Action::Step(_)));
        assert!(matches!(c.line("download: iPhone_Restore.ipsw 3.0 of 10.0 GB (30%), 8.0 MB/s, 14 min left"),
            Action::Detail(d) if d == "30% · 14 min left · iPhone_Restore.ipsw 3.0 of 10.0 GB"));
        assert!(matches!(c.line("verify: iPhone_Restore.ipsw (downloaded part) 3.0 of 10.0 GB (30%)"),
            Action::Detail(d) if d == "30% · Checking iPhone_Restore.ipsw (downloaded part) 3.0 of 10.0 GB"));
        assert!(matches!(c.line("==> restore"), Action::Step(_)));
        assert!(matches!(c.line("setup-progress: 20% | about 7 min left | Sending the iOS filesystem"),
            Action::Detail(d) if d == "20% · about 7 min left · Sending the iOS filesystem"));
        assert!(matches!(c.line("USB: 05ac:12ac"), Action::Ignore));
        assert!(matches!(c.line("error: restore failed"), Action::Error(_)));
        assert!(matches!(c.line("==> cfw"), Action::Step(_)));
        assert!(matches!(c.line("Waiting for SSH"), Action::Detail(_)));
    }
}
