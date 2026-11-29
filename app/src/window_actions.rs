//! Launcher actions from the SDL phone window via per-run, auto-reset Win32 events.

use std::io;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::ptr::null;

use windows_sys::Win32::Foundation::{ERROR_ALREADY_EXISTS, GetLastError, WAIT_OBJECT_0};
use windows_sys::Win32::System::Threading::{CreateEventW, WaitForSingleObject};

pub const SESSION_ENV: &str = "WARWIN_WINDOW_SESSION";

pub fn token(name: &str) -> Option<&str> {
    let token = name.strip_prefix("warwin-")?;
    (token.len() == 32 && token.bytes().all(|byte| byte.is_ascii_hexdigit())).then_some(token)
}

const COMMANDS: [(char, &str); 7] = [
    ('q', "quit"),
    ('r', "restart"),
    ('i', "install"),
    ('m', "mcp"),
    ('c', "mcp-clients"),
    ('h', "headless"),
    ('d', "detach"),
];

pub struct WindowActions([OwnedHandle; COMMANDS.len()]);

impl WindowActions {
    pub fn listen(token: &str) -> io::Result<Self> {
        fn event(token: &str, command: &str) -> io::Result<OwnedHandle> {
            let name: Vec<u16> = format!("Local\\Warwin.Window.{token}.{command}").encode_utf16().chain([0]).collect();
            // Default DACL, no inheritance, initially unsignalled, auto-reset after one wait.
            let handle = unsafe { CreateEventW(null(), 0, 0, name.as_ptr()) };
            let error = unsafe { GetLastError() };
            if handle.is_null() {
                return Err(io::Error::from_raw_os_error(error as i32));
            }
            let handle = unsafe { OwnedHandle::from_raw_handle(handle) };
            if error == ERROR_ALREADY_EXISTS {
                return Err(io::Error::new(io::ErrorKind::AlreadyExists, "another launcher is handling the phone window"));
            }
            Ok(handle)
        }
        let [quit, restart, install, mcp, mcp_clients, headless, detach] = COMMANDS;
        Ok(Self([
            event(token, quit.1)?,
            event(token, restart.1)?,
            event(token, install.1)?,
            event(token, mcp.1)?,
            event(token, mcp_clients.1)?,
            event(token, headless.1)?,
            event(token, detach.1)?,
        ]))
    }

    pub fn take(&self) -> Option<char> {
        self.0.iter().zip(COMMANDS).find_map(|(event, (key, _))| {
            (unsafe { WaitForSingleObject(event.as_raw_handle(), 0) } == WAIT_OBJECT_0).then_some(key)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::CString;
    use windows_sys::Win32::System::Threading::{EVENT_MODIFY_STATE, OpenEventA, SetEvent};

    #[test]
    fn windows_sender_reaches_only_its_run_and_each_click_is_consumed_once() {
        let run = crate::vm_config::nonce().unwrap();
        let other = crate::vm_config::nonce().unwrap();
        let receiver = WindowActions::listen(&run).unwrap();
        let other_receiver = WindowActions::listen(&other).unwrap();
        for (command, key) in [
            ("install", 'i'),
            ("restart", 'r'),
            ("quit", 'q'),
            ("mcp", 'm'),
            ("mcp-clients", 'c'),
            ("headless", 'h'),
            ("detach", 'd'),
        ] {
            let name = CString::new(format!("Local\\Warwin.Window.{run}.{command}")).unwrap();
            let sender = unsafe { OpenEventA(EVENT_MODIFY_STATE, 0, name.as_ptr().cast()) };
            assert!(!sender.is_null());
            let sender = unsafe { OwnedHandle::from_raw_handle(sender) };
            assert_ne!(unsafe { SetEvent(sender.as_raw_handle()) }, 0);
            assert_eq!(other_receiver.take(), None);
            assert_eq!(receiver.take(), Some(key));
            assert_eq!(receiver.take(), None);
        }
    }
}
