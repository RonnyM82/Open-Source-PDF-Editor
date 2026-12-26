"""Launch programs, and find things inside PDF Editor's window.

``Program`` is general (any exe). ``PdfEditor`` adds what is specific to the
app: menus, toolbar buttons, the native file dialogs it raises, and the
arithmetic from a point on the PDF page to a pixel on the screen.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import threading
import time
import zipfile
from collections.abc import Callable
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pymupdf
import uia
import winput
from winput import Screen, find_windows, screenshot, user32, wait_until, window_rect, window_title


class NotFound(AssertionError):
    """Something the scenario needs is not on the screen."""


class Program:
    """A program this run started, and therefore may type into and close."""

    def __init__(
        self, screen: Screen, command: list[str], env: dict[str, str] | None = None
    ) -> None:
        self.screen = screen
        self.process = subprocess.Popen(command, env=env)
        self.pid = self.process.pid
        screen.programs.append(self)
        screen.allow(self.pid)
        self.hwnd = 0

    @property
    def running(self) -> bool:
        return self.process.poll() is None

    def windows(self) -> list[int]:
        """Every visible window of this program, front first."""
        return find_windows(pid=self.pid)

    def wait_window(self, title: str | None = None, timeout: float = 30.0) -> int:
        hwnd = wait_until(lambda: next(iter(find_windows(pid=self.pid, title=title)), 0), timeout)
        if not hwnd:
            raise NotFound(f"no window titled {title!r} within {timeout:.0f} s")
        return hwnd

    def wait_no_window(self, title: str, timeout: float = 10.0) -> bool:
        return bool(
            wait_until(lambda: not find_windows(pid=self.pid, title=title) or None, timeout)
        )

    def find(self, name: str | None = None, **kwargs) -> uia.Element:
        """A control in any of this program's windows; raises if it is absent."""
        timeout = kwargs.pop("timeout", 8.0)
        end = time.monotonic() + timeout
        while True:
            element = uia.find(self.windows(), name, timeout=0, **kwargs)
            if element is not None:
                return element
            if time.monotonic() > end:
                raise NotFound(f"no control {name!r} {kwargs}")
            time.sleep(0.15)

    def click(self, name: str | None = None, **kwargs) -> uia.Element:
        element = self.find(name, **kwargs)
        if not wait_until(lambda: element.enabled, 3.0):
            raise NotFound(f"{name!r} is greyed out")
        self.screen.click(*element.centre)
        return element

    def kill(self) -> None:
        """End this program only (never by name)."""
        if self.running:
            self.process.kill()
            self.process.wait(10)


@dataclass(frozen=True)
class PageMap:
    """Where the PDF page sits on the screen. Page points are UNROTATED."""

    left: float
    top: float
    zoom: float  # physical pixels per point
    matrix: tuple[float, ...]  # unrotated page -> page as viewed
    size: tuple[float, float]  # as viewed, points

    def to_screen(self, x: float, y: float) -> tuple[float, float]:
        point = pymupdf.Point(x, y) * pymupdf.Matrix(*self.matrix)
        return self.left + point.x * self.zoom, self.top + point.y * self.zoom

    def rect(self) -> winput.Rect:
        return (
            round(self.left),
            round(self.top),
            round(self.left + self.size[0] * self.zoom),
            round(self.top + self.size[1] * self.zoom),
        )


def extract_portable(zip_path: Path, into: Path) -> Path:
    """Unpack the portable build (or copy one already unpacked); returns the exe."""
    into.mkdir(parents=True, exist_ok=False)
    if zip_path.is_dir():
        shutil.copytree(zip_path, into / "pdf-editor", ignore=shutil.ignore_patterns("data"))
    else:
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(into)
    exe = into / "pdf-editor" / "pdf-editor.exe"
    if not exe.exists() or not (exe.parent / "pdf-editor.portable").exists():
        raise SystemExit(f"{zip_path} is not a portable build of PDF Editor")
    return exe


