//! The ipatool wizard owns its console. Warwin receives only an explicitly confirmed IPA path.

use std::fs;
use std::io;
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command};

use windows_sys::Win32::System::Threading::CREATE_NEW_CONSOLE;

use crate::layout::Layout;

pub enum Event {
    Install(PathBuf),
    Closed,
}

pub struct Store {
    child: Child,
    request: PathBuf,
    downloads: PathBuf,
}

impl Store {
    pub fn open(layout: &Layout, app: &Path, run: &Path) -> io::Result<Self> {
        let request = run.join(format!("store-install-{}.json", crate::vm_config::nonce()?));
        let downloads = app.join("downloads/apps");
        let child = Command::new(&layout.python)
            .args(["-B", "-u"])
            .arg(layout.tool("warwin-ipatool.py"))
            .args(["store", "--output-dir"])
            .arg(&downloads)
            .arg("--install-request").arg(&request)
            .env("PYTHONUTF8", "1")
            .current_dir(&layout.scripts)
            .creation_flags(CREATE_NEW_CONSOLE)
            .spawn()?;
        Ok(Self { child, request, downloads })
    }

    pub fn poll(&mut self) -> io::Result<Option<Event>> {
        // Reap the console process, but check its request even if it has just exited.
        let closed = self.child.try_wait()?.is_some();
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
