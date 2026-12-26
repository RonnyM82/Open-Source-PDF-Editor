"""Open the filled sample forms in Adobe Acrobat, look, and change a number there.

    python acrobat.py <output folder> [--idle-file ...] [--look]

Needs the screen, so it keeps to the rules in winput.py (ten minutes without a
person first). It refuses to run while anyone else's Acrobat is open, signs in
to nothing, accepts nothing and changes no setting: anything in the way is
photographed and reported as "not checked" (exit 3). ``--look`` only opens the
tax form and takes a picture.

A dozen seconds after it opens, Acrobat asks to be made the default PDF program.
That is the person's question to answer, so each page gets an Acrobat of its own,
opened on that page and closed again before the question comes.

It takes a picture of every page. Then it types a new amount into the loan form
in Acrobat, saves that copy from Acrobat, and compares every value in it with
the same change made by our own engine.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

import fill_forms
import numpy as np
import pymupdf
from app import NotFound, Program, type_into_file_dialog
from checks import Report
from fill_forms import values
from winput import (
    DEFAULT_IDLE_FILE,
    IdleWatch,
    Screen,
    StopRun,
    find_windows,
    process_name,
    screenshot,
    user32,
    wait_until,
    window_class,
    window_pid,
    window_rect,
    window_title,
)

from pdfcore.document import PdfDocument

EXE = Path(r"C:\Program Files\Adobe\Acrobat DC\Acrobat\Acrobat.exe")
AMOUNT = "98765.43"  # typed into the first amount of the assets table
AMOUNT_PAGE = 2


class InTheWay(Exception):
    """Acrobat is showing something that only the person may answer."""


def acrobat_windows() -> list[int]:
    return [h for h in find_windows() if process_name(window_pid(h)).lower() == "acrobat.exe"]


class Acrobat(Program):
    def __init__(self, screen: Screen, path: Path, page: int = 0) -> None:
        super().__init__(screen, [str(EXE), "/n", "/A", f"page={page + 1}", str(path)])
        self.path = path

    def windows(self) -> list[int]:
        # Acrobat hands its window to a second process of its own. None was
        # running before, so every one of them is ours.
        found = acrobat_windows()
        for hwnd in found:
            self.screen.allow(window_pid(hwnd))
        return found

    def main(self, timeout: float = 60) -> int:
        def look() -> int:
            return next((h for h in self.windows() if self.path.stem in window_title(h)), 0)

        hwnd = wait_until(look, timeout, 0.3)
        if not hwnd:
            raise NotFound(f"Acrobat showed no window for {self.path.name}")
        return hwnd

    def shot(self):
        return screenshot(window_rect(self.main(5)))


def page_place(image) -> tuple[int, int, int] | None:
    """Left, top and right of the PDF page in a picture of the window, or None.

    Acrobat shows it at a size of its own choosing, often with the foot of the
    page before above it: a black band separates the two.
    """
    pixels = np.asarray(image.convert("RGB")).astype(int)
    white = (pixels > 250).all(axis=2)
    columns = np.flatnonzero(white.mean(axis=0) > 0.45)
    if not len(columns):
        return None
    columns = max(np.split(columns, np.flatnonzero(np.diff(columns) > 3) + 1), key=len)
    left, right = int(columns[0]), int(columns[-1]) + 1
    if not left < pixels.shape[1] // 2 < right:
        return None
    first = int(np.flatnonzero(white[:, left:right].mean(axis=1) > 0.2)[0])
    page = pixels[: pixels.shape[0] // 2, left:right].max(axis=2)
    bands = np.flatnonzero((page < 70).mean(axis=1) > 0.97)
    bands = bands[bands > first]
    return left, int(bands[-1]) + 1 if len(bands) else first, right


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--idle-file", type=Path, default=DEFAULT_IDLE_FILE)
    parser.add_argument("--look", action="store_true")
    parser.add_argument("--amount", action="store_true", help="only change the number")
    args = parser.parse_args()
    if acrobat_windows():
        print("NOT CHECKED: Acrobat is already open, and it is not ours to use")
        return 3
    expected = fill_forms.main(args.out)
    shots = args.out / "acrobat"
    shots.mkdir(exist_ok=True)
    report = Report(shots)
    screen = Screen(IdleWatch(args.idle_file))
    try:
        with screen.session():
            stems = ("tax-filled",) if args.look else tuple(expected)
            for stem in ("loan-filled",) if args.amount else stems:
                report.start(stem)
                path = shots / f"{stem}.pdf"
                path.write_bytes((args.out / f"{stem}.pdf").read_bytes())
                with PdfDocument.open(path) as doc:
                    count = 1 if args.look else doc.page_count
                for n in range(0 if args.amount else count):
                    with_acrobat(screen, path, n, report, look_at_page)
                if stem == "loan-filled":
                    with_acrobat(screen, path, AMOUNT_PAGE, report, change_an_amount)
    except InTheWay as prompt:
        report.summary()
        print(f"\nNOT CHECKED any further: {prompt}")
        return 3
    except StopRun as stop:
        report.summary()
        print(f"\nSTOPPED: {stop}")
        return 2
    report.summary()
    return 1 if report.failures() or not (report.results or args.look) else 0


def with_acrobat(screen: Screen, path: Path, page: int, report: Report, visit) -> None:
    app = Acrobat(screen, path, page)
    try:
        try:
            app.screen.focus(app.main())
            visit(app, page, report)
        finally:
            screen.release_everything()
            finish(app)
    except NotFound as error:
        report.crash(error)


def crash_reports() -> list[int]:
    """Windows' error-report windows about Acrobat. Only ours has been running."""
    return [
        window_pid(h)
        for h in find_windows()
        if process_name(window_pid(h)).lower() == "werfault.exe" and "Acrobat" in window_title(h)
    ]