class PdfEditor(Program):
    """The packaged app, opened on copies of files in a folder of its own."""

    def __init__(
        self,
        screen: Screen,
        exe: Path,
        files: list[Path],
        home: Path,
        *,
        fresh: bool = True,
        size: tuple[float, float] = (0.86, 0.9),
    ) -> None:
        self.exe = exe
        self.data = exe.parent / "data"
        if fresh and self.data.exists():
            shutil.rmtree(self.data)
        log = self.log_text()
        self._log_offset = len(log)
        # Windows' file dialogs want the usual folders to exist in a profile.
        for name in ("Desktop", "Documents", "Downloads"):
            (home / name).mkdir(parents=True, exist_ok=True)
        env = dict(
            os.environ,
            PDF_EDITOR_NO_SINGLE_INSTANCE="1",
            PDF_EDITOR_NO_UPDATE_CHECK="1",
            USERPROFILE=str(home),  # its icon cache then stays out of the owner's
        )
        super().__init__(screen, [str(exe), *map(str, files)], env)
        self.hwnd = self.wait_window("PDF Editor", 60)
        if files:
            self.wait_window(files[-1].name, 30)
        area = w.RECT()
        user32.SystemParametersInfoW(0x0030, 0, winput.ctypes.byref(area), 0)
        width, height = area.right - area.left, area.bottom - area.top
        cx, cy = round(width * size[0]), round(height * size[1])
        user32.SetWindowPos(
            self.hwnd,
            None,
            area.left + (width - cx) // 2,
            area.top + (height - cy) // 2,
            cx,
            cy,
            0x0004 | 0x0010,
        )
        time.sleep(1.0)
        screen.focus(self.hwnd)

    # -- log ---------------------------------------------------------------
    @property
    def log_path(self) -> Path:
        return self.data / "diagnostics.log"

    def log_text(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def log_problems(self) -> list[str]:
        """Lines of THIS launch's log that mean something went wrong."""
        bad = ("unresponsive", "exception", "qt warning", "qt critical", "fatal")
        # "Interface not registered": Windows' own print window raises it inside
        # itself and carries on, but Python's fault handler still writes it down.
        harmless = "Windows fatal exception: code 0x80040155"
        lines = self.log_text()[self._log_offset :].splitlines()
        return [line for line in lines if line != harmless and any(b in line.lower() for b in bad)]

    # -- chrome ------------------------------------------------------------
    @property
    def title(self) -> str:
        return window_title(self.hwnd)

    @property
    def dirty(self) -> bool:
        return self.title.endswith("*")

    def menu(self, *path: str) -> None:
        """Open a menu with the mouse and click down it: ``menu("File", "Save")``."""
        self.screen.focus(self.hwnd)
        bar = uia.find(self.hwnd, path[0], type="MenuItem", exact=True)
        if bar is None:
            raise NotFound(f"no menu {path[0]!r}")
        self.screen.click(*bar.centre)
        x, y = bar.centre
        for depth, step in enumerate(path[1:]):
            item = self.popup_item(step)
            if not item.enabled:
                raise NotFound(f"menu item {step!r} is greyed out")
            # Down and then across (across and then down into a side menu): the
            # straight line crosses the next title, which opens ITS menu instead.
            left, _top, right, _bottom = item.rect
            if depth == 0:
                self.screen.move(min(max(x, left + 8), right - 8), item.centre[1])
            else:
                self.screen.move(item.centre[0], y)
            self.screen.click(*item.centre)
            x, y = item.centre

    def popup_item(self, name: str, timeout: float = 5.0) -> uia.Element:
        """An entry of whichever menu is open (menu bar, right-click, dropdown)."""
        end = time.monotonic() + timeout
        while True:
            for hwnd in self.windows():
                if hwnd == self.hwnd or window_title(hwnd).startswith("PDF Editor —"):
                    continue
                for item in uia.window(hwnd).find_all("MenuItem"):
                    if item.visible and item.name.split("\t")[0].startswith(name):
                        return item
            if time.monotonic() > end:
                raise NotFound(f"no open menu has {name!r}")
            time.sleep(0.1)

    def context(self, x: float, y: float, *path: str) -> None:
        """Right-click a screen point and choose from the menu."""
        self.screen.right_click(x, y)
        for step in path:
            self.screen.click(*self.popup_item(step).centre)

    def tool(self, name: str) -> uia.Element:
        """A toolbar button by its name or its tooltip.

        Buttons that do not fit sit behind the bar's ">>" button, which is
        clicked open just as a person would have to.
        """
        end = time.monotonic() + 5
        tried: list[str] = []
        while True:
            controls = uia.window(self.hwnd).find_all()
            for element in controls:
                if element.cls == "QToolButton" and (
                    element.name == name or element.help.startswith(name)
                ):
                    if element.visible:
                        return element
            overflow = [
                e
                for e in controls
                if e.cls == "QToolBarExtension" and e.visible and e.id not in tried
            ]
            if overflow:
                # One at a time: an opened bar lies over its neighbours.
                if tried:
                    self.park()
                    time.sleep(1.2)
                tried.append(overflow[0].id)
                self.screen.click(*overflow[0].centre)
                time.sleep(0.6)
            elif time.monotonic() > end:
                raise NotFound(f"no toolbar button {name!r}")
            else:
                time.sleep(0.15)

    def edit_mode(self, on: bool = True) -> None:
        """Ctrl+E, and confirm the status bar says so."""
        want = "Editing" if on else "Markup"
        if uia.find(self.hwnd, want, type="Text", exact=True, timeout=0.3):
            return
        self.screen.press("ctrl+e")
        if not uia.find(self.hwnd, want, type="Text", exact=True, timeout=5):
            raise NotFound(f"the status bar does not say {want!r}")

    def message(self) -> str:
        """What an open message box says ('' when there is none)."""
        for hwnd in self.windows():
            box = uia.window(hwnd)
            if box.cls == "QMessageBox":
                return " ".join(t.name for t in box.find_all("Text") if t.name).strip()
        return ""

    # -- native file dialogs -------------------------------------------------
    def file_dialog(self, title: str, path: Path, timeout: float = 20.0) -> None:
        """Type a full path into Windows' open/save dialog and press Enter."""
        hwnd = self.wait_window(title, timeout)
        type_into_file_dialog(self.screen, hwnd, path)
        if not self.wait_no_window(title, 15):
            raise NotFound(f"the {title!r} dialog did not close")
        time.sleep(0.4)

    def open_file(self, path: Path) -> None:
        self.screen.focus(self.hwnd)
        self.screen.press("ctrl+o")
        self.file_dialog("Open PDF", path)
        if not wait_until(lambda: path.name in self.title, 20):
            raise NotFound(f"{path.name} did not open")
        time.sleep(0.6)

    def save(self) -> None:
        """Ctrl+S, and wait for the title's unsaved star to go."""
        self.screen.focus(self.hwnd)
        self.screen.press("ctrl+s")
        if not wait_until(lambda: not self.dirty, 20):
            raise NotFound("still marked unsaved after Ctrl+S")
        time.sleep(0.3)

    # -- the page ------------------------------------------------------------
    def canvas(self) -> uia.Element:
        element = uia.find(self.hwnd, cls="PageCanvas", timeout=10)
        if element is None:
            raise NotFound("the page area")
        return element

    def page(self, pdf: Path | pymupdf.Document, index: int = 0) -> PageMap:
        """Fit the page in the window and measure where it landed.

        The page's edges are read off the SCREEN and must agree with the page's
        own proportions, so a wrong guess fails here and not as a stray click.
        """
        self.screen.press("ctrl+0")
        self.park()
        time.sleep(0.6)
        left, top, right, bottom = self.canvas().rect
        doc = pdf if isinstance(pdf, pymupdf.Document) else pymupdf.open(pdf)
        page = doc[index]
        width, height = page.rect.width, page.rect.height
        matrix = tuple(page.rotation_matrix)
        if doc is not pdf:
            doc.close()
        found = None
        for _ in range(5):  # a page still being drawn has no edges yet
            image = screenshot((left, top, right, bottom))
            found = page_edges(np.asarray(image), width / height)
            if found is not None:
                break
            time.sleep(0.4)
        if found is None:
            raise NotFound("the page's edges on the screen")
        x0, y0, x1, y1 = found
        zoom = ((x1 - x0) / width + (y1 - y0) / height) / 2
        return PageMap(left + x0, top + y0, zoom, matrix, (width, height))

    def park(self) -> None:
        """Rest the pointer on the status bar, so nothing on the page is lit up."""
        left, _top, right, bottom = window_rect(self.hwnd)
        self.screen.move((left + right) // 2, bottom - 40)

    def shot(self) -> winput.Image.Image:
        return screenshot(window_rect(self.hwnd))

    # -- closing -------------------------------------------------------------
    def close(self, discard: bool = False) -> int | None:
        """Alt+F4 like a person would; returns the exit code (None = still up)."""
        self.screen.focus(self.hwnd)
        self.screen.press("alt+f4")
        if discard:
            self.click("Discard", type="Button", timeout=5)
        wait_until(lambda: not self.running or None, 20)
        return self.process.poll()


def page_edges(image: np.ndarray, ratio: float) -> tuple[int, int, int, int] | None:
    """The white page against the flat backdrop: (x0, y0, x1, y1) in the image.

    The backdrop is whatever colour fills most of the outer border. A row or
    column belongs to the page when most of its middle is not that colour.
    """
    height, width = image.shape[:2]
    pad = 6  # the frame round the page area
    border = np.concatenate(
        [
            image[pad, pad:-pad],
            image[-pad - 1, pad:-pad],
            image[pad:-pad, pad],
            image[pad:-pad, -pad - 1],
        ]
    )
    colours, counts = np.unique(border.reshape(-1, 3), axis=0, return_counts=True)
    white = np.array([255, 255, 255])
    best = [c for _n, c in sorted(zip(counts, map(tuple, colours), strict=True), reverse=True)]
    backdrop = next((np.array(c) for c in best if np.abs(np.array(c) - white).sum() > 24), None)
    if backdrop is None:
        return None
    # More than half, not all of it: dark text can match a dark backdrop.
    page = np.abs(image.astype(int) - backdrop).sum(axis=2) > 24
    columns = np.flatnonzero(page[height // 4 : height * 3 // 4, pad:-pad].mean(axis=0) > 0.5)
    centre = slice(width // 2 - width // 20, width // 2 + width // 20)
    rows = np.flatnonzero(page[pad - 2 : -pad + 2, centre].mean(axis=1) > 0.5)
    if not len(columns) or not len(rows):
        return None
    x0, x1 = int(columns[0]) + pad, int(columns[-1]) + pad + 1
    y0, y1 = int(rows[0]) + pad - 2, int(rows[-1]) + pad - 1
    if abs((x1 - x0) / (y1 - y0) / ratio - 1) > 0.01:
        return None
    return x0, y0, x1, y1


def type_into_file_dialog(screen: Screen, hwnd: int, path: Path) -> None:
    """Any program's standard Windows file dialog: name the file, press Enter."""
    if not wait_until(lambda: user32.GetForegroundWindow() == hwnd, 5):
        screen.focus(hwnd)
    time.sleep(0.6)  # it moves the focus into the name box a moment after it shows
    screen.press("alt+n")
    for delay in (0.012, 0.03, 0.06):  # the box's suggestions can swallow a letter
        screen.press("ctrl+a")
        screen.type(str(path), delay=delay)
        box = uia.focused()
        if wait_until(lambda box=box: box.value == str(path), 2):
            screen.press("enter")
            return
    raise NotFound(f"the file name box holds {box.value!r}")


PDF_PRINTER = "Microsoft Print to PDF"


def default_printer() -> str:
    """The person's default printer, so a run can show it left it alone."""
    size = w.DWORD(512)
    name = ctypes.create_unicode_buffer(size.value)
    ctypes.WinDLL("winspool.drv").GetDefaultPrinterW(name, ctypes.byref(size))
    return name.value


def restore_default_printer(usual: str) -> bool:
    """Make ``usual`` the default again. True when it had been changed.

    Windows can be set to make the last printer used the default one.
    """
    if default_printer() == usual:
        return False
    ctypes.WinDLL("winspool.drv").SetDefaultPrinterW(usual)
    return True


def print_to_pdf(program: Program, out: Path, picture: Callable | None = None) -> None:
    """Drive the Windows 11 print window once a program has raised it.

    It belongs to Explorer, not to the program, and starts on the DEFAULT
    PRINTER, which is usually a real one. Print is pressed only after the box
    has been read back as Microsoft Print to PDF; otherwise the window is
    cancelled and the run stops.
    """
    screen = program.screen
    usual = default_printer()
    frame = "ApplicationFrameWindow"

    def ours() -> int | None:
        # The program must be the one that is waiting behind the window.
        waiting = {
            winput.window_pid(user32.GetWindow(h, 4)) for h in find_windows(cls="ProxyModalWindow")
        }
        shown = find_windows(title=" - Print", cls=frame)
        return shown[0] if shown and program.pid in waiting else None

    if not wait_until(ours, 15):
        raise NotFound("the Windows print window")
    hwnd = ours()
    allowed = screen.allowed_shell
    screen.allowed_shell = allowed | {
        (winput.process_name(winput.window_pid(hwnd)), frame),
        ("printdialog.exe", "Xaml_WindowedPopupClass"),  # its drop-down lists
    }

    def chosen() -> list[str]:
        box = uia.find(hwnd, "Printer", type="ComboBox", id="printerSelector", timeout=5)
        return [e.name for e in box.find_all("ListItem")] if box else []

    try:
        if not wait_until(chosen, 10):
            raise NotFound("the list of printers")
        time.sleep(0.8)
        box = uia.find(hwnd, "Printer", type="ComboBox", id="printerSelector")
        screen.click(*box.centre)
        time.sleep(0.8)
        item = uia.find(hwnd, PDF_PRINTER, type="ListItem", exact=True, timeout=5)
        if item is None:
            raise NotFound(f"{PDF_PRINTER} in the list")
        screen.click(*item.centre)
        time.sleep(1.5)
        if picture:
            picture(screenshot(window_rect(hwnd)))
        if chosen() != [PDF_PRINTER]:
            raise winput.StopRun(f"the print window is set to {chosen()}, not to a PDF")
        screen.click(*uia.find(hwnd, "Print", type="Button", id="PrintButton").centre)
        title = "Save Print Output As"
        if not wait_until(lambda: find_windows(title=title), 20):
            raise NotFound(f"the {title!r} window")
        save = find_windows(title=title)[0]
        screen.allowed_shell |= {
            (winput.process_name(winput.window_pid(save)), winput.window_class(save))
        }
        type_into_file_dialog(screen, save, out)
        # The file is there at once but grows until the last page is in it.
        if not wait_until(lambda: _is_complete_pdf(out), 60):
            raise NotFound(f"{out.name} was not printed")
    except BaseException:
        if ours() and user32.GetForegroundWindow() == hwnd:
            screen.press("esc", times=2)
        raise
    finally:
        screen.allowed_shell = allowed
        wait_until(lambda: restore_default_printer(usual), 2)


def _is_complete_pdf(path: Path) -> bool:
    try:
        return b"%%EOF" in path.read_bytes()[-1024:]
    except OSError:
        return False


class FreezeWatch:
    """Asks a window for a sign of life all the time, from a thread of its own."""

    def __init__(self, hwnd: int) -> None:
        self.hwnd = hwnd
        self.worst_ms = 0.0
        self.samples = 0
        self.hung = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            if user32.IsHungAppWindow(self.hwnd):
                self.hung += 1
            answer = winput.response_ms(self.hwnd)
            if answer is None:
                self.hung += 1
                answer = 2000.0
            self.worst_ms = max(self.worst_ms, answer)
            self.samples += 1
            time.sleep(0.05)

    def __enter__(self) -> FreezeWatch:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._thread.join(5)
