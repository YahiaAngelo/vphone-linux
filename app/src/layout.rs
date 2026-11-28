//! Where Python and the Warwin scripts are: the packaged `runtime\` beside Warwin.exe, else a
//! developer checkout (`WARWIN_DEV`, or found by walking up from the exe).

use std::env;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

pub struct Layout {
    /// `<exe dir>\runtime` in the packaged app.
    pub runtime: Option<PathBuf>,
    pub python: PathBuf,
    /// The checkout, or `runtime\warwin`: holds `setup\` and `tools\`.
    pub scripts: PathBuf,
}

/// Runtime locations, following tools/warwin_paths.py's packaged and developer layout.
#[derive(Clone)]
pub struct Paths {
    pub python_version: String,
    pub qemu: PathBuf,
    /// Where QEMU's DLLs are (runtime\qemu, or CLANG64's bin in a checkout).
    pub dlls: PathBuf,
    pub phones: PathBuf,
    pub app: PathBuf,
    /// Where phone creation downloads Apple's firmware (Warwin\downloads, dev\firmware).
    pub downloads: PathBuf,
}

fn checkout(dir: &Path) -> Option<PathBuf> {
    [dir.to_path_buf(), dir.join("warwin")].into_iter().find(|d| d.join("setup/warwin.py").is_file())
}

/// Whether to boot and drive phones through the Python launcher and supervisor instead of the
/// native ones: WARWIN_PYTHON=1 (or WARWIN_NATIVE=0).
pub fn python_fallback() -> bool {
    env::var_os("WARWIN_PYTHON").is_some_and(|value| value == "1")
        || env::var_os("WARWIN_NATIVE").is_some_and(|value| value == "0")
}

fn dev_python(scripts: &Path) -> Option<PathBuf> {
    let toolchain = scripts.parent()?.join("toolchain");
    let pinned = toolchain.join("python-3.14.10/python.exe");
    if pinned.is_file() {
        return Some(pinned);
    }
    let mut found: Vec<PathBuf> = std::fs::read_dir(&toolchain)
        .ok()?
        .flatten()
        .map(|e| e.path().join("python.exe"))
        .filter(|p| p.is_file() && p.parent().and_then(|d| d.file_name()).is_some_and(|n| n.to_string_lossy().starts_with("python-3")))
        .collect();
    found.sort();
    found.pop()
}

impl Layout {
    pub fn find() -> Result<Layout, String> {
        let exe = env::current_exe().map_err(|e| format!("cannot locate Warwin.exe: {e}"))?;
        let exe_dir = exe.parent().ok_or("Warwin.exe has no folder")?.to_path_buf();
        let runtime = exe_dir.join("runtime");
        if runtime.join("qemu").is_dir() {
            return Ok(Layout {
                python: runtime.join("python/python.exe"),
                scripts: runtime.join("warwin"),
                runtime: Some(runtime),
            });
        }
        let scripts = env::var_os("WARWIN_DEV")
            .and_then(|d| checkout(Path::new(&d)))
            .or_else(|| exe_dir.ancestors().find_map(checkout))
            .ok_or_else(|| format!("no runtime folder at {} and no Warwin checkout above it", runtime.display()))?;
        let python = dev_python(&scripts)
            .unwrap_or_else(|| scripts.join("../toolchain/python-3.14.10/python.exe"));
        Ok(Layout { runtime: None, python, scripts })
    }

    pub fn setup(&self) -> PathBuf {
        self.scripts.join("setup/warwin.py")
    }

    pub fn tool(&self, name: &str) -> PathBuf {
        self.scripts.join("tools").join(name)
    }

    /// `python -B -u SCRIPT ...` with UTF-8 output, no console input, run from the scripts folder.
    pub fn python(&self, script: &Path) -> Command {
        let mut command = Command::new(&self.python);
        command
            .arg("-B")
            .arg("-u")
            .arg(script)
            .current_dir(&self.scripts)
            .env("PYTHONIOENCODING", "utf-8")
            .env("PYTHONUTF8", "1")
            .stdin(Stdio::null());
        command
    }

    pub fn paths(&self) -> Result<Paths, String> {
        if !python_fallback() {
            let (app, downloads, qemu_dir, dlls, phones) = if let Some(runtime) = &self.runtime {
                let app = runtime.parent().ok_or("runtime folder has no parent")?.to_path_buf();
                let qemu = runtime.join("qemu");
                (app.clone(), app.join("downloads"), qemu.clone(), qemu, app.join("phones"))
            } else {
                let workspace = self.scripts.parent().ok_or("developer checkout has no workspace")?;
                let app = workspace.parent().ok_or("developer workspace has no parent")?.join("Warwin");
                let phones = app.join("phones");
                (app, workspace.join("firmware"), workspace.join("build/qemu-pvg"),
                    workspace.join("toolchain/msys64/clang64/bin"),
                    if phones.is_dir() { phones } else { workspace.join("vms") })
            };
            let selected = |key, fallback| env::var_os(key).filter(|s| !s.is_empty())
                .map_or(fallback, |value| self.scripts.join(value));
            return Ok(Paths {
                python_version: String::new(),
                qemu: selected("WARWIN_QEMU", qemu_dir.join("qemu-system-aarch64.exe")),
                dlls,
                phones: selected("WARWIN_PHONES", phones),
                app,
                downloads,
            });
        }
        const QUERY: &str = "import sys; sys.path.insert(0, sys.argv[1]); import warwin_paths as p; \
            print(sys.version.split()[0]); print(p.QEMU); print(p.DLL_DIR); print(p.phones()); print(p.APP); \
            print(p.DOWNLOADS)";
        let output = Command::new(&self.python)
            .args(["-B", "-c", QUERY])
            .arg(self.scripts.join("tools"))
            .current_dir(&self.scripts)
            .stdin(Stdio::null())
            .output()
            .map_err(|e| format!("{}: {e}", self.python.display()))?;
        let text = String::from_utf8_lossy(&output.stdout);
        let lines: Vec<&str> = text.lines().map(str::trim).collect();
        match (output.status.success(), lines.as_slice()) {
            (true, [version, qemu, dlls, phones, app, downloads, ..]) => Ok(Paths {
                python_version: version.to_string(),
                qemu: qemu.into(),
                dlls: dlls.into(),
                phones: phones.into(),
                app: app.into(),
                downloads: downloads.into(),
            }),
            _ => Err(format!(
                "tools/warwin_paths.py failed: {}",
                String::from_utf8_lossy(&output.stderr).lines().last().unwrap_or("no output")
            )),
        }
    }
}
