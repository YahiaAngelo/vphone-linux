//! Local IPA picker, on a worker thread so the status stays live.

use std::path::PathBuf;
use std::sync::mpsc::{self, Receiver};
use std::thread;

use windows_sys::Win32::Foundation::HWND;
use windows_sys::Win32::System::Com::{COINIT_APARTMENTTHREADED, CoInitializeEx, CoUninitialize};
use windows_sys::Win32::UI::Controls::Dialogs::{
    CommDlgExtendedError, GetOpenFileNameW, OFN_ALLOWMULTISELECT, OFN_EXPLORER, OFN_FILEMUSTEXIST,
    OFN_NOCHANGEDIR, OFN_PATHMUSTEXIST, OPENFILENAMEW,
};

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

pub fn choose_install(owner: HWND) -> Receiver<Result<Vec<PathBuf>, String>> {
    let (tx, rx) = mpsc::channel();
    // HWND identifies a window across threads, but the raw pointer itself is not Send.
    let owner = owner as usize;
    thread::spawn(move || {
        let com = unsafe { CoInitializeEx(std::ptr::null(), COINIT_APARTMENTTHREADED as u32) };
        let result = pick_files(owner as HWND);
        if com >= 0 {
            unsafe { CoUninitialize() };
        }
        let _ = tx.send(result);
    });
    rx
}

fn pick_files(owner: HWND) -> Result<Vec<PathBuf>, String> {
    let title = wide("Install apps on the phone");
    let filter: Vec<u16> = "iOS apps (*.ipa)\0*.ipa\0\0".encode_utf16().collect();
    let mut buffer = vec![0u16; 65536];
    let mut ofn: OPENFILENAMEW = unsafe { std::mem::zeroed() };
    ofn.lStructSize = size_of::<OPENFILENAMEW>() as u32;
    ofn.hwndOwner = owner;
    ofn.lpstrFilter = filter.as_ptr();
    ofn.nFilterIndex = 1;
    ofn.lpstrFile = buffer.as_mut_ptr();
    ofn.nMaxFile = buffer.len() as u32;
    ofn.lpstrTitle = title.as_ptr();
    ofn.Flags = OFN_EXPLORER | OFN_ALLOWMULTISELECT | OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR;
    if unsafe { GetOpenFileNameW(&mut ofn) } != 0 {
        return Ok(parse(&buffer));
    }
    match unsafe { CommDlgExtendedError() } {
        0 => Ok(Vec::new()),
        code => Err(format!("Open dialog failed (CommDlgExtendedError: 0x{code:04X})")),
    }
}

/// One file: its full path. Several: the folder, then each name; NUL-separated, NUL-NUL ended.
fn parse(buffer: &[u16]) -> Vec<PathBuf> {
    let parts: Vec<String> = buffer
        .split(|&c| c == 0)
        .take_while(|part| !part.is_empty())
        .map(String::from_utf16_lossy)
        .collect();
    match parts.as_slice() {
        [] => Vec::new(),
        [one] => vec![PathBuf::from(one)],
        [folder, names @ ..] => names.iter().map(|name| PathBuf::from(folder).join(name)).collect(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_selection() {
        let one: Vec<u16> = "C:\\a\\b.ipa\0\0".encode_utf16().collect();
        assert_eq!(parse(&one), vec![PathBuf::from(r"C:\a\b.ipa")]);
        let two: Vec<u16> = "C:\\a\0b.ipa\0c.ipa\0\0".encode_utf16().collect();
        assert_eq!(parse(&two), vec![PathBuf::from(r"C:\a\b.ipa"), PathBuf::from(r"C:\a\c.ipa")]);
    }
}
