"""Open the filled sample forms in Adobe Acrobat, look, and change a number there.

    python acrobat.py <output folder> [--idle-file ...] [--look]

Needs the screen, so it keeps to the rules in winput.py (ten minutes without a
person first). It refuses to run while anyone else's Acrobat is open, signs in
to nothing, accepts nothing and changes no setting: anything in the way is
photographed and reported as "not checked" (exit 3). ``--look`` only opens the
tax form and takes a picture.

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
from app import NotFound, Program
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
    window_pid,
    window_rect,
    window_title,
)

from pdfcore.document import PdfDocument

EXE = Path(r"C:\Program Files\Adobe\Acrobat DC\Acrobat\Acrobat.exe")
AMOUNT = "98765.43"  # typed into the first amount of the assets table


def acrobat_windows() -> list[int]:
    return [h for h in find_windows() if process_name(window_pid(h)).lower() == "acrobat.exe"]


class Acrobat(Program):
    def __init__(self, screen: Screen, path: Path) -> None:
        super().__init__(screen, [str(EXE), "/n", str(path)])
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


def page_rect(image, aspect: float) -> tuple[int, int, int, int] | None:
    """The PDF page in a picture of the window: the widest run of rows and
    columns that differ from the grey backdrop, checked against its shape."""
    pixels = np.asarray(image.convert("RGB")).astype(int)
    middle = pixels.shape[1] // 2
    white = (pixels > 250).all(axis=2)
    columns = np.flatnonzero(white.mean(axis=0) > 0.45)
    if not len(columns):
        return None
    groups = np.split(columns, np.flatnonzero(np.diff(columns) > 3) + 1)
    group = max(groups, key=len)
    left, right = int(group[0]), int(group[-1]) + 1
    height = round((right - left) * aspect)
    rows = np.flatnonzero(white[:, left:right].mean(axis=1) > 0.2)
    top = int(rows[0])
    return (left, top, right, top + height) if left < middle < right else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--idle-file", type=Path, default=DEFAULT_IDLE_FILE)
    parser.add_argument("--look", action="store_true")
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
            for stem in ("tax-filled",) if args.look else tuple(expected):
                report.start(stem)
                path = shots / f"{stem}.pdf"
                path.write_bytes((args.out / f"{stem}.pdf").read_bytes())
                app = Acrobat(screen, path)
                try:
                    visit(app, report, args.look)
                except NotFound as error:
                    report.crash(error)
                finally:
                    screen.release_everything()
                    finish(app)
    except StopRun as stop:
        report.summary()
        print(f"\nSTOPPED: {stop}")
        return 2
    report.summary()
    return 1 if report.failures() or not (report.results or args.look) else 0


def finish(app: Acrobat) -> None:
    for hwnd in app.windows():
        user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    if not wait_until(lambda: not acrobat_windows(), 12, 0.3):
        print("        Acrobat is asking something as it closes; ending our copy")
        for pid in {window_pid(h) for h in acrobat_windows()}:  # none was running before ours
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False
            )


def visit(app: Acrobat, report: Report, look: bool) -> None:
    hwnd = app.main()
    time.sleep(6)  # its side panels arrive late
    app.windows()
    app.screen.focus(hwnd)
    report.shot(screenshot(), "opened")
    if look:
        return
    app.screen.press("ctrl+0")  # fit the page
    with PdfDocument.open(app.path) as doc:
        count = doc.page_count
    for n in range(count):
        time.sleep(1.2)
        report.shot(app.shot(), f"page-{n + 1}")
        app.screen.press("pagedown")
    if app.path.stem == "loan-filled":
        change_an_amount(app, report)


def change_an_amount(app: Acrobat, report: Report) -> None:
    """Type an amount on page 3, save from Acrobat, compare with our engine."""
    before = values(app.path)
    ours = app.path.with_name("loan-ours.pdf")
    with PdfDocument.open(app.path) as doc:
        size = doc.page_size(2)
        field = next(f for f in doc.form_fields(2) if f.entry == "number" and f.fillable)
        doc.fill_field(2, field.xref, AMOUNT)
        doc.save(ours)
    app.screen.press("home")
    time.sleep(1)
    app.screen.press("pagedown", times=2)
    time.sleep(1.5)
    window = window_rect(app.main())
    page = page_rect(app.shot(), size[1] / size[0])
    if not report.check("the page was found on the screen", page is not None, page):
        return
    zoom = (page[2] - page[0]) / size[0]
    x = window[0] + page[0] + (field.bbox[0] + field.bbox[2]) / 2 * zoom
    y = window[1] + page[1] + (field.bbox[1] + field.bbox[3]) / 2 * zoom
    app.screen.click(x, y)
    time.sleep(0.6)
    app.screen.press("ctrl+a")
    app.screen.type(AMOUNT, delay=0.05)
    report.shot(app.shot(), "typed")
    app.screen.press("tab")
    time.sleep(1)
    report.shot(app.shot(), "changed")
    stamp = app.path.stat().st_mtime_ns
    app.screen.press("ctrl+s")
    saved = wait_until(lambda: app.path.stat().st_mtime_ns != stamp, 25, 0.3)
    time.sleep(1.5)
    report.shot(screenshot(), "saved")
    if not report.check("Acrobat saved the file", saved):
        return
    theirs = {box["name"] + str(box["bbox"]): box for box in values(app.path).values()}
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
