//! A child process whose stdout and stderr lines arrive as events, so the UI keeps animating
//! and reading keys while it runs. Every line also goes to the session log.

use std::fs::File;
use std::io::{BufRead, BufReader, Read, Write};
use std::os::windows::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use windows_sys::Win32::System::Console::{CTRL_BREAK_EVENT, GenerateConsoleCtrlEvent};
use windows_sys::Win32::System::Threading::CREATE_NEW_PROCESS_GROUP;

pub enum Event {
    Out(String),
    Err(String),
    /// The process ended (its exit code, if it had one) after both streams closed.
    Exit(Option<i32>),
}

enum Raw {
    Line(bool, String),
    Closed,
}

pub type Log = Arc<Mutex<Option<File>>>;

pub fn log_line(log: &Log, text: &str) {
    if let Some(file) = log.lock().unwrap().as_mut() {
        let _ = writeln!(file, "{text}");
    }
}

pub struct Job {
    child: Child,
    rx: Receiver<Raw>,
    open: u8,
    log: Log,
    done: bool,
}

fn pump(stream: impl Read + Send + 'static, is_err: bool, tx: Sender<Raw>) {
    thread::spawn(move || {
        let mut reader = BufReader::new(stream);
        let mut buf = Vec::new();
        while matches!(reader.read_until(b'\n', &mut buf), Ok(n) if n > 0) {
            let line = String::from_utf8_lossy(&buf).trim_end_matches(['\r', '\n']).to_string();
            buf.clear();
            if tx.send(Raw::Line(is_err, line)).is_err() {
                return;
            }
        }
        let _ = tx.send(Raw::Closed);
    });
}

impl Job {
    pub fn spawn(mut command: Command, log: &Log) -> std::io::Result<Job> {
        log_line(log, &format!("$ {command:?}"));
        let mut child = command.stdout(Stdio::piped()).stderr(Stdio::piped()).spawn()?;
        let (tx, rx) = mpsc::channel();
        pump(child.stdout.take().unwrap(), false, tx.clone());
        pump(child.stderr.take().unwrap(), true, tx);
        Ok(Job { child, rx, open: 2, log: log.clone(), done: false })
    }

    /// Like `spawn`, in a new console process group so that `interrupt` reaches it (and the
    /// processes it starts) and not Warwin.
    pub fn spawn_group(mut command: Command, log: &Log) -> std::io::Result<Job> {
        command.creation_flags(CREATE_NEW_PROCESS_GROUP);
        Job::spawn(command, log)
    }

    /// Sends Ctrl+Break to a `spawn_group` job's process group (Python: SIGBREAK).
    pub fn interrupt(&self) {
        if !self.done {
            log_line(&self.log, "ctrl+break");
            unsafe { GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, self.child.id()) };
        }
    }

    /// The next event within `timeout`; `None` if there was none yet (or after `Exit`).
    pub fn next(&mut self, timeout: Duration) -> Option<Event> {
        if self.done {
            return None;
        }
        while self.open > 0 {
            match self.rx.recv_timeout(timeout) {
                Ok(Raw::Line(is_err, line)) => {
                    log_line(&self.log, &format!("{} {line}", if is_err { "!" } else { ">" }));
                    return Some(if is_err { Event::Err(line) } else { Event::Out(line) });
                }
                Ok(Raw::Closed) => self.open -= 1,
                Err(RecvTimeoutError::Timeout) => return None,
                Err(RecvTimeoutError::Disconnected) => self.open = 0,
            }
        }
        self.done = true;
        let code = self.child.wait().ok().and_then(|s| s.code());
        log_line(&self.log, &format!("exit {code:?}"));
        Some(Event::Exit(code))
    }

    /// Ends the process (not its detached children, such as the VM supervisor).
    pub fn kill(&mut self) {
        if !self.done {
            let _ = self.child.kill();
            let _ = self.child.wait();
            self.done = true;
            log_line(&self.log, "killed");
        }
    }
}

impl Drop for Job {
    fn drop(&mut self) {
        self.kill();
    }
}
