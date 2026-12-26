"""Real Windows mouse and keyboard input, with the safety rules built in.

Development only: never imported by the app and never packaged. General on
purpose: it knows nothing about PDF Editor, so the same calls drive Acrobat or
a browser.

Every event goes through ``Screen.guard()``, which stops the run (by raising
``StopRun``) when a person touches the computer, when the workstation locks, or
when the window in front does not belong to a program this run started. Nothing
here sends input without that check.

All coordinates are PHYSICAL screen pixels: the process is made per-monitor DPI
aware on import, so 200 % scaling needs no arithmetic from callers.
"""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from ctypes import wintypes as w
from pathlib import Path

from idle_watch import MAGIC
from PIL import Image, ImageGrab

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2

IDLE_SECONDS = 600.0
DEFAULT_IDLE_FILE = Path(tempfile.gettempdir()) / "pdf-editor-hands-on" / "idle.json"
_MUTEX_NAME = "Local\\PDFEditorHandsOnScreen"

Rect = tuple[int, int, int, int]  # left, top, right, bottom


class StopRun(BaseException):
    """The run must end now. A BaseException so no ``except Exception`` in a
    scenario can swallow it and carry on typing."""


class HumanReturned(StopRun):
    """Someone used the mouse or keyboard."""


class WrongWindow(StopRun):
    """The window in front is not one this run may type into."""


class ScreenLocked(StopRun):
    """The workstation is locked, or a secure desktop (UAC) is showing."""


# --- ctypes plumbing -------------------------------------------------------
class _MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", w.LONG),
        ("dy", w.LONG),
        ("mouseData", w.DWORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KeyInput(ctypes.Structure):
    _fields_ = [
        ("wVk", w.WORD),
        ("wScan", w.WORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [("mi", _MouseInput), ("ki", _KeyInput)]


class _Input(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", w.DWORD), ("u", _InputUnion)]


class _LastInput(ctypes.Structure):
    _fields_ = [("cbSize", w.UINT), ("dwTime", w.DWORD)]


_ENUM_PROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
user32.SendInput.argtypes = [w.UINT, ctypes.POINTER(_Input), ctypes.c_int]
user32.GetForegroundWindow.restype = w.HWND
user32.WindowFromPoint.argtypes = [w.POINT]
user32.WindowFromPoint.restype = w.HWND
user32.GetAncestor.argtypes = [w.HWND, w.UINT]
user32.GetAncestor.restype = w.HWND
user32.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
user32.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
user32.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
user32.EnumWindows.argtypes = [_ENUM_PROC, w.LPARAM]
user32.IsWindow.argtypes = [w.HWND]
user32.IsWindowVisible.argtypes = [w.HWND]
user32.IsHungAppWindow.argtypes = [w.HWND]
user32.IsZoomed.argtypes = [w.HWND]
user32.IsIconic.argtypes = [w.HWND]
user32.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
user32.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
user32.SetForegroundWindow.argtypes = [w.HWND]
user32.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
user32.SetWindowPos.argtypes = [
    w.HWND,
    w.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    w.UINT,
]
user32.SendMessageTimeoutW.argtypes = [
    w.HWND,
    w.UINT,
    w.WPARAM,
    w.LPARAM,
    w.UINT,
    w.UINT,
    ctypes.POINTER(ctypes.c_size_t),
]
user32.OpenInputDesktop.restype = w.HANDLE
user32.CloseDesktop.argtypes = [w.HANDLE]
user32.GetUserObjectInformationW.argtypes = [
    w.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    w.DWORD,
    ctypes.POINTER(w.DWORD),
]
user32.GetDpiForWindow.argtypes = [w.HWND]
user32.MapVirtualKeyW.argtypes = [w.UINT, w.UINT]
user32.VkKeyScanW.argtypes = [w.WCHAR]
user32.VkKeyScanW.restype = ctypes.c_short
kernel32.CreateMutexW.restype = w.HANDLE
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, w.BOOL, w.LPCWSTR]
kernel32.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
kernel32.ReleaseMutex.argtypes = [w.HANDLE]
kernel32.CloseHandle.argtypes = [w.HANDLE]
kernel32.GetTickCount.restype = w.DWORD
kernel32.OpenProcess.restype = w.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    w.HANDLE,
    w.DWORD,
    w.LPWSTR,
    ctypes.POINTER(w.DWORD),
]

_KEYEVENTF_EXTENDED, _KEYEVENTF_UP, _KEYEVENTF_UNICODE = 0x1, 0x2, 0x4
_MOUSE_MOVE = 0x0001 | 0x8000 | 0x4000  # move | absolute | whole virtual desktop
_BUTTONS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}
_WHEEL = 0x0800

VK = {
    "ctrl": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
    "enter": 0x0D,
    "esc": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "plus": 0xBB,
    "minus": 0xBD,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}
_EXTENDED = {0x5B, 0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28}


# --- windows ---------------------------------------------------------------
def window_pid(hwnd: int) -> int:
    pid = w.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def window_title(hwnd: int) -> str:
    buffer = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buffer, 512)
    return buffer.value


