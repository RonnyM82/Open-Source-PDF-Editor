"""Record WHEN a person last used the mouse or keyboard. Times only, never keys.

Usage:  python idle_watch.py <state.json>

Writes ``{"last_human": epoch, "alive": epoch}`` twice a second until killed.
Input injected by ``winput`` carries ``MAGIC`` in ``dwExtraInfo`` and is not
counted, which is the whole reason this exists: Windows' own GetLastInputInfo
cannot tell our driver apart from the person sitting down at the desk.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from ctypes import wintypes as w

MAGIC = 0x50444654

_WH_KEYBOARD_LL = 13
_WH_MOUSE_LL = 14
_WM_MOUSEMOVE = 0x0200
_WM_TIMER = 0x0113


class _LastInput(ctypes.Structure):
    _fields_ = [("cbSize", w.UINT), ("dwTime", w.DWORD)]


class _MouseHook(ctypes.Structure):
    _fields_ = [
        ("pt", w.POINT),
        ("mouseData", w.DWORD),
        ("flags", w.DWORD),
        ("time", w.DWORD),
        ("extra", ctypes.c_size_t),
    ]


class _KeyHook(ctypes.Structure):
    _fields_ = [
        ("vk", w.DWORD),
        ("scan", w.DWORD),
        ("flags", w.DWORD),
        ("time", w.DWORD),
        ("extra", ctypes.c_size_t),
    ]


_PROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, w.WPARAM, w.LPARAM)


def main(state_path: str) -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetTickCount.restype = w.DWORD
    user32.CallNextHookEx.argtypes = [w.HHOOK, ctypes.c_int, w.WPARAM, w.LPARAM]
    user32.CallNextHookEx.restype = ctypes.c_ssize_t
    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _PROC, w.HINSTANCE, w.DWORD]
    user32.SetWindowsHookExW.restype = w.HHOOK

    # Start from what Windows knows, so a fresh watcher is not falsely "idle".
    info = _LastInput(ctypes.sizeof(_LastInput), 0)
    user32.GetLastInputInfo(ctypes.byref(info))
    age_ms = (kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
    last_human = time.time() - age_ms / 1000
    last_pos: tuple[int, int] | None = None

    def write() -> None:
        tmp = f"{state_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"last_human": last_human, "alive": time.time()}, fh)
        try:
            os.replace(tmp, state_path)
        except OSError:
            pass  # a reader had it open; the next tick writes it

    def on_mouse(code, wparam, lparam):
        nonlocal last_human, last_pos
        if code >= 0:
            event = ctypes.cast(lparam, ctypes.POINTER(_MouseHook)).contents
            pos = (event.pt.x, event.pt.y)
            # Windows sends zero-distance moves of its own when windows change.
            if event.extra != MAGIC and (wparam != _WM_MOUSEMOVE or pos != last_pos):
                last_human = time.time()
            last_pos = pos
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def on_key(code, wparam, lparam):
        nonlocal last_human
        if code >= 0:
            event = ctypes.cast(lparam, ctypes.POINTER(_KeyHook)).contents
            if event.extra != MAGIC:
                last_human = time.time()
        return user32.CallNextHookEx(None, code, wparam, lparam)

    mouse_proc, key_proc = _PROC(on_mouse), _PROC(on_key)  # kept alive by this frame
    if not user32.SetWindowsHookExW(_WH_MOUSE_LL, mouse_proc, None, 0):
        return 1
    if not user32.SetWindowsHookExW(_WH_KEYBOARD_LL, key_proc, None, 0):
        return 1
    user32.SetTimer(None, 0, 500, None)
    write()
    message = w.MSG()
    while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
        if message.message == _WM_TIMER:
            write()
        user32.DispatchMessageW(ctypes.byref(message))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: idle_watch.py <state.json>")
    sys.exit(main(sys.argv[1]))
