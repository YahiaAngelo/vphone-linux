//! The terminal's loopback MCP service, independent of the phone's lifetime.

use crate::job::{Event, Job, Log};
use crate::layout::Layout;
use std::io;
use std::net::{Ipv4Addr, SocketAddrV4};
use std::path::Path;
use std::process::Command;
use std::time::{Duration, Instant};

const FIRST_PORT: u16 = 8765;
const LAST_PORT: u16 = 8775;
const START_TIMEOUT: Duration = Duration::from_secs(10);

fn command(layout: &Layout) -> Command {
    layout.python(&layout.tool("warwin-mcp.py"))
}

fn serve_command(layout: &Layout, name: &str, phones: &Path, headless: bool, port: u16) -> Command {
    let mut cmd = command(layout);
    cmd.args(["--http", "--port"]).arg(port.to_string()).arg("--vm").arg(name).env("WARWIN_PHONES", phones);
    if headless { cmd.arg("--headless"); }
    cmd
}

pub fn install_command(layout: &Layout) -> Command {
    let mut cmd = command(layout);
    cmd.args(["install", "all"]);
    cmd
}

fn listening_address(line: &str, port: u16) -> Option<SocketAddrV4> {
    let address: SocketAddrV4 = line.strip_prefix("warwin-mcp listening on http://")?.strip_suffix("/mcp")?.parse().ok()?;
    (address == SocketAddrV4::new(Ipv4Addr::LOCALHOST, port)).then_some(address)
}

fn port_busy(port: u16, code: Option<i32>, error: &str) -> bool {
    code == Some(2) && error.strip_prefix("warwin-mcp: port ")
        .and_then(|line| line.strip_suffix(" is already in use"))
        .and_then(|number| number.parse().ok()) == Some(port)
}

pub enum Notice {
    Starting,
    On(SocketAddrV4),
    Off,
    Failed(String),
}

struct Instance {
    job: Job,
    port: u16,
    deadline: Option<Instant>,
    last_error: String,
}

pub struct Server<'a> {
    layout: &'a Layout,
    log: &'a Log,
    name: &'a str,
    phones: &'a Path,
    headless: bool,
    instance: Option<Instance>,
}

impl<'a> Server<'a> {
    pub fn new(layout: &'a Layout, log: &'a Log, name: &'a str, phones: &'a Path, headless: bool) -> Self {
        Self { layout, log, name, phones, headless, instance: None }
    }

    fn start(&mut self, port: u16, deadline: Instant) -> io::Result<()> {
        let cmd = serve_command(self.layout, self.name, self.phones, self.headless, port);
        let job = Job::spawn_owned(cmd, self.log)?;
        self.instance = Some(Instance { job, port, deadline: Some(deadline), last_error: String::new() });
        Ok(())
    }

    pub fn toggle(&mut self) -> Notice {
        if self.instance.take().is_some() {
            return Notice::Off;
        }
        match self.start(FIRST_PORT, Instant::now() + START_TIMEOUT) {
            Ok(()) => Notice::Starting,
            Err(e) => Notice::Failed(e.to_string()),
        }
    }

    pub fn starting(&self) -> bool {
        self.instance.as_ref().is_some_and(|instance| instance.deadline.is_some())
    }

    pub fn poll(&mut self) -> Option<Notice> {
        let instance = self.instance.as_mut()?;
        while let Some(event) = instance.job.next(Duration::ZERO) {
            match event {
                Event::Out(line) if instance.deadline.is_some() => {
                    if let Some(address) = listening_address(&line, instance.port) {
                        instance.deadline = None;
                        return Some(Notice::On(address));
                    }
                }
                Event::Err(line) if !line.is_empty() => instance.last_error = line,
                Event::Exit(code) => {
                    let Instance { port, deadline, last_error, .. } = self.instance.take().unwrap();
                    if let Some(deadline) = deadline && port_busy(port, code, &last_error) {
                        if port == LAST_PORT {
                            return Some(Notice::Failed(format!("ports {FIRST_PORT}–{LAST_PORT} are already in use")));
                        }
                        if Instant::now() < deadline {
                            return self.start(port + 1, deadline).err().map(|e| Notice::Failed(e.to_string()));
                        }
                    }
                    let reason = if last_error.is_empty() {
                        code.map_or_else(|| "server exited".to_string(), |code| format!("server exited with code {code}"))
                    } else { last_error };
                    return Some(Notice::Failed(reason));
                }
                _ => {}
            }
        }
        if instance.deadline.is_some_and(|deadline| Instant::now() >= deadline) {
            self.instance = None;
            return Some(Notice::Failed("no listening address after 10 seconds".into()));
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::OsStr;

    #[test]
    fn readiness_requires_the_requested_loopback_endpoint() {
        let port = 8771;
        let ready = "warwin-mcp listening on http://127.0.0.1:8771/mcp";
        assert_eq!(listening_address(ready, port), Some(SocketAddrV4::new(Ipv4Addr::LOCALHOST, port)));
        for bad in [
            "warwin-mcp listening on http://0.0.0.0:8771/mcp",
            "warwin-mcp listening on http://127.0.0.1:8765/mcp",
            "warwin-mcp listening on http://127.0.0.1:8771/mcp/",
            "warwin-mcp listening on http://127.0.0.1:65536/mcp",
            "other process listening on http://127.0.0.1:8771/mcp",
        ] {
            assert_eq!(listening_address(bad, port), None, "{bad}");
        }
    }

    #[test]
    fn retries_only_the_bind_conflict_for_this_port() {
        let message = "warwin-mcp: port 8765 is already in use";
        assert!(port_busy(8765, Some(2), message));
        assert!(!port_busy(8766, Some(2), message));
        assert!(!port_busy(8765, Some(1), message));
        assert!(!port_busy(8765, Some(2), "argument --port: invalid int value"));
    }

    #[test]
    fn commands_use_the_active_layout_and_preserve_spaces_in_arguments() {
        for runtime in [None, Some(Path::new("D:/Warwin Folder/runtime"))] {
            let layout = Layout {
                python: runtime.map_or_else(|| "D:/Dev Tools/python.exe".into(), |p| p.join("python/python.exe")),
                scripts: runtime.map_or_else(|| "D:/Dev Checkout/warwin".into(), |p| p.join("warwin")),
                runtime: runtime.map(Path::to_path_buf),
            };
            let script = layout.tool("warwin-mcp.py");
            let phones = Path::new("D:/Warwin Folder/phones");
            for headless in [false, true] {
                let cmd = serve_command(&layout, "Test Phone", phones, headless, 8767);
                let mut expected: Vec<&OsStr> = ["-B", "-u"].map(OsStr::new).to_vec();
                expected.push(script.as_os_str());
                expected.extend(["--http", "--port", "8767", "--vm", "Test Phone"].map(OsStr::new));
                if headless { expected.push(OsStr::new("--headless")); }
                assert!(cmd.get_args().eq(expected));
                assert_eq!(cmd.get_program(), layout.python.as_os_str());
                assert_eq!(cmd.get_current_dir(), Some(layout.scripts.as_path()));
                assert!(cmd.get_envs().any(|(key, value)| key == "WARWIN_PHONES" && value == Some(phones.as_os_str())));
            }
            assert!(install_command(&layout).get_args().eq([
                OsStr::new("-B"), OsStr::new("-u"), script.as_os_str(), OsStr::new("install"), OsStr::new("all"),
            ]));
        }
    }
}