def acrobat_running() -> bool:
    command = ["tasklist", "/FI", "IMAGENAME eq Acrobat.exe", "/FO", "CSV", "/NH"]
    return "Acrobat.exe" in subprocess.run(command, capture_output=True, text=True).stdout


def finish(app: Acrobat) -> None:
    """Close it, and wait until it has really gone.

    Closed and started again in quick succession, Acrobat sometimes crashes on its
    way out. It does so with forms our app has never touched as well (3 of 24
    closes, against 1 of 12 with a filled one), and the pictures are taken by then.
    So that is written down, and its error report is closed without being sent.
    """
    if crash_reports():
        raise NotFound("Acrobat crashed while the page was open")
    for hwnd in app.windows():
        user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    if not wait_until(lambda: not acrobat_windows(), 12, 0.3):
        print("        Acrobat is asking something as it closes; ending our copy")
        for pid in {window_pid(h) for h in acrobat_windows()}:  # none was running before ours
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False
            )

    def gone() -> bool:
        for pid in crash_reports():
            print("        Acrobat crashed as it closed; its error report was not sent")
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=False)
        return not acrobat_running()

    if not wait_until(gone, 20, 0.5):
        raise NotFound("Acrobat is still running after it was closed")
    time.sleep(1)
    gone()  # the report can come a moment after the program has gone


def look_at_page(app: Acrobat, page: int, report: Report) -> None:
    time.sleep(2)  # its side panels arrive late, and move the page
    picture = clear_view(app, report, f"page-{page + 1}")
    report.shot(picture, f"page-{page + 1}")
    app.screen.press("pagedown")
    time.sleep(0.3)
    report.shot(clear_view(app, report, f"page-{page + 1}-below"), f"page-{page + 1}-below")
    report.check(f"page {page + 1} is open in Acrobat, with nothing over it", True)


def clear_view(app: Acrobat, report: Report, name: str):
    """A picture of the window once it has finished drawing. Acrobat puts its
    questions in the middle, over a darkened window."""
    picture, same_again = app.shot(), 0
    for _ in range(12):
        time.sleep(0.4)
        before, picture = np.asarray(picture), app.shot()
        same_again = same_again + 1 if np.array_equal(before, np.asarray(picture)) else 0
        if same_again == 3:  # it draws the boxes of a form in bursts, with rests between
            break
    pixels = np.asarray(picture.convert("L"))
    if (pixels > 250).mean() < 0.08:
        report.shot(screenshot(), f"{name}-in-the-way")
        raise InTheWay(f"Acrobat covered {name} with something of its own")
    return picture


