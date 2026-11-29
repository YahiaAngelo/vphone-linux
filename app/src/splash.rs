//! A one-shot ASCII wordmark before the terminal opens. Fade the composed window, not the console.

use std::ptr::{null, null_mut};
use std::thread;
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, RECT, SIZE, WPARAM};
use windows_sys::Win32::Graphics::Gdi::{
    BeginPaint, CreateSolidBrush, DEFAULT_GUI_FONT, DeleteObject, EndPaint, FillRect, GetStockObject,
    GetTextExtentPoint32W, HDC, PAINTSTRUCT, SYSTEM_FIXED_FONT, SelectObject, SetBkMode,
    SetTextColor, TRANSPARENT, TextOutW, UpdateWindow,
};
use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetClientRect, IsWindow,
    LWA_ALPHA, MSG, PM_REMOVE, PeekMessageW, RegisterClassW, SPI_GETCLIENTAREAANIMATION,
    SPI_GETWORKAREA, SW_SHOWNOACTIVATE, SetLayeredWindowAttributes, ShowWindow, SystemParametersInfoW,
    UnregisterClassW, WM_ERASEBKGND, WM_PAINT, WNDCLASSW, WS_EX_LAYERED, WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_POPUP,
};

const WIDTH: i32 = 520;
const HEIGHT: i32 = 194;
const FADE_MS: f32 = 170.0;
const DURATION_MS: f32 = 620.0;

const fn rgb(r: u32, g: u32, b: u32) -> u32 { r | (g << 8) | (b << 16) }

fn wide(text: &str, buf: &mut [u16]) -> i32 {
    text.encode_utf16().zip(buf.iter_mut()).map(|(c, out)| { *out = c; }).count() as i32
}

unsafe fn fill(dc: HDC, rect: &RECT, color: u32) {
    unsafe {
        let brush = CreateSolidBrush(color);
        if !brush.is_null() {
            FillRect(dc, rect, brush);
            DeleteObject(brush);
        }
    }
}

unsafe fn centered(dc: HDC, width: i32, y: i32, text: &str, color: u32, fixed_width: Option<i32>) {
    let mut buf = [0; 96];
    let len = wide(text, &mut buf);
    let mut size = SIZE { cx: 0, cy: 0 };
    unsafe {
        GetTextExtentPoint32W(dc, buf.as_ptr(), len, &mut size);
        SetTextColor(dc, color);
        TextOutW(dc, (width - fixed_width.unwrap_or(size.cx)) / 2, y, buf.as_ptr(), len);
    }
}

unsafe extern "system" fn paint(hwnd: HWND, message: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match message {
        WM_ERASEBKGND => 1, // WM_PAINT fills the entire surface.
        WM_PAINT => unsafe {
            let mut ps: PAINTSTRUCT = std::mem::zeroed();
            let dc = BeginPaint(hwnd, &mut ps);
            if !dc.is_null() {
                let mut rect: RECT = std::mem::zeroed();
                GetClientRect(hwnd, &mut rect);
                fill(dc, &rect, rgb(19, 27, 47));
                let accent = RECT { left: 0, top: 0, right: rect.right, bottom: 3 };
                fill(dc, &accent, rgb(112, 165, 255));
                let original = SelectObject(dc, GetStockObject(SYSTEM_FIXED_FONT));
                SetBkMode(dc, TRANSPARENT as i32);
                let mut size = SIZE { cx: 0, cy: 0 };
                let sample: [u16; 1] = [b'X' as u16];
                GetTextExtentPoint32W(dc, sample.as_ptr(), 1, &mut size);
                let width = crate::ui::LOGO.iter().map(|line| line.len()).max().unwrap_or(0) as i32 * size.cx;
                let row_height = size.cy.max(15);
                let colors = [(218, 233, 255), (186, 213, 255), (154, 194, 255), (126, 175, 255), (94, 151, 255)];
                for (i, (line, (r, g, b))) in crate::ui::LOGO.iter().zip(colors).enumerate() {
                    centered(dc, rect.right, 38 + i as i32 * row_height, line, rgb(r, g, b), Some(width));
                }
                SelectObject(dc, GetStockObject(DEFAULT_GUI_FONT));
                centered(dc, rect.right, 48 + 5 * row_height, "VIRTUAL IPHONE FOR WINDOWS", rgb(154, 173, 206), None);
                if !original.is_null() { SelectObject(dc, original); }
            }
            EndPaint(hwnd, &ps);
            0
        },
        _ => unsafe { DefWindowProcW(hwnd, message, wparam, lparam) },
    }
}

pub fn show() {
    unsafe {
        let mut motion: i32 = 1;
        if SystemParametersInfoW(SPI_GETCLIENTAREAANIMATION, 0, (&mut motion as *mut i32).cast(), 0) != 0 && motion == 0 {
            return;
        }
        let mut area: RECT = std::mem::zeroed();
        if SystemParametersInfoW(SPI_GETWORKAREA, 0, (&mut area as *mut RECT).cast(), 0) == 0 {
            return;
        }
        let mut title = [0; 32];
        wide("Warwin startup", &mut title);
        let instance = GetModuleHandleW(null());
        let class = WNDCLASSW { lpfnWndProc: Some(paint), hInstance: instance, lpszClassName: title.as_ptr(), ..std::mem::zeroed() };
        if RegisterClassW(&class) == 0 { return; }
        let x = area.left + (area.right - area.left - WIDTH).max(0) / 2;
        let y = area.top + (area.bottom - area.top - HEIGHT).max(0) / 2;
        let hwnd = CreateWindowExW(
            WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_TOPMOST,
            title.as_ptr(), title.as_ptr(), WS_POPUP, x, y, WIDTH, HEIGHT, null_mut(), null_mut(), instance, null());
        if !hwnd.is_null() {
            if SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA) != 0 {
                ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                UpdateWindow(hwnd);
                let start = Instant::now();
                let mut msg: MSG = std::mem::zeroed();
                loop {
                    while PeekMessageW(&mut msg, hwnd, 0, 0, PM_REMOVE) != 0 { DispatchMessageW(&msg); }
                    let ms = start.elapsed().as_secs_f32() * 1000.0;
                    if ms >= DURATION_MS || IsWindow(hwnd) == 0 { break; }
                    let t = (ms.min(DURATION_MS - ms) / FADE_MS).clamp(0.0, 1.0);
                    let alpha = (255.0 * t * t * (3.0 - 2.0 * t)).round() as u8;
                    if SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA) == 0 { break; }
                    thread::sleep(Duration::from_millis(16));
                }
            }
            DestroyWindow(hwnd);
        }
        UnregisterClassW(title.as_ptr(), instance);
    }
}
