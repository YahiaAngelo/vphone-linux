//! Phones (VM bundles): the list `setup/warwin.py --list` prints, their display scale, and the
//! translation of warwin.py's output into steps.

use std::fs;
use std::path::{Path, PathBuf};

pub struct Phone {
    pub name: String,
    /// `None` when stopped, else the run mode (`normal`, ...).
    pub mode: Option<String>,
}

/// Parses `NAME  stopped, vsock CID 3` / `NAME  normal (QEMU PID 123), vsock CID 3`.
pub fn parse_list(text: &str) -> Vec<Phone> {
    text.lines()
        .filter_map(|line| {
            let (left, _) = line.rsplit_once(", vsock CID ")?;
            let left = left.trim_end();
            if let Some(name) = left.strip_suffix("stopped") {
                return Some(Phone { name: name.trim_end().to_string(), mode: None });
            }
            let at = left.rfind(" (QEMU PID ")?;
            let (name, mode) = left[..at].trim_end().rsplit_once(' ')?;
            Some(Phone { name: name.trim_end().to_string(), mode: Some(mode.to_string()) })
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

/// The phone's active supervisor run, if any.
pub fn active_run(phone: &Path) -> Option<PathBuf> {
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
    /// warwin.py finished: the phone is up, with this run.
    Ready(PathBuf),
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
        if let Some((_, log)) = trimmed.split_once(": running; log: ") {
            return Action::Ready(Path::new(log).parent().map(Path::to_path_buf).unwrap_or_default());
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
    ("firmware", "Downloading iOS 26.6.2 and cloudOS 26.4 from Apple", "about 12 GB"),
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
}

impl Creation {
    pub fn line(&mut self, line: &str) -> Action {
        let trimmed = line.trim();
        if let Some(step) = trimmed.strip_prefix("==> ") {
            let label = CREATE_STEPS.iter().find(|(s, ..)| *s == step).map_or(step, |(_, l, _)| l);
            return Action::Step(label.to_string());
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
            Action::Step(s) => Action::Detail(s),
            Action::Ready(_) => Action::Ignore,
            other => other,
        }
    }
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
            Action::Ready(p) if p == Path::new(r"D:\vms\final-1\.windows-runs\normal-30")));
    }

    #[test]
    fn creation() {
        let mut c = Creation::default();
        assert!(matches!(c.line("==> firmware"), Action::Step(s) if s.starts_with("Downloading iOS")));
        assert_eq!(create_hint("Downloading iOS 26.6.2 and cloudOS 26.4 from Apple"), "about 12 GB");
        assert!(matches!(c.line("download: cloudOS-26.4-23E5207q.ipsw 0.5 of 1.2 GB (41%), 30.1 MB/s, 24 s left"),
            Action::Detail(d) if d.starts_with("cloudOS-26.4")));
        assert!(matches!(c.line("  [setup] sanity (already done)"), Action::Ignore));
        let start = r#"  [setup] D:\p\python.exe -B -u D:\w\tools\windows_vm.py start D:\vms\x D:\vms\x\.windows-runs\dfu-1 --mode dfu --no-gfx"#;
        assert!(matches!(c.line(start), Action::Detail(s) if s.starts_with("Starting QEMU")));
        assert!(matches!(c.line("error: restore failed: boom"), Action::Error(_)));
    }
}
