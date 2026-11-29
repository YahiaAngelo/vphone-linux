//! The console: VT output, raw key input, Ctrl+C and window-close notification.

use std::io::{self, Write};
use std::process::{Command, ExitStatus};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use windows_sys::Win32::Foundation::{CloseHandle, GENERIC_READ, GENERIC_WRITE, HANDLE, INVALID_HANDLE_VALUE, WAIT_OBJECT_0};
use windows_sys::Win32::Storage::FileSystem::{CreateFileW, FILE_SHARE_READ, FILE_SHARE_WRITE, OPEN_EXISTING};
use windows_sys::Win32::System::Console::{
    AllocConsole, CONSOLE_SCREEN_BUFFER_INFO, CTRL_BREAK_EVENT, CTRL_C_EVENT, FlushConsoleInputBuffer,
    GetConsoleMode, GetConsoleScreenBufferInfo, GetStdHandle, INPUT_RECORD, KEY_EVENT,
    ReadConsoleInputW, STD_ERROR_HANDLE, STD_HANDLE, STD_INPUT_HANDLE, STD_OUTPUT_HANDLE,
    SetConsoleCtrlHandler, SetConsoleMode, SetConsoleOutputCP, SetStdHandle,
};
use windows_sys::Win32::System::Threading::WaitForSingleObject;

const ENABLE_PROCESSED_INPUT: u32 = 0x1;
const ENABLE_LINE_INPUT: u32 = 0x2;
const ENABLE_ECHO_INPUT: u32 = 0x4;
const ENABLE_QUICK_EDIT_MODE: u32 = 0x40;
const ENABLE_EXTENDED_FLAGS: u32 = 0x80;
const ENABLE_VIRTUAL_TERMINAL_PROCESSING: u32 = 0x4;

const VK_RETURN: u16 = 0x0D;
const VK_ESCAPE: u16 = 0x1B;
const VK_UP: u16 = 0x26;
const VK_DOWN: u16 = 0x28;

/// Set by the console control handler: Ctrl+C or Ctrl+Break reached us as a signal (a child
/// switched processed input back on), or the window is closing.
static INTERRUPTED: AtomicBool = AtomicBool::new(false);

