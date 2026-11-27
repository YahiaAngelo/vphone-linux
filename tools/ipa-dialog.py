#!/usr/bin/env python3
"""Answer Warwin's Open dialog using window messages, without mouse or keyboard input."""
import argparse
import ctypes
from ctypes import wintypes
from pathlib import Path
import time

TITLE = "Install apps on the phone"
FILE_NAME = 1148  # cmb13
OPEN = 1  # IDOK
WM_SETTEXT = 0x000C
WM_GETTEXT = 0x000D
BM_CLICK = 0x00F5
SMTO_ABORTIFHUNG = 0x0002

user32 = ctypes.WinDLL("user32", use_last_error=True)


def bind(name, result, *args):
    function = getattr(user32, name)
    function.restype = result
    function.argtypes = args
    return function


HWND = wintypes.HWND
find = bind("FindWindowExW", HWND, HWND, HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)
item = bind("GetDlgItem", HWND, HWND, ctypes.c_int)
owner = bind("GetWindowThreadProcessId", wintypes.DWORD, HWND, ctypes.POINTER(wintypes.DWORD))
visible = bind("IsWindowVisible", wintypes.BOOL, HWND)
enabled = bind("IsWindowEnabled", wintypes.BOOL, HWND)
exists = bind("IsWindow", wintypes.BOOL, HWND)
foreground = bind("GetForegroundWindow", HWND)
get_window = bind("GetWindow", HWND, HWND, wintypes.UINT)
get_title = bind("GetWindowTextW", ctypes.c_int, HWND, wintypes.LPWSTR, ctypes.c_int)
send_timeout = bind("SendMessageTimeoutW", wintypes.LPARAM, HWND, wintypes.UINT, wintypes.WPARAM,
                    wintypes.LPARAM, wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t))


def send(window, message, wparam=0, lparam=0):
    result = ctypes.c_size_t()
    if not send_timeout(window, message, wparam, lparam, SMTO_ABORTIFHUNG, 5000, ctypes.byref(result)):
        raise OSError(f"message 0x{message:04X} to window {window:#x} failed (Win32 error {ctypes.get_last_error()})")
    return result.value


def controls(pid):
    dialog = None
    while dialog := find(None, dialog, "#32770", TITLE):
        window_pid = wintypes.DWORD()
        owner(dialog, ctypes.byref(window_pid))
        if not visible(dialog) or (pid is not None and window_pid.value != pid):
            continue
        combo_ex = item(dialog, FILE_NAME)
        combo = find(combo_ex, None, "ComboBox", None) if combo_ex else None
        edit = find(combo, None, "Edit", None) if combo else None
        button = item(dialog, OPEN)
        if edit and button and enabled(button):
            yield dialog, edit, button


def choose(path, pid):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        matches = list(controls(pid))
        if len(matches) > 1:
            raise RuntimeError("multiple Open dialogs match; specify the Warwin PID")
        if matches:
            dialog, edit, button = matches[0]
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("no ready Warwin Open dialog")

    parent = get_window(dialog, 4)  # GW_OWNER
    title = ctypes.create_unicode_buffer(256)
    if parent:
        get_title(parent, title, len(title))
    print(f"dialog {dialog:#x}: visible, foreground={foreground() == dialog}, owner={title.value!r}", flush=True)

    text = ctypes.create_unicode_buffer(str(path))
    if not send(edit, WM_SETTEXT, lparam=ctypes.addressof(text)):
        raise RuntimeError("Open dialog did not accept File name text")
    actual = ctypes.create_unicode_buffer(len(text))
    send(edit, WM_GETTEXT, len(actual), ctypes.addressof(actual))
    if actual.value != text.value:
        raise RuntimeError(f"Open dialog File name mismatch: {actual.value!r}")
    send(button, BM_CLICK)
    deadline = time.monotonic() + 5
    while exists(dialog) and time.monotonic() < deadline:
        time.sleep(0.1)
    if exists(dialog):
        raise RuntimeError("Open dialog did not close after the Open button click")
    print(f"dialog {dialog:#x}: clicked Open with {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ipa", type=Path)
    parser.add_argument("--pid", type=int, help="restrict the chooser to this Warwin process")
    args = parser.parse_args()
    try:
        choose(args.ipa.resolve(strict=True), args.pid)
    except (OSError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
