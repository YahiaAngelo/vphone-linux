//! Tasks whose output arrives as events, so the UI keeps animating and reading keys while they
//! run. First-run and fallback tasks use a child process; everyday native tasks use a thread.

use std::fs::File;
use std::io::{BufRead, BufReader, Read, Write};
use std::os::windows::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::sync::atomic::{AtomicBool, Ordering};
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
    NativeExit(i32),
}

pub type Log = Arc<Mutex<Option<File>>>;

pub fn log_line(log: &Log, text: &str) {
    if let Some(file) = log.lock().unwrap().as_mut() {
        let _ = writeln!(file, "{text}");
    }
}

pub struct Job {
    worker: Worker,
    rx: Receiver<Raw>,
    open: u8,
    log: Log,
    done: bool,
}

enum Worker {
    Child(Child),
    Thread(Arc<AtomicBool>, Option<thread::JoinHandle<()>>),
}

pub struct Emitter {
    tx: Sender<Raw>,
    cancel: Arc<AtomicBool>,
}

impl Emitter {
    pub fn out(&self, line: String) { let _ = self.tx.send(Raw::Line(false, line)); }
    pub fn err(&self, line: String) { let _ = self.tx.send(Raw::Line(true, line)); }
    pub fn cancel(&self) -> &AtomicBool { &self.cancel }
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
        Ok(Job { worker: Worker::Child(child), rx, open: 2, log: log.clone(), done: false })
    }

    pub fn native(label: &str, log: &Log, run: impl FnOnce(&Emitter) -> std::io::Result<()> + Send + 'static) -> std::io::Result<Job> {
        log_line(log, &format!("$ native {label}"));
        let (tx, rx) = mpsc::channel();
        let cancel = Arc::new(AtomicBool::new(false));
        let out = Emitter { tx, cancel: cancel.clone() };
        let worker = thread::Builder::new().spawn(move || {
            let code = match run(&out) {
                Ok(()) => 0,
                Err(e) => { out.err(format!("error: {e}")); 1 }
            };
            let _ = out.tx.send(Raw::NativeExit(code));
        })?;
        Ok(Job { worker: Worker::Thread(cancel, Some(worker)), rx, open: 1, log: log.clone(), done: false })
    }

    pub fn cancel_native(&self) -> bool {
        let Worker::Thread(cancel, _) = &self.worker else { return false; };
        cancel.store(true, Ordering::Relaxed);
        true
    }

    /// Like `spawn`, in a new console process group so that `interrupt` reaches it (and the
    /// processes it starts) and not Warwin.
    pub fn spawn_group(mut command: Command, log: &Log) -> std::io::Result<Job> {
        command.creation_flags(CREATE_NEW_PROCESS_GROUP);
        Job::spawn(command, log)
    }

    /// Sends Ctrl+Break to a `spawn_group` job's process group (Python: SIGBREAK).
    pub fn interrupt(&self) {
        if !self.done && let Worker::Child(child) = &self.worker {
            log_line(&self.log, "ctrl+break");
            unsafe { GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, child.id()) };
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
                Ok(Raw::NativeExit(code)) => return self.finish(Some(code)),
                Err(RecvTimeoutError::Timeout) => return None,
                Err(RecvTimeoutError::Disconnected) => self.open = 0,
            }
        }
        let code = match &mut self.worker {
            Worker::Child(child) => child.wait().ok().and_then(|s| s.code()),
            Worker::Thread(..) => None,
        };
        self.finish(code)
    }

    fn finish(&mut self, code: Option<i32>) -> Option<Event> {
        self.done = true;
        log_line(&self.log, &format!("exit {code:?}"));
        Some(Event::Exit(code))
    }

    /// Ends the process (not its detached children, such as the VM supervisor).
    pub fn kill(&mut self) {
        if !self.done {
            match &mut self.worker {
                Worker::Child(child) => {
                    let _ = child.kill();
                    let _ = child.wait();
                }
                Worker::Thread(cancel, worker) => {
                    cancel.store(true, Ordering::Relaxed);
                    if let Some(worker) = worker.take() {
                        let _ = worker.join();
                    }
                }
            }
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
