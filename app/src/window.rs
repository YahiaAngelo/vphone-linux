//! The window Warwin runs in (Rio's, or the console's) gets Warwin's icon, so the taskbar button
//! shows it while Warwin is open. The title comes from the console title (term.rs, OSC 0).

use std::thread;
use std::time::{Duration, Instant};

use windows_sys::Win32::Foundation::{CloseHandle, HWND, INVALID_HANDLE_VALUE, LPARAM};
use windows_sys::Win32::System::Console::GetConsoleWindow;
use windows_sys::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW, TH32CS_SNAPPROCESS,
};
use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
use windows_sys::Win32::System::Threading::GetCurrentProcessId;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    EnumWindows, FindWindowExW, GetWindow, GetWindowThreadProcessId, GW_OWNER, ICON_BIG, ICON_SMALL,
    IMAGE_ICON, IsWindowVisible, LR_DEFAULTCOLOR, LoadImageW, SendMessageW, WM_SETICON,
};

/// The title of Warwin's window (the console title; Rio shows it).
pub const TITLE: &str = "Warwin for Windows";

fn parent_pid() -> Option<u32> {
    let me = unsafe { GetCurrentProcessId() };
    let snapshot = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) };
    if snapshot == INVALID_HANDLE_VALUE {
        return None;
    }
    let mut entry: PROCESSENTRY32W = unsafe { std::mem::zeroed() };
    entry.dwSize = size_of::<PROCESSENTRY32W>() as u32;
    let mut parent = None;
    let mut more = unsafe { Process32FirstW(snapshot, &mut entry) } != 0;
    while more {
        if entry.th32ProcessID == me {
            parent = Some(entry.th32ParentProcessID);
            break;
        }
        more = unsafe { Process32NextW(snapshot, &mut entry) } != 0;
    }
    unsafe { CloseHandle(snapshot) };
    parent
}

/// The visible top-level (unowned) windows of process `pid`.
fn windows_of(pid: u32) -> Vec<HWND> {
    unsafe extern "system" fn each(hwnd: HWND, data: LPARAM) -> i32 {
        let (pid, found) = unsafe { &mut *(data as *mut (u32, Vec<HWND>)) };
        let mut owner = 0;
        unsafe { GetWindowThreadProcessId(hwnd, &mut owner) };
        if owner == *pid && unsafe { IsWindowVisible(hwnd) } != 0 && unsafe { GetWindow(hwnd, GW_OWNER) }.is_null() {
            found.push(hwnd);
        }
        1
    }
    let mut data = (pid, Vec::new());
    unsafe { EnumWindows(Some(each), &mut data as *mut _ as LPARAM) };
    data.1
}

pub(crate) fn phone_window(pid: u32) -> HWND {
    // The QEMU process can also own auxiliary windows. Prefer the named phone window.
    let mut title = [0; TITLE.len() + 1];
    for (slot, unit) in title.iter_mut().zip(TITLE.encode_utf16()) {
        *slot = unit;
    }
    let mut window = std::ptr::null_mut();
    loop {
        window = unsafe { FindWindowExW(std::ptr::null_mut(), window, std::ptr::null(), title.as_ptr()) };
        if window.is_null() {
            return window;
        }
        let mut owner = 0;
        unsafe { GetWindowThreadProcessId(window, &mut owner) };
        if owner == pid && unsafe { IsWindowVisible(window) } != 0 {
            return window;
        }
    }
}

fn set_icon(hwnd: HWND) {
    let module = unsafe { GetModuleHandleW(std::ptr::null()) };
    // Resource 1 of res/warwin.rc; the big icon is what the taskbar and Alt+Tab show.
    for (kind, size) in [(ICON_BIG, 64), (ICON_SMALL, 16)] {
        let icon = unsafe { LoadImageW(module, 1 as _, IMAGE_ICON, size, size, LR_DEFAULTCOLOR) };
        if !icon.is_null() {
            unsafe { SendMessageW(hwnd, WM_SETICON, kind as usize, icon as LPARAM) };
        }
    }
}

/// The visible terminal that owns Warwin's dialogs. In ConPTY, GetConsoleWindow returns a
/// hidden console window; resolve the visible, titled Rio window in the parent process instead.
pub fn dialog_owner(in_rio: bool) -> HWND {
    if !in_rio {
        return unsafe { GetConsoleWindow() };
    }
    let Some(rio) = parent_pid() else { return std::ptr::null_mut() };
    let mut title = [0; TITLE.len() + 1];
    for (slot, unit) in title.iter_mut().zip(TITLE.encode_utf16()) {
        *slot = unit;
    }
    let mut candidate = std::ptr::null_mut();
    loop {
        candidate = unsafe { FindWindowExW(std::ptr::null_mut(), candidate, std::ptr::null(), title.as_ptr()) };
        if candidate.is_null() {
            return candidate;
        }
        let mut pid = 0;
        unsafe { GetWindowThreadProcessId(candidate, &mut pid) };
        if pid == rio && unsafe { IsWindowVisible(candidate) } != 0 && unsafe { GetWindow(candidate, GW_OWNER) }.is_null() {
            return candidate;
        }
    }
}

/// Gives Warwin's icon to the window it runs in: Rio's (its parent process's window, once Rio
/// shows it), else the console window.
pub fn brand(in_rio: bool) {
    if !in_rio {
        let console = unsafe { GetConsoleWindow() };
        if !console.is_null() {
            set_icon(console);
        }
        return;
    }
    let Some(rio) = parent_pid() else { return };
    thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(15);
        while Instant::now() < deadline {
            let windows = windows_of(rio);
            if !windows.is_empty() {
                windows.into_iter().for_each(set_icon);
                return;
            }
            thread::sleep(Duration::from_millis(200));
        }
    });
}