def window_class(hwnd: int) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buffer, 256)
    return buffer.value


def window_rect(hwnd: int) -> Rect:
    rect = w.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def process_name(pid: int) -> str:
    """The exe name of a process ('' when Windows will not say)."""
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return ""
    try:
        size = w.DWORD(1024)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return Path(buffer.value).name.lower()
    finally:
        kernel32.CloseHandle(handle)


def find_windows(
    pid: int | None = None, title: str | None = None, cls: str | None = None
) -> list[int]:
    """Visible top-level windows, front first. ``title`` is a substring."""
    found: list[int] = []

    def visit(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            if (
                (pid is None or window_pid(hwnd) == pid)
                and (title is None or title.lower() in window_title(hwnd).lower())
                and (cls is None or cls == window_class(hwnd))
            ):
                found.append(hwnd)
        return True

    user32.EnumWindows(_ENUM_PROC(visit), 0)
    return found


def describe_window(hwnd: int | None) -> str:
    if not hwnd:
        return "no window"
    pid = window_pid(hwnd)
    # The title is left out: it may belong to the owner's own work.
    return f"{process_name(pid) or '?'} (pid {pid}, class {window_class(hwnd)})"


def response_ms(hwnd: int, timeout_ms: int = 2000) -> float | None:
    """How long a window takes to answer a harmless message; None = it did not."""
    answer = ctypes.c_size_t()
    start = time.perf_counter()
    ok = user32.SendMessageTimeoutW(hwnd, 0, 0, 0, 0x0002, timeout_ms, ctypes.byref(answer))
    return (time.perf_counter() - start) * 1000 if ok else None


def screenshot(region: Rect | None = None) -> Image.Image:
    """The screen, or ``region`` of it, in physical pixels."""
    return ImageGrab.grab(bbox=region, all_screens=True).convert("RGB")


def desktop_name() -> str:
    """'Default' normally; anything else (or '') means locked or a UAC prompt."""
    handle = user32.OpenInputDesktop(0, False, 0x0001)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(256)
        needed = w.DWORD()
        user32.GetUserObjectInformationW(handle, 2, buffer, 512, ctypes.byref(needed))
        return buffer.value
    finally:
        user32.CloseDesktop(handle)


def wait_until(check: Callable, timeout: float = 10.0, every: float = 0.1):
    """Poll ``check`` until it returns something truthy; the last value if not."""
    end = time.monotonic() + timeout
    while True:
        value = check()
        if value or time.monotonic() > end:
            return value
        time.sleep(every)


# --- is anybody there? -----------------------------------------------------
class IdleWatch:
    """Reads (and if need be starts) the watcher that knows person from driver."""

    def __init__(self, path: Path = DEFAULT_IDLE_FILE) -> None:
        self.path = Path(path).resolve()
        self._started: subprocess.Popen | None = None
        if self._read() is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            script = Path(__file__).with_name("idle_watch.py")
            # Left running on purpose: the next run needs its history.
            self._started = subprocess.Popen(
                [sys.executable, str(script), str(self.path)],
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
            )
            wait_until(lambda: self._read() is not None, 10)

    def _read(self) -> dict | None:
        """The current record, or None when there is no live watcher."""
        for _ in range(5):
            try:
                state = json.loads(self.path.read_text(encoding="utf-8"))
                return state if time.time() - state["alive"] < 5 else None
            except (OSError, ValueError, KeyError):
                time.sleep(0.02)  # being replaced as we read
        return None

    def last_human(self) -> float:
        """When a person last did something. No live watcher counts as NOW."""
        state = self._read()
        return time.time() if state is None else float(state["last_human"])

    def idle_seconds(self) -> float:
        return time.time() - self.last_human()


class Screen:
    """Exclusive use of the mouse, keyboard and display for one run."""

    def __init__(self, idle: IdleWatch, *, log: Callable[[str], None] = print) -> None:
        self.idle = idle
        self.log = log
        self.allowed_pids: set[int] = set()
        self.programs: list = []  # everything started in this run, to be closed
        # (process name, window class) of system windows a scenario expects,
        # such as the picker Windows shows after a snap. Empty = none.
        self.allowed_shell: set[tuple[str, str]] = set()
        self._held_keys: list[int] = []
        self._held_buttons: list[str] = []
        self._mutex = None
        self._human_at_start = 0.0
        self._last_sent: int | None = None
        self._pos = (0, 0)

    # -- taking and giving back the screen ---------------------------------
    @contextmanager
    def session(self) -> Iterator[Screen]:
        """Hold the screen. Refuses unless nobody has been here for a while."""
        idle = self.idle.idle_seconds()
        if idle < IDLE_SECONDS:
            raise HumanReturned(f"the computer was used {idle:.0f} s ago (need {IDLE_SECONDS:.0f})")
        self._mutex = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        if kernel32.WaitForSingleObject(self._mutex, 0) not in (0, 0x80):
            kernel32.CloseHandle(self._mutex)
            self._mutex = None
            raise StopRun("another hands-on run is using the screen")
        self._human_at_start = self.idle.last_human()
        self._last_sent = None
        kernel32.SetThreadExecutionState(0x80000003)  # keep the display on
        try:
            yield self
        finally:
            self.release_everything()
            self.close_programs()
            kernel32.SetThreadExecutionState(0x80000000)
            kernel32.ReleaseMutex(self._mutex)
            kernel32.CloseHandle(self._mutex)
            self._mutex = None

    def close_programs(self) -> None:
        """End whatever this run started and is still going, by process id.

        They are listed the moment they start: a run that is stopped while a
        program is still opening would otherwise leave it behind.
        """
        while self.programs:
            self.programs.pop().kill()

    def allow(self, pid: int) -> None:
        self.allowed_pids.add(pid)

    def is_ours(self, hwnd: int | None) -> bool:
        """A window of a program we started, or a dialog such a window owns."""
        if not hwnd:
            return False
        root = user32.GetAncestor(hwnd, 2) or hwnd
        owner = user32.GetAncestor(hwnd, 3) or root
        if {window_pid(root), window_pid(owner)} & self.allowed_pids:
            return True
        name = process_name(window_pid(root))
        return (name, window_class(root)) in self.allowed_shell

    def check_human(self) -> None:
        if self._mutex is None:
            raise StopRun("input was attempted without holding the screen")
        if self.idle.last_human() > self._human_at_start + 0.001:
            raise HumanReturned("someone is using the mouse or keyboard")
        # Second opinion that needs no hook: input newer than our own last event.
        if self._last_sent is not None:
            info = _LastInput(ctypes.sizeof(_LastInput), 0)
            user32.GetLastInputInfo(ctypes.byref(info))
            late = ctypes.c_int32(info.dwTime - self._last_sent).value
            if late > 60:
                time.sleep(1.1)  # let the watcher write what it saw
                if self.idle.last_human() > self._human_at_start + 0.001:
                    raise HumanReturned("someone is using the mouse or keyboard")
                self.log(f"  note: Windows reported input {late} ms after ours; nobody moved")
                self._last_sent = info.dwTime
        if desktop_name() != "Default":
            raise ScreenLocked("the workstation is locked or showing a secure prompt")

    def guard(self, point: tuple[int, int] | None = None) -> None:
        """Everything that must hold before an event is sent."""
        self.check_human()
        front = user32.GetForegroundWindow()
        if not self.is_ours(front):
            # A window closing leaves nothing in front for a moment.
            front = wait_until(
                lambda: next((h for h in [user32.GetForegroundWindow()] if self.is_ours(h)), None),
                2.0,
            )
        if not self.is_ours(front):
            raise WrongWindow(f"in front: {describe_window(user32.GetForegroundWindow())}")
        if point is not None:
            under = user32.WindowFromPoint(w.POINT(*point))
            if not self.is_ours(under):
                raise WrongWindow(f"under the pointer: {describe_window(under)}")

    # -- sending -----------------------------------------------------------
    def _send(self, *events: _Input) -> None:
        array = (_Input * len(events))(*events)
        sent = user32.SendInput(len(events), array, ctypes.sizeof(_Input))
        self._last_sent = kernel32.GetTickCount()
        if sent != len(events):
            raise ScreenLocked("Windows refused the input (locked, or an elevated window)")

    @staticmethod
    def _mouse_event(flags: int, x: int = 0, y: int = 0, data: int = 0) -> _Input:
        return _Input(0, _InputUnion(mi=_MouseInput(x, y, data & 0xFFFFFFFF, flags, 0, MAGIC)))

    @staticmethod
    def _key_event(vk: int, scan: int, flags: int) -> _Input:
        return _Input(1, _InputUnion(ki=_KeyInput(vk, scan, flags, 0, MAGIC)))

    def _move_raw(self, x: int, y: int) -> None:
        left, top = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        width, height = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        if not (left <= x < left + width and top <= y < top + height):
            # Windows would quietly use the nearest edge: a click somewhere else.
            raise ValueError(f"the point ({x}, {y}) is not on the screen")
        # Aim for the middle of the pixel so rounding cannot land on a neighbour.
        ax = int(((x - left) * 65536 + 32768) / width)
        ay = int(((y - top) * 65536 + 32768) / height)
        self._send(self._mouse_event(_MOUSE_MOVE, ax, ay))
        self._pos = (x, y)

    def move(self, x: float, y: float, steps: int = 6, *, check_point: bool = True) -> None:
        """Glide to a point. Hover effects and drags need the moves in between."""
        x, y = round(x), round(y)
        self.guard()
        point = w.POINT()
        user32.GetCursorPos(ctypes.byref(point))
        for i in range(1, steps + 1):
            if i % 5 == 0:
                self.check_human()
            self._move_raw(
                round(point.x + (x - point.x) * i / steps),
                round(point.y + (y - point.y) * i / steps),
            )
            time.sleep(0.012)
        if check_point:
            self.guard((x, y))

    def button(self, which: str, down: bool) -> None:
        flags = _BUTTONS[which][0 if down else 1]
        if down:
            self.guard(self._pos)
            self._held_buttons.append(which)
        self._send(self._mouse_event(flags))
        if not down and which in self._held_buttons:
            self._held_buttons.remove(which)

    def click(self, x: float, y: float, which: str = "left", count: int = 1) -> None:
        self.move(x, y)
        time.sleep(0.05)
        for i in range(count):
            if i:
                time.sleep(0.06)
            self.button(which, True)
            time.sleep(0.03)
            self.button(which, False)
        time.sleep(0.12)

    def double_click(self, x: float, y: float) -> None:
        self.click(x, y, count=2)

    def right_click(self, x: float, y: float) -> None:
        self.click(x, y, which="right")

    def drag(
        self, start: tuple[float, float], end: tuple[float, float], steps: int = 25, **kwargs
    ) -> None:
        """Press at ``start``, move in small steps, release at ``end``."""
        self.drag_path([start, end], steps, **kwargs)

    def drag_path(
        self,
        points: list[tuple[float, float]],
        steps: int = 25,
        *,
        settle: float = 0.1,
        midway: Callable[[], None] | None = None,
    ) -> None:
        """Press at the first point, visit the rest in order, release at the last.

        ``midway`` runs with the button still down, halfway along each leg.
        """
        self.move(*points[0])
        time.sleep(settle)
        self.button("left", True)
        try:
            time.sleep(settle)
            for start, end in zip(points, points[1:], strict=False):
                for i in range(1, steps + 1):
                    self.check_human()
                    self._move_raw(
                        round(start[0] + (end[0] - start[0]) * i / steps),
                        round(start[1] + (end[1] - start[1]) * i / steps),
                    )
                    time.sleep(0.015)
                    if midway is not None and i == steps // 2:
                        midway()
            time.sleep(settle)
        finally:
            self.button("left", False)
        time.sleep(0.15)

    def wheel(self, notches: int) -> None:
        """Turn the wheel over the current point; positive is away from you."""
        self.guard(self._pos)
        for _ in range(abs(notches)):
            self._send(self._mouse_event(_WHEEL, data=120 if notches > 0 else -120))
            time.sleep(0.05)

    def _key(self, vk: int, down: bool) -> None:
        flags = (_KEYEVENTF_EXTENDED if vk in _EXTENDED else 0) | (0 if down else _KEYEVENTF_UP)
        if down:
            self._held_keys.append(vk)
        self._send(self._key_event(vk, user32.MapVirtualKeyW(vk, 0), flags))
        if not down and vk in self._held_keys:
            self._held_keys.remove(vk)

    def hold(self, key: str) -> None:
        """Hold a key down (for Ctrl+drag). ``let_go`` it, or the session does."""
        self.guard()
        self._key(self._vk(key), True)

    def let_go(self, key: str) -> None:
        self._key(self._vk(key), False)

    @staticmethod
    def _vk(name: str) -> int:
        if name in VK:
            return VK[name]
        if len(name) == 1:
            code = user32.VkKeyScanW(name)
            if code != -1:
                return code & 0xFF
        raise ValueError(f"unknown key {name!r}")

    def press(self, combo: str, times: int = 1) -> None:
        """Press a key or a combination, e.g. ``"enter"`` or ``"ctrl+shift+s"``."""
        keys = [self._vk(part) for part in combo.lower().split("+")]
        for _ in range(times):
            self.guard()
            try:
                for vk in keys:
                    self._key(vk, True)
                    time.sleep(0.01)
            finally:
                for vk in reversed(keys):
                    if vk in self._held_keys:
                        self._key(vk, False)
            time.sleep(0.06)

    def type(self, text: str, delay: float = 0.012) -> None:
        """Type any unicode text (macrons, dashes, symbols). ``\\n`` is Enter."""
        for char in text:
            self.guard()
            if char == "\n":
                self.press("enter")
                continue
            units = char.encode("utf-16-le")
            for i in range(0, len(units), 2):
                code = int.from_bytes(units[i : i + 2], "little")
                self._send(
                    self._key_event(0, code, _KEYEVENTF_UNICODE),
                    self._key_event(0, code, _KEYEVENTF_UNICODE | _KEYEVENTF_UP),
                )
            time.sleep(delay)
        time.sleep(0.1)

    def release_everything(self) -> None:
        """Let go of whatever we hold. Safe in any state, sends nothing if none."""
        for button in list(self._held_buttons):
            try:
                self.button(button, False)
            except StopRun:
                pass
        for vk in reversed(list(self._held_keys)):
            try:
                self._key(vk, False)
            except StopRun:
                pass
        self._held_buttons.clear()
        self._held_keys.clear()

    # -- bringing a window to the front ------------------------------------
    def focus(self, hwnd: int) -> None:
        """Bring one of our windows to the front.

        Windows refuses SetForegroundWindow from a background program, so the
        fallback raises the window (allowed) and clicks its own title bar.
        """
        if window_pid(hwnd) not in self.allowed_pids:
            raise WrongWindow(f"asked to focus {describe_window(hwnd)}")
        self.check_human()
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)
        if user32.GetForegroundWindow() == hwnd:
            return
        user32.SetForegroundWindow(hwnd)
        if wait_until(lambda: user32.GetForegroundWindow() == hwnd, 1.0):
            return
        no_move_size = 0x0001 | 0x0002 | 0x0010
        user32.SetWindowPos(hwnd, w.HWND(-1), 0, 0, 0, 0, no_move_size)
        user32.SetWindowPos(hwnd, w.HWND(-2), 0, 0, 0, 0, no_move_size)
        time.sleep(0.2)
        left, top, right, _bottom = window_rect(hwnd)
        point = (left + (right - left) // 2, top + round(14 * user32.GetDpiForWindow(hwnd) / 96))
        if not self.is_ours(user32.WindowFromPoint(w.POINT(*point))):
            raise WrongWindow("our window could not be brought to the front")
        self._move_raw(*point)
        self._send(self._mouse_event(_BUTTONS["left"][0]), self._mouse_event(_BUTTONS["left"][1]))
        if not wait_until(lambda: user32.GetForegroundWindow() == hwnd, 2.0):
            raise WrongWindow(f"in front: {describe_window(user32.GetForegroundWindow())}")