unsafe extern "system" fn on_control(kind: u32) -> i32 {
    if kind == CTRL_C_EVENT || kind == CTRL_BREAK_EVENT {
        INTERRUPTED.store(true, Ordering::SeqCst);
    }
    // Close, logoff and shutdown: the phone's supervisor is detached and keeps running, as with [d].
    1
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Key {
    Up,
    Down,
    Enter,
    Escape,
    Interrupt,
    Char(char),
}

pub struct Console {
    input: HANDLE,
    output: HANDLE,
    saved_input: Option<u32>,
    saved_output: Option<u32>,
}

fn mode(handle: HANDLE) -> Option<u32> {
    let mut mode = 0;
    (!handle.is_null() && handle != INVALID_HANDLE_VALUE && unsafe { GetConsoleMode(handle, &mut mode) } != 0)
        .then_some(mode)
}

/// `CONIN$` / `CONOUT$`: this process's console, whatever its std handles point at.
fn open_console(name: &str) -> HANDLE {
    let wide: Vec<u16> = name.encode_utf16().chain([0]).collect();
    unsafe {
        CreateFileW(
            wide.as_ptr(),
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            std::ptr::null(),
            OPEN_EXISTING,
            0,
            std::ptr::null_mut(),
        )
    }
}

/// Whether this process has a console to draw in (none when Explorer started it: the manifest's
/// detached console allocation policy).
pub fn attached() -> bool {
    let handle = open_console("CONOUT$");
    handle != INVALID_HANDLE_VALUE && unsafe { CloseHandle(handle) } != 0
}

/// The std handle if it is the console, else the console opened directly (and made the std
/// handle, so that println! and children see it too).
fn console_std(which: STD_HANDLE, name: &str) -> HANDLE {
    let handle = unsafe { GetStdHandle(which) };
    if mode(handle).is_some() {
        return handle;
    }
    let handle = open_console(name);
    if handle != INVALID_HANDLE_VALUE {
        unsafe { SetStdHandle(which, handle) };
    }
    handle
}

impl Console {
    pub fn open() -> Console {
        if !attached() {
            unsafe { AllocConsole() };
        }
        let input = console_std(STD_INPUT_HANDLE, "CONIN$");
        let output = console_std(STD_OUTPUT_HANDLE, "CONOUT$");
        console_std(STD_ERROR_HANDLE, "CONOUT$");
        let saved_input = mode(input);
        let saved_output = mode(output);
        unsafe {
            SetConsoleOutputCP(65001);
            if let Some(m) = saved_output {
                SetConsoleMode(output, m | ENABLE_VIRTUAL_TERMINAL_PROCESSING);
            }
            if let Some(m) = saved_input {
                // Raw keys: no line editing or echo, Ctrl+C as a key, no mouse selection pausing output.
                let raw = (m & !(ENABLE_LINE_INPUT | ENABLE_ECHO_INPUT | ENABLE_PROCESSED_INPUT | ENABLE_QUICK_EDIT_MODE))
                    | ENABLE_EXTENDED_FLAGS;
                SetConsoleMode(input, raw);
            }
            SetConsoleCtrlHandler(Some(on_control), 1);
        }
        let console = Console { input, output, saved_input, saved_output };
        console.write(&format!("\x1b]0;{}\x07\x1b[?25l", crate::window::TITLE));
        console
    }

    pub fn write(&self, text: &str) {
        let mut out = io::stdout().lock();
        let _ = out.write_all(text.as_bytes());
        let _ = out.flush();
    }

    pub fn columns(&self) -> usize {
        self.size().0
    }

    pub(crate) fn size(&self) -> (usize, usize) {
        let mut info: CONSOLE_SCREEN_BUFFER_INFO = unsafe { std::mem::zeroed() };
        if unsafe { GetConsoleScreenBufferInfo(self.output, &mut info) } == 0 {
            return (100, 0);
        }
        let columns = (info.srWindow.Right - info.srWindow.Left + 1).max(20) as usize;
        let rows = (info.srWindow.Bottom - info.srWindow.Top + 1).max(0) as usize;
        (columns, rows)
    }

    /// The next key pressed within `timeout`, if any.
    pub fn key(&self, timeout: Duration) -> Option<Key> {
        let deadline = Instant::now() + timeout;
        loop {
            if INTERRUPTED.swap(false, Ordering::SeqCst) {
                return Some(Key::Interrupt);
            }
            let left = deadline.saturating_duration_since(Instant::now());
            if self.saved_input.is_none() {
                std::thread::sleep(left);
                return None;
            }
            // Wake at least every 250 ms for a control-handler interrupt.
            let wait = left.min(Duration::from_millis(250)).as_millis() as u32;
            if unsafe { WaitForSingleObject(self.input, wait) } == WAIT_OBJECT_0 {
                let mut record: INPUT_RECORD = unsafe { std::mem::zeroed() };
                let mut read = 0;
                if unsafe { ReadConsoleInputW(self.input, &mut record, 1, &mut read) } != 0
                    && read == 1
                    && u32::from(record.EventType) == KEY_EVENT
                {
                    let event = unsafe { record.Event.KeyEvent };
                    if event.bKeyDown != 0 {
                        let ch = unsafe { event.uChar.UnicodeChar };
                        let key = match (event.wVirtualKeyCode, ch) {
                            (_, 3) => Some(Key::Interrupt),
                            (VK_UP, _) => Some(Key::Up),
                            (VK_DOWN, _) => Some(Key::Down),
                            (VK_RETURN, _) => Some(Key::Enter),
                            (VK_ESCAPE, _) => Some(Key::Escape),
                            (_, 0) => None,
                            (_, c) => char::from_u32(u32::from(c)).map(|c| Key::Char(c.to_ascii_lowercase())),
                        };
                        if key.is_some() {
                            return key;
                        }
                    }
                }
                continue;
            }
            if Instant::now() >= deadline {
                return None;
            }
        }
    }

    /// Let an interactive child use this console while the monitor owns neither input nor drawing.
    pub fn run_interactive(&self, command: &mut Command) -> io::Result<ExitStatus> {
        let raw = mode(self.input).ok_or_else(io::Error::last_os_error)?;
        let cooked = (raw | ENABLE_LINE_INPUT | ENABLE_ECHO_INPUT | ENABLE_PROCESSED_INPUT)
            & !ENABLE_QUICK_EDIT_MODE;
        unsafe { FlushConsoleInputBuffer(self.input) };
        if unsafe { SetConsoleMode(self.input, cooked) } == 0 {
            return Err(io::Error::last_os_error());
        }
        self.write("\x1b[?1049h\x1b[?25h");
        let result = command.status();
        unsafe {
            FlushConsoleInputBuffer(self.input);
            SetConsoleMode(self.input, raw);
        }
        // Ctrl+C cancelled the Store, not the phone or the resumed launcher.
        INTERRUPTED.store(false, Ordering::SeqCst);
        self.write("\x1b[?1049l\x1b[?25l");
        result
    }

    /// Drops keys typed while nothing was listening (e.g. during a long step).
    pub fn drain(&self) {
        while self.key(Duration::ZERO).is_some() {}
    }
}

impl Drop for Console {
    fn drop(&mut self) {
        self.write("\x1b[0m\x1b[?25h");
        unsafe {
            if let Some(m) = self.saved_input {
                SetConsoleMode(self.input, m);
            }
            if let Some(m) = self.saved_output {
                SetConsoleMode(self.output, m);
            }
        }
    }
}
