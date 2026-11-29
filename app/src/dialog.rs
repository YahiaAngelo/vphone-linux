//! Installer source choice and local IPA picker, on a worker thread so the status stays live.

use std::path::PathBuf;
use std::sync::mpsc::{self, Receiver};
use std::thread;

use windows_sys::Win32::Foundation::HWND;
use windows_sys::Win32::System::Com::{COINIT_APARTMENTTHREADED, CoInitializeEx, CoUninitialize};
use windows_sys::Win32::UI::Controls::{
    TASKDIALOG_BUTTON, TASKDIALOGCONFIG, TDCBF_CANCEL_BUTTON, TDF_ALLOW_DIALOG_CANCELLATION,
    TDF_POSITION_RELATIVE_TO_WINDOW, TDF_USE_COMMAND_LINKS, TaskDialogIndirect,
};
use windows_sys::Win32::UI::Controls::Dialogs::{
    CommDlgExtendedError, GetOpenFileNameW, OFN_ALLOWMULTISELECT, OFN_EXPLORER, OFN_FILEMUSTEXIST,
    OFN_NOCHANGEDIR, OFN_PATHMUSTEXIST, OPENFILENAMEW,
};

pub const TITLE: &str = "Install apps on the phone";

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

pub enum Install {
    Local(Vec<PathBuf>),
    Store,
    Cancel,
}

pub fn choose_install(owner: HWND) -> Receiver<Result<Install, String>> {
    let (tx, rx) = mpsc::channel();
    // HWND identifies a window across threads, but the raw pointer itself is not Send.
    let owner = owner as usize;
    thread::spawn(move || {
        let com = unsafe { CoInitializeEx(std::ptr::null(), COINIT_APARTMENTTHREADED as u32) };
        let result = install_source(owner as HWND);
        if com >= 0 {
            unsafe { CoUninitialize() };
        }
        let _ = tx.send(result);
    });
    rx
}

fn install_source(owner: HWND) -> Result<Install, String> {
    let title = wide(TITLE);
    let local = wide("Choose local IPA files\nInstall apps from files on this PC.");
    let store = wide("Search the App Store with ipatool\nDownload apps you already own using your existing ipatool session.");
    let buttons = [
        TASKDIALOG_BUTTON { nButtonID: 100, pszButtonText: local.as_ptr() },
        TASKDIALOG_BUTTON { nButtonID: 101, pszButtonText: store.as_ptr() },
    ];
    let dialog = TASKDIALOGCONFIG {
        cbSize: size_of::<TASKDIALOGCONFIG>() as u32,
        hwndParent: owner,
        dwFlags: TDF_ALLOW_DIALOG_CANCELLATION | TDF_POSITION_RELATIVE_TO_WINDOW | TDF_USE_COMMAND_LINKS,
        dwCommonButtons: TDCBF_CANCEL_BUTTON,
        pszWindowTitle: title.as_ptr(),
        cButtons: buttons.len() as u32,
        pButtons: buttons.as_ptr(),
        nDefaultButton: 100,
        ..Default::default()
    };
    let mut chosen = 0;
    let result = unsafe { TaskDialogIndirect(&dialog, &mut chosen, std::ptr::null_mut(), std::ptr::null_mut()) };
    if result < 0 {
        return Err(format!("Install dialog failed (HRESULT 0x{result:08X})"));
    }
    match chosen {
        100 => pick_files(owner, &title),
        101 => Ok(Install::Store),
        _ => Ok(Install::Cancel),
    }
}

fn pick_files(owner: HWND, title: &[u16]) -> Result<Install, String> {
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
        return Ok(Install::Local(parse(&buffer)));
    }
    match unsafe { CommDlgExtendedError() } {
        0 => Ok(Install::Cancel),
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
