//! Compiles res/warwin.rc (icon, manifest, version) with llvm-windres (MSYS2 CLANG64) into a COFF
//! object linked into Warwin.exe. The .rc's WARWIN_* placeholders are filled in here.

use std::{env, fs, path::PathBuf, process::Command};

fn main() {
    let app = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
    let (rc, manifest, icon) = (app.join("res/warwin.rc"), app.join("res/warwin.manifest"), app.join("assets/warwin.ico"));
    for file in [&rc, &manifest, &icon] {
        println!("cargo:rerun-if-changed={}", file.display());
    }
    println!("cargo:rerun-if-env-changed=WINDRES");
    if env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }
    let version = env::var("CARGO_PKG_VERSION").unwrap();
    let mut parts: Vec<&str> = version.split(['.', '-']).take(3).collect();
    parts.resize(4, "0");
    let slashes = |p: &PathBuf| p.display().to_string().replace('\\', "/");
    let text = fs::read_to_string(&rc)
        .unwrap()
        .replace("WARWIN_ICON", &slashes(&icon))
        .replace("WARWIN_MANIFEST", &slashes(&manifest))
        .replace("WARWIN_VERSION_COMMAS", &parts.join(","))
        .replace("WARWIN_VERSION_STRING", &version);
    let out = PathBuf::from(env::var("OUT_DIR").unwrap());
    let generated = out.join("warwin.rc");
    fs::write(&generated, text).unwrap();
    let object = out.join("warwin-res.o");
    let windres = env::var("WINDRES").unwrap_or_else(|_| "llvm-windres".into());
    let status = Command::new(&windres)
        .args(["-O", "coff", "-i"])
        .arg(&generated)
        .arg("-o")
        .arg(&object)
        .status()
        .unwrap_or_else(|e| panic!("{windres}: {e} (put MSYS2 CLANG64's bin on PATH or set WINDRES)"));
    assert!(status.success(), "{windres} failed: {status}");
    println!("cargo:rustc-link-arg-bins={}", object.display());
}
