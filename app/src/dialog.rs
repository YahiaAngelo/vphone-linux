//! The Windows Open dialog for picking .ipa files, run on its own thread so that the status line
//! keeps updating while it is open.

use std::path::PathBuf;
use std::sync::mpsc::{self, Receiver};
use std::thread;

use windows_sys::Win32::System::Com::{COINIT_APARTMENTTHREADED, CoInitializeEx};
use windows_sys::Win32::UI::Controls::Dialogs::{
    GetOpenFileNameW, OFN_ALLOWMULTISELECT, OFN_EXPLORER, OFN_FILEMUSTEXIST, OFN_NOCHANGEDIR, OFN_PATHMUSTEXIST,
    OPENFILENAMEW,
};

pub const TITLE: &str = "Install apps on the phone";

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

/// Opens the dialog; the receiver gets the chosen files (empty when cancelled).
pub fn pick_ipas() -> Receiver<Vec<PathBuf>> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        unsafe { CoInitializeEx(std::ptr::null(), COINIT_APARTMENTTHREADED as u32) };
        let filter: Vec<u16> = "iOS apps (*.ipa)\0*.ipa\0All files (*.*)\0*.*\0\0".encode_utf16().collect();
        let title = wide(TITLE);
        let mut buffer = vec![0u16; 65536];
        let mut ofn: OPENFILENAMEW = unsafe { std::mem::zeroed() };
        ofn.lStructSize = size_of::<OPENFILENAMEW>() as u32;
        ofn.lpstrFilter = filter.as_ptr();
        ofn.nFilterIndex = 1;
        ofn.lpstrFile = buffer.as_mut_ptr();
        ofn.nMaxFile = buffer.len() as u32;
        ofn.lpstrTitle = title.as_ptr();
        ofn.Flags = OFN_EXPLORER | OFN_ALLOWMULTISELECT | OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR;
        let files = if unsafe { GetOpenFileNameW(&mut ofn) } != 0 { parse(&buffer) } else { Vec::new() };
        let _ = tx.send(files);
    });
    rx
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