def change_an_amount(app: Acrobat, page: int, report: Report) -> None:
    """Type an amount on page 3, save from Acrobat, compare with our engine."""
    before = values(app.path)
    ours = app.path.with_name("loan-ours.pdf")
    with PdfDocument.open(app.path) as doc:
        width = doc.page_size(page)[0]
        field = next(f for f in doc.form_fields(page) if f.entry == "number" and f.fillable)
        doc.fill_field(page, field.xref, AMOUNT)
        doc.save(ours)
    # Quick about it, or the question comes before the file is saved. The page has
    # settled once it is found twice in the same place.
    window, seen = window_rect(app.main()), []

    def settled() -> bool:
        seen.append(page_place(app.shot()))
        return len(seen) > 1 and seen[-1] is not None and seen[-1] == seen[-2]

    wait_until(settled, 6, 0.4)
    place = seen[-1]
    if not report.check("the page was found on the screen", place is not None, place):
        report.shot(app.shot(), "page-not-found")
        return
    zoom = (place[2] - place[0]) / width
    x = window[0] + place[0] + (field.bbox[0] + field.bbox[2]) / 2 * zoom
    y = window[1] + place[1] + (field.bbox[1] + field.bbox[3]) / 2 * zoom
    app.screen.click(x, y)
    time.sleep(0.3)
    app.screen.press("ctrl+a")
    app.screen.type(AMOUNT, delay=0.08)  # any faster and Acrobat misses digits
    app.screen.press("tab")
    time.sleep(0.4)
    changed = app.shot()
    copy = app.path.with_name("loan-acrobat.pdf")
    copy.unlink(missing_ok=True)
    app.screen.press("ctrl+s")
    report.shot(changed, "changed")
    save_a_copy(app, copy, report)
    saved = wait_until(lambda: copy.exists() and copy.stat().st_size > 1000, 25, 0.3)
    time.sleep(1.5)
    report.shot(screenshot(), "saved")
    if not report.check("Acrobat saved the file", saved):
        return
    theirs = {box["name"] + str(box["bbox"]): box for box in values(copy).values()}
    mine = {box["name"] + str(box["bbox"]): box for box in values(ours).values()}
    old = {box["name"] + str(box["bbox"]): box for box in before.values()}
    report.equal("the same boxes are there", len(theirs), len(mine))
    changed = [k for k in mine if mine[k]["value"] != old[k]["value"]]
    report.check(
        "the change reached a total", len(changed) >= 2, [mine[k]["name"] for k in changed]
    )
    wrong = [
        f"{box['name']}: Acrobat {theirs[k]['value']!r}, ours {box['value']!r}"
        for k, box in mine.items()
        if k not in theirs or not same(theirs[k]["value"], box["value"])
    ]
    report.check("every value and total agrees with Acrobat", not wrong, wrong[:12])


def folder_button(image) -> tuple[int, int] | None:
    """The middle of "Choose a different folder" in Acrobat's own Save as panel.

    A wide blue button low in the window, over a page that is still bright. The
    question about the default program has a blue Yes: that one is narrow, higher
    up and over a darkened page, and it must never be the one clicked.
    """
    pixels = np.asarray(image.convert("RGB")).astype(int)
    high, wide = pixels.shape[:2]
    if (pixels.min(axis=2) > 250).mean() < 0.08:
        return None
    blue = (pixels[:, :, 2] > 180) & (pixels[:, :, 0] < 110) & (pixels[:, :, 1] < 150)
    blue[: int(high * 0.62)] = blue[int(high * 0.85) :] = False
    blue[:, : int(wide * 0.4)] = blue[:, int(wide * 0.8) :] = False
    rows = np.flatnonzero(blue.sum(axis=1) > wide * 0.07)  # the page's text has blue specks
    if not len(rows) or np.ptp(rows) > high * 0.05:
        return None
    columns = np.flatnonzero(blue[rows].any(axis=0))
    return int(np.median(columns)), int((rows[0] + rows[-1]) // 2)


def save_a_copy(app: Acrobat, copy: Path, report: Report) -> None:
    """Acrobat Reader asks where to put a form it has changed: put it beside ours.

    Sometimes it shows a panel of its own first, sometimes Windows' save window.
    """
    window = window_rect(app.main())

    def dialog() -> int:
        return next((h for h in app.windows() if window_class(h) == "#32770"), 0)

    found = wait_until(lambda: dialog() or folder_button(screenshot(window)), 10, 0.3)
    if isinstance(found, tuple):
        app.screen.click(window[0] + found[0], window[1] + found[1])
        found = wait_until(dialog, 10, 0.2)
    if not found:
        report.shot(screenshot(), "no-save-window")
        raise InTheWay("Acrobat did not offer to save the changed form")
    type_into_file_dialog(app.screen, found, copy)


def same(a: object, b: object) -> bool:
    if a == b:
        return True
    try:
        return abs(float(str(a)) - float(str(b))) < 0.005
    except ValueError:
        return False


if __name__ == "__main__":
    pymupdf.TOOLS.mupdf_display_errors(False)
    sys.exit(main())
