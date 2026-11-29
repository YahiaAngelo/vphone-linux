//! Run the Store in Warwin's terminal. Only a confirmed IPA path crosses back to the monitor.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::process::Command;

use crate::{layout::Layout, term::Console};

pub fn browse(console: &Console, layout: &Layout, app: &Path, run: &Path) -> io::Result<Option<PathBuf>> {
    let request = run.join(format!("store-install-{}.json", crate::vm_config::nonce()?));
    let downloads = app.join("downloads/apps");
    let mut command = Command::new(&layout.python);
    command.args(["-B", "-u", "-X", "utf8"])
        .arg(layout.tool("warwin-ipatool.py"))
        .args(["store", "--output-dir"]).arg(&downloads)
        .arg("--install-request").arg(&request)
        .current_dir(&layout.scripts);
    let status = console.run_interactive(&mut command)?;
    let data = match fs::read(&request) {
        Ok(data) => {
            fs::remove_file(request)?;
            Some(data)
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => None,
        Err(e) => return Err(e),
    };
    if !status.success() {
        return Err(io::Error::other("App Store closed without submitting an IPA"));
    }
    data.as_deref().map(|data| confirmed_ipa(&downloads, data)).transpose()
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
