//! The ipatool wizard owns its console. Warwin receives only an explicitly confirmed IPA path.

use std::fs;
use std::io;
use std::os::windows::ffi::OsStrExt;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::path::{Path, PathBuf};
use std::ptr::null;

use windows_sys::Win32::Foundation::{WAIT_OBJECT_0, WAIT_TIMEOUT};
use windows_sys::Win32::System::Threading::{
    CREATE_NEW_CONSOLE, CreateProcessW, PROCESS_INFORMATION, STARTUPINFOW, WaitForSingleObject,
};

use crate::layout::Layout;

fn wide(path: &Path) -> Vec<u16> {
    path.as_os_str().encode_wide().chain([0]).collect()
}

fn launch_console(exe: &Path, command: &mut [u16], cwd: &Path) -> io::Result<OwnedHandle> {
    let exe = wide(exe);
    let cwd = wide(cwd);
    let startup = STARTUPINFOW { cb: size_of::<STARTUPINFOW>() as u32, ..Default::default() };
    let mut process = PROCESS_INFORMATION::default();
    // Rust's Command inherits the Rio stdio handles even with CREATE_NEW_CONSOLE.
    // Let Windows assign all three handles to the new console instead.
    let started = unsafe {
        CreateProcessW(exe.as_ptr(), command.as_mut_ptr(), null(), null(), 0, CREATE_NEW_CONSOLE,
            null(), cwd.as_ptr(), &startup, &mut process)
    };
    if started == 0 {
        return Err(io::Error::last_os_error());
    }
    drop(unsafe { OwnedHandle::from_raw_handle(process.hThread) });
    Ok(unsafe { OwnedHandle::from_raw_handle(process.hProcess) })
}

pub enum Event {
    Install(PathBuf),
    Closed,
}

pub struct Store {
    child: OwnedHandle,
    request: PathBuf,
    downloads: PathBuf,
}

impl Store {
    pub fn open(layout: &Layout, app: &Path, run: &Path) -> io::Result<Self> {
        let request = run.join(format!("store-install-{}.json", crate::vm_config::nonce()?));
        let downloads = app.join("downloads/apps");
        let script = layout.tool("warwin-ipatool.py");
        let mut command = Vec::new();
        // Every quoted argument is a filesystem path with a final component, so no path
        // contains a quote or ends with a backslash.
        for (flag, path) in [
            ("", layout.python.as_path()),
            (" -B -u -X utf8 ", script.as_path()),
            (" store --output-dir ", downloads.as_path()),
            (" --install-request ", request.as_path()),
        ] {
            command.extend(flag.encode_utf16());
            command.push(b'"' as u16);
            command.extend(path.as_os_str().encode_wide());
            command.push(b'"' as u16);
        }
        command.push(0);
        let child = launch_console(&layout.python, &mut command, &layout.scripts)?;
        Ok(Self { child, request, downloads })
    }

    pub fn poll(&mut self) -> io::Result<Option<Event>> {
        // Read the request even if the console process has already exited.
        let closed = match unsafe { WaitForSingleObject(self.child.as_raw_handle(), 0) } {
            WAIT_OBJECT_0 => true,
            WAIT_TIMEOUT => false,
            _ => return Err(io::Error::last_os_error()),
        };
        match fs::read(&self.request) {
            Ok(data) => {
                fs::remove_file(&self.request)?;
                Ok(Some(Event::Install(confirmed_ipa(&self.downloads, &data)?)))
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(closed.then_some(Event::Closed)),
            Err(error) => Err(error),
        }
    }
}

fn confirmed_ipa(downloads: &Path, data: &[u8]) -> io::Result<PathBuf> {
    let ipa: PathBuf = serde_json::from_slice(data).map_err(io::Error::other)?;
    if ipa.is_absolute() && ipa.extension().is_some_and(|ext| ext.eq_ignore_ascii_case("ipa")) {
        let path = ipa.canonicalize()?;
        if path.parent() == Some(downloads.canonicalize()?.as_path()) && path.is_file() {
            return Ok(ipa);
        }
    }
    Err(io::Error::new(io::ErrorKind::InvalidData, "ipatool did not submit a downloaded IPA for this run"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_new_console_has_its_own_terminal_streams() {
        use windows_sys::Win32::System::Threading::GetExitCodeProcess;

        let system = PathBuf::from(std::env::var_os("SystemRoot").unwrap());
        let exe = system.join("System32/WindowsPowerShell/v1.0/powershell.exe");
        let mut command: Vec<u16> = std::iter::once(b'"' as u16)
            .chain(exe.as_os_str().encode_wide())
            .chain("\" -NoProfile -NonInteractive -Command \"if ([Console]::IsInputRedirected -or [Console]::IsOutputRedirected -or [Console]::IsErrorRedirected) { exit 1 }\"".encode_utf16())
            .chain([0]).collect();
        let child = launch_console(&exe, &mut command, exe.parent().unwrap()).unwrap();
        let handle = child.as_raw_handle();
        assert_eq!(unsafe { WaitForSingleObject(handle, 5_000) }, WAIT_OBJECT_0);
        let mut exit = 1;
        assert_ne!(unsafe { GetExitCodeProcess(handle, &mut exit) }, 0);
        assert_eq!(exit, 0, "the wizard must get its own stdin, stdout, and stderr");
    }

    #[test]
    fn store_handoff_refuses_an_ipa_outside_its_downloads() {
        let root = std::env::temp_dir().join(format!("warwin-store-{}", crate::vm_config::nonce().unwrap()));
        let downloads = root.join("apps");
        let owned = downloads.join("com.example.app.ipa");
        let outside = root.join("other.ipa");
        fs::create_dir_all(&downloads).unwrap();
        fs::write(&owned, b"test IPA").unwrap();
        fs::write(&outside, b"test IPA").unwrap();
        let yes = confirmed_ipa(&downloads, &serde_json::to_vec(&owned).unwrap());
        let no = confirmed_ipa(&downloads, &serde_json::to_vec(&outside).unwrap());
        fs::remove_dir_all(root).unwrap();
        assert_eq!(yes.unwrap(), owned);
        assert_eq!(no.unwrap_err().kind(), io::ErrorKind::InvalidData);
    }
}
