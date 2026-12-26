"""Hands-on scenarios for filling in forms, by mouse and keyboard only.

The two real forms are private samples: a scenario that needs a missing one says
so and does nothing. Everything typed is made up. What a file holds afterwards is
read with plain PyMuPDF, and the loan form's totals are added up here, so the app
is never judged by its own form code.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import comtypes
import numpy as np
import pymupdf
import uia
import winput
from app import FreezeWatch, NotFound, PageMap, PdfEditor, default_printer, print_to_pdf
from checks import Report, grow, ink_box, load, render
from scenarios import ROOT, Run, answer, fill, make_certificate, middle, scenario
from winput import screenshot, wait_until

from pdfcore import forms, protect
from pdfcore.document import PdfDocument
from pdfcore.forms import FormField
from pdfcore.signing import signatures_cover_file, verify_pdf_signatures

sys.path.append(str(ROOT / "tests"))
import form_builder as fb  # noqa: E402

TAX = "IR330.pdf"
LOAN = "Home Loan Top Up Application Form (2).pdf"
DATE_NOTE = "This box needs a date, written like 26/12/2026."
Key = tuple[int, int]  # page, position in the page's stored order


# --- a form open in the app --------------------------------------------------
class Form:
    """One document's boxes: where they are on the screen and which one is open."""

    EDITORS = ("QLineEdit", "QPlainTextEdit", "QListWidget", "_DropDown", "_FocusRing")

    def __init__(self, app: PdfEditor, path: Path) -> None:
        self.app, self.screen, self.path = app, app.screen, path
        with PdfDocument.open(path) as doc:
            self.boxes: dict[Key, FormField] = {
                (n, i): f for n in range(doc.page_count) for i, f in enumerate(doc.form_fields(n))
            }
        self.show(0)

    def show(self, n: int) -> None:
        """Measure page ``n``, which is on the screen already."""
        self.number = n
        self.map: PageMap = self.app.page(self.path, n)
        self.area = self.app.canvas().rect

    def go_to(self, n: int) -> None:
        """Page Down or Page Up to page ``n``."""
        while self.number != n:
            step = 1 if n > self.number else -1
            self.screen.press("pagedown" if step > 0 else "pageup")
            time.sleep(0.8)
            self.number += step
        self.show(n)

    def key(self, name: str) -> Key:
        return next(k for k, f in self.boxes.items() if f.name == name)

    def place(self, key: Key) -> winput.Rect:
        """A box's rectangle on the screen."""
        x0, y0, x1, y1 = self.boxes[key].bbox
        ax, ay = self.map.to_screen(x0, y0)
        bx, by = self.map.to_screen(x1, y1)
        return min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)

    def active(self) -> uia.Element | None:
        """The box that has the keyboard, or None."""
        try:
            element = uia.focused()
            return element if element.cls in self.EDITORS else None
        except (comtypes.COMError, OSError, ValueError):
            return None  # it was being put away at that moment

    def open_box(self) -> uia.Element | None:
        """Any box still open over the page, whether or not it has the keyboard."""
        for element in self.app.canvas().find_all():
            if element.cls in self.EDITORS and element.visible:
                return element
        return None

    def is_on(self, key: Key) -> bool:
        element = self.active()
        if element is None:
            return False
        left, top, right, bottom = element.rect
        x0, y0, x1, y1 = self.place(key)
        if self.map.matrix[0] == 0 and element.cls != "_FocusRing":
            y1 = y0 + (x1 - x0)  # on a turned page the box to type in lies level
        x0 = min(x0, self.area[2] - (right - left))  # kept inside the window
        return abs(left - x0) < 12 and abs((top + bottom) / 2 - (y0 + y1) / 2) < 12

    def wait_on(self, key: Key, how: str) -> uia.Element:
        if not wait_until(lambda: self.is_on(key), 8):
            seen = self.active()
            raise NotFound(
                f"{how} should have opened {self.boxes[key].name!r} at {self.place(key)}, "
                f"but the keyboard is in {seen!r} at {seen and seen.rect}"
            )
        return self.active()

    def click(self, key: Key) -> uia.Element:
        self.screen.click(*middle(self.place(key)))
        return self.wait_on(key, "a click")

    def tab(self, key: Key, back: bool = False) -> uia.Element:
        """Press Tab (or Shift+Tab), which must lead to ``key``."""
        self.screen.press("shift+tab" if back else "tab")
        if key[0] != self.number:
            time.sleep(1.0)
            self.show(key[0])
        return self.wait_on(key, "Shift+Tab" if back else "Tab")

    def click_away(self) -> None:
        """Click the page's empty corner."""
        with load(self.path) as doc:
            corner = pymupdf.Point(12, 12) * doc[self.number].derotation_matrix
        self.screen.click(*self.map.to_screen(*corner))
        time.sleep(0.5)

    def explains(self, words: str, timeout: float = 4.0) -> bool:
        """A note with these words shows on the page, not only in the status bar."""

        def showing() -> bool:
            left, top, right, bottom = self.app.canvas().rect
            for text in uia.window(self.app.hwnd).find_all("Text"):
                if words in text.name and text.visible:
                    x, y = text.centre
                    if left <= x <= right and top <= y <= bottom:
                        return True
            return False

        return bool(wait_until(showing, timeout))

    def write(self, text: str) -> None:
        """Replace what the open box holds."""
        self.screen.press("ctrl+a")
        self.screen.type(text)


def pick(app: PdfEditor, label: str) -> None:
    """Choose from the list that a click has opened."""
    item = uia.find(app.windows(), label, type="ListItem", exact=True, timeout=5)
    if item is None:
        raise NotFound(f"{label!r} in the open list")
    app.screen.click(*item.centre)
    time.sleep(0.4)


# --- what a file holds -------------------------------------------------------
@dataclass
class Stored:
    name: str
    value: str
    on: bool
    box: tuple[float, float, float, float]
    shown: str  # the words drawn in the box


def stored(path: Path) -> dict[Key, Stored]:
    """Every box in a file, read with PyMuPDF alone."""
    result = {}
    with load(path) as doc:
        for n in range(doc.page_count):
            page = doc[n]
            for i, w in enumerate(page.widgets()):
                kind, state = doc.xref_get_key(w.xref, "AS")
                value = "" if w.field_value in (None, False, True) else str(w.field_value)
                shown = " ".join(page.get_text("text", clip=w.rect).split())
                on = kind == "name" and state != "/Off"
                result[n, i] = Stored(w.field_name, value, on, tuple(w.rect), shown)
    return result


def by_name(path: Path) -> dict[str, str]:
    return {s.name: s.value for s in stored(path).values()}


def number(text: str) -> Decimal:
    """A stored amount to the cent; an empty box is nothing."""
    amount = Decimal(text.replace(",", "") or "0")
    return amount.quantize(Decimal("0.01"), ROUND_HALF_UP)


def drawn_whole(before: np.ndarray, after: np.ndarray, box, dpi: int) -> bool:
    """Something new is drawn in ``box`` and none of it is cut off at an edge."""
    x0, y0, x1, y1 = (round(v * dpi / 72) for v in box)
    new = np.abs(before.astype(int) - after).max(axis=2)[y0 : y1 + 1, x0 : x1 + 1] > 60
    edges = new[0].any() or new[-1].any() or new[:, 0].any() or new[:, -1].any()
    return bool(new.any() and not edges)


def sample(run: Run, name: str) -> Path | None:
    if (ROOT / "samples" / name).exists():
        return run.copy(name)
    print(f"  SKIPPED: the private sample {name} is not in this folder")
    return None


# --- 1. the tax form, start to finish ----------------------------------------
TAX_ENTRIES = {
    "First Name": "Māia Zebra",
    "Family Name": "Whānau Example",
    **{f"Text{63 + i}": digit for i, digit in enumerate("123456789")},
    "Tax Code": "M SL",
    "Day": "26",
    "Month": "12",
    "Year": "26",
}


def fill_tax_form(form: Form) -> None:
    """Click the first box and Tab through the rest, in the file's own order."""
    todo = [k for k, f in form.boxes.items() if f.name in TAX_ENTRIES]
    form.click(todo[0])
    for i, key in enumerate(todo):
        if i:
            form.tab(key)
        form.screen.type(TAX_ENTRIES[form.boxes[key].name])
    form.screen.press("enter")
    time.sleep(0.6)


def tax_entries(path: Path) -> dict[str, str]:
    return {k: v for k, v in by_name(path).items() if k in TAX_ENTRIES}


@scenario
def form_tax(run: Run) -> None:
    """The tax form filled in from start to finish, saved and opened again."""
    report = run.report
    if (path := sample(run, TAX)) is None:
        return
    before = render(path, dpi=288)
    app = run.open(path)
    words = "This document is a form. Click a shaded box to fill it in."
    report.check(
        "opening it says it is a form", uia.find(app.hwnd, words, type="StatusBar", timeout=3)
    )
    form = Form(app, path)
    fill_tax_form(form)
    report.check("Tab led through all 15 boxes in their stored order", True)
    report.check("Enter closed the last one", form.open_box() is None)
    app.park()
    time.sleep(0.4)
    report.shot(app.shot(), "filled")
    app.save()
    run.close(app)

    report.equal("the file holds every entry", tax_entries(path), TAX_ENTRIES)
    after = render(path, dpi=288)
    for s in stored(path).values():
        if s.name in TAX_ENTRIES:
            whole = drawn_whole(before, after, s.box, 288)
            spelt = s.shown.replace(" ", "") == s.value.replace(" ", "")
            report.check(f"{s.name} is drawn whole and spelt right", whole and spelt, s.shown)

    app = run.open(path)
    form = Form(app, path)
    seen = form.click(form.key("First Name")).value
    report.equal("opened again, the app shows the name", seen, TAX_ENTRIES["First Name"])
    app.screen.press("esc")
    app.park()
    time.sleep(0.4)
    report.shot(app.shot(), "opened-again")
    report.check("looking changed nothing", not app.dirty)
    run.close(app)


# --- 2. the loan form, all seven pages ---------------------------------------
SUMS = {
    "6 22": ("6 4", "6 8", "6 12", "6 16", "6 20"),
    "6 39": ("6 26", "6 29", "6 32", "6 35", "6 38"),
    "6 47": ("6 42", "6 44", "6 46"),
}
# total: (amount, how often)
MONTHLY = {f"8 {k}": (f"8 {k - 2}", f"8 {k - 1}") for k in range(6, 58, 3)}
PER_MONTH = {
    "Weekly": Decimal("4.333333"),
    "Fortnightly": Decimal("2.1666666"),
    "Monthly": Decimal(1),
    "Annually": Decimal("0.08333333"),
}
WORDS = ("Māia", "Ōtaki", "Whānau", "Zebra", "Tēst")


class LoanEntries:
    """Made-up entries for every box, and what the file should hold for them."""

    def __init__(self, form: Form) -> None:
        self.form = form
        self.amounts: dict[str, Decimal] = {}
        self.often: dict[str, str] = {}
        self.want: dict[Key, str | bool | Decimal] = {}
        self.groups: set[str] = set()

    def enter(self, key: Key, count: int, by_mouse: bool) -> None:
        """Fill the box that is open. A click has already ticked a tick box or
        radio button, and has opened a drop-down's list."""
        item, screen = self.form.boxes[key], self.form.screen
        if item.name in SUMS or item.name in MONTHLY:
            return  # the form works these out
        if item.kind == forms.RADIO:
            first = item.name not in self.groups
            self.groups.add(item.name)
            self.want[key] = first
            if first and not by_mouse:
                screen.press("space")
        elif item.kind == forms.CHECKBOX:
            self.want[key] = True
            if not by_mouse:
                screen.press("space")
        elif item.kind == forms.COMBO:
            start = item.selected[0] if item.selected else -1
            index = 1 + count % (len(item.choices) - 1)
            if by_mouse:
                pick(self.form.app, item.choices[index].label)
            else:
                screen.press("down", times=index - start)
            self.want[key] = item.choices[index].value
            self.often[item.name] = item.choices[index].label
        elif item.entry == "number":
            amount = Decimal(100 + 7 * count) + Decimal(count % 100) / 100
            screen.type(f"{amount:,.2f}" if count % 2 else str(amount))
            self.want[key] = self.amounts[item.name] = amount
        elif item.max_length == 8:
            screen.type("26122026")
            self.want[key] = "26122026"
        elif item.multiline:
            screen.type("Zebra line one")
            screen.press("enter")
            screen.type("Whānau line two")
            self.want[key] = "Zebra line one\nWhānau line two"
        else:
            narrow = item.bbox[2] - item.bbox[0] < 60
            text = f"Z{count % 100}" if narrow else f"{WORDS[count % len(WORDS)]} {count}"
            screen.type(text)
            self.want[key] = text

    def totals(self) -> dict[str, Decimal]:
        """All 21, worked out from the entries with no help from the app."""
        nothing = Decimal(0)
        result = {
            name: sum((self.amounts.get(p, nothing) for p in parts), nothing)
            for name, parts in SUMS.items()
        }
        for name, (amount, often) in MONTHLY.items():
            result[name] = self.amounts.get(amount, nothing) * PER_MONTH[self.often[often]]
        return {k: v.quantize(Decimal("0.01"), ROUND_HALF_UP) for k, v in result.items()}


def same_order(path: Path) -> bool:
    """The app's order is the order in which the file itself lists the boxes."""
    with PdfDocument.open(path) as doc, pymupdf.open(path) as raw:
        return all(
            [f.xref for f in doc.form_fields(n)] == [w.xref for w in raw[n].widgets()]
            for n in range(raw.page_count)
        )


@scenario
def form_loan(run: Run) -> None:
    """Every box on all seven pages, mostly by Tab, with the mouse on each kind."""
    report = run.report
    if (path := sample(run, LOAN)) is None:
        return
    report.check("the app orders the boxes as the file lists them", same_order(path))
    app = run.open(path)
    form = Form(app, path)
    entries = LoanEntries(form)
    todo = [k for k, f in form.boxes.items() if f.fillable]
    moused: dict[tuple, int] = {}
    tabs = 0
    with FreezeWatch(app.hwnd) as watch:
        for count, key in enumerate(todo):
            item = form.boxes[key]
            sort = (key[0], item.kind, item.entry, item.multiline, item.max_length)
            new_page = count > 0 and key[0] != todo[count - 1][0]
            again = item.kind == forms.RADIO and item.name in entries.groups
            total = item.name in SUMS or item.name in MONTHLY
            # The first two of each kind on a page by mouse, except where Tab
            # has to turn the page, and never a second button of one group.
            by_mouse = count == 0 or (moused.get(sort, 0) < 2 and not (new_page or again or total))
            if by_mouse:
                moused[sort] = moused.get(sort, 0) + 1
                form.click(key)
            else:
                tabs += 1
                form.tab(key)
            entries.enter(key, count, by_mouse)
            if count + 1 == len(todo) or todo[count + 1][0] != key[0]:
                time.sleep(0.4)
                report.shot(app.shot(), f"page-{key[0] + 1}")
        clicks = len(todo) - tabs
        report.check(
            f"reached all {len(todo)} boxes in stored order, {tabs} by Tab and {clicks} by click",
            tabs > 300 and clicks > 30,
        )
        form.tab(todo[0])
        report.check("after the last box Tab goes round to the first", form.is_on(todo[0]))
        form.tab(todo[-1], back=True)
        report.check("and Shift+Tab goes back to the last", form.is_on(todo[-1]))
        app.screen.press("esc")
        app.save()
    report.equal(f"never froze (slowest answer {watch.worst_ms:.0f} ms)", watch.hung, 0)
    check_loan(report, "filled", path, entries)

    form.go_to(2)
    cleared = form.key("6 8")
    form.click(cleared)
    for key in ("ctrl+a", "delete", "enter"):
        app.screen.press(key)
    time.sleep(0.6)
    entries.want[cleared] = ""
    del entries.amounts["6 8"]
    report.shot(app.shot(), "one-number-cleared")
    app.save()
    check_loan(report, "with one number cleared", path, entries)
    run.close(app)

    app = run.open(path)
    form = Form(app, path)
    form.go_to(2)
    shown = form.click(form.key("6 22")).value
    report.equal("opened again, the app shows the total", number(shown), entries.totals()["6 22"])
    app.screen.press("esc")
    report.shot(app.shot(), "opened-again")
    run.close(app)


def check_loan(report: Report, when: str, path: Path, entries: LoanEntries) -> None:
    held = stored(path)
    wrong = []
    for key, want in entries.want.items():
        got = held[key]
        have: object = got.value.replace("\r\n", "\n").replace("\r", "\n")
        if isinstance(want, bool):
            have = got.on
        elif isinstance(want, Decimal) and got.value:
            have = number(got.value)
        if have != want:
            wrong.append((key[0] + 1, got.name, f"wanted {want!r}, file has {have!r}"))
    report.check(
        f"{when}: the file holds all {len(entries.want)} entries", not wrong, wrong[:6] or ""
    )
    named = {s.name: s for s in held.values()}
    totals = entries.totals()
    bad = {
        name: (named[name].value, named[name].shown, want)
        for name, want in totals.items()
        if number(named[name].value) != want or named[name].shown.replace("$", "") != f"{want:,.2f}"
    }
    report.equal(f"{when}: totals checked against sums done here", len(totals), 21)
    report.check(f"{when}: and every one agrees, stored and shown", not bad, bad or "")


# --- 3. refused entries ------------------------------------------------------
def made_form(path: Path, *, turned: int = 0, frame: str = "", **kwargs) -> Path:
    """A small form with one box of each kind the scenarios need."""
    b = fb.FormBuilder(pages=2)
    for corner in ((40, 60, 50, 70), (545, 790, 555, 800)):  # to line a print up by
        b.doc[0].draw_rect(pymupdf.Rect(corner), fill=(0, 0, 0))
    b.field(0, (200, 400, 400, 420), "name")
    b.field(0, (200, 440, 300, 460), "when", scripts=fb.date_scripts("dd/mm/yyyy"))
    b.field(0, (200, 480, 280, 500), "qty", scripts=fb.NUMBER)
    b.field(0, (300, 480, 380, 500), "price", scripts=fb.NUMBER)
    b.field(0, (400, 480, 480, 500), "total", scripts=fb.calc("PRD", "qty", "price"))
    b.field(0, (200, 520, 280, 540), "code", extra="/MaxLen 4")
    b.checkbox(0, (300, 520, 316, 536), "agree")
    b.choice(0, (340, 520, 440, 540), "often", ["Weekly", "Monthly", "Annually"])
    b.field(0, (200, 600, 400, 640), "sign here", ft="Sig")
    b.field(0, (200, 680, 400, 720), "screen only", da="/Helv 24 Tf 0 g", flags=0)
    b.field(1, (200, 400, 400, 420), "last")
    b.save(path, **kwargs)
    if turned or frame:
        with pymupdf.open(path) as doc:
            if frame:
                box = next(w.rect for w in doc[0].widgets() if w.field_name == frame)
                doc[0].draw_rect(pymupdf.Rect(grow(tuple(box), FRAME)), color=(1, 0, 0), width=1)
            if turned:
                doc[0].set_rotation(turned)
            doc.saveIncr()
    return path


def refuse(run: Run, form: Form, key: Key, text: str, why: str, old: str, shot: str) -> None:
    """Type something the form refuses, press Tab, then click away."""
    report, name = run.report, f"{form.boxes[key].name} given {text!r}"
    before = form.click(key).value
    form.write(text)
    form.screen.press("tab")
    report.check(f"{name}: says why", form.explains(why), why)
    held = form.active()
    stays = held is not None and form.is_on(key) and held.value == text
    report.check(f"{name}: stays open with what was typed", stays, held and held.value)
    report.shot(form.app.shot(), shot)
    form.click_away()
    report.check(f"{name}: clicking away closes it", form.open_box() is None)
    after = form.click(key).value
    report.check(f"{name}: the old value is still there", after == before == old, after)
    form.screen.press("esc")
    time.sleep(0.3)


@scenario
def form_refused(run: Run) -> None:
    """Letters in a number box, a wrong date, too many characters."""
    report = run.report
    if (path := sample(run, LOAN)) is not None:
        app = run.open(path)
        form = Form(app, path)
        form.click(form.key("3 5"))
        form.write("12.75")
        app.screen.press("enter")
        time.sleep(0.5)
        why = "This box takes numbers only."
        refuse(run, form, form.key("3 5"), "abc", why, "12.75", "loan-number")
        refuse(run, form, form.key("4 4"), "abcd", "numbers only", "", "loan-date")
        app.save()
        held = by_name(path)
        report.equal("the file still holds the good number", held["3 5"], "12.75")
        report.equal("and no date", held["4 4"], "")
        run.close(app)

    path = made_form(run.work / "made-up form.pdf")
    app = run.open(path)
    form = Form(app, path)
    when = form.key("when")
    form.click(when)
    form.write("26/12/2026")
    app.screen.press("enter")
    time.sleep(0.5)
    refuse(run, form, when, "31/02/2026", DATE_NOTE, "26/12/2026", "bad-date")
    # Put right instead of given up: the wrong text is selected, so just type.
    form.click(when)
    form.write("99/99/9999")
    app.screen.press("tab")
    report.check("a wrong date is explained again", form.explains(DATE_NOTE))
    app.screen.type("01/02/2027")
    form.tab(form.key("qty"))
    form.click(form.key("code"))
    app.screen.type("ABCDEFG")
    report.check("a full box says so", form.explains("This box holds 4 characters at most."))
    report.equal("and takes no more", form.active().value, "ABCD")
    report.shot(app.shot(), "too-many")
    app.screen.press("esc")
    time.sleep(0.4)
    app.save()
    held = by_name(path)
    report.equal("the date put right was stored", held["when"], "01/02/2027")
    report.equal("the box given up with Esc is empty", held["code"], "")
    run.close(app)


# --- 4. undo and redo, and the reset button ----------------------------------
@scenario
def form_undo(run: Run) -> None:
    """Undo and redo of entries with their totals, and of the reset button."""
    if (path := sample(run, LOAN)) is not None:
        undo_totals(run, path)
    if (path := sample(run, TAX)) is not None:
        undo_reset(run, path)


def undo_totals(run: Run, path: Path) -> None:
    report, app = run.report, run.open(path)
    form = Form(app, path)
    form.go_to(2)

    def state() -> list[str]:
        time.sleep(0.6)
        app.save()
        held = by_name(path)
        return [str(number(held[n])) for n in ("6 4", "6 8", "6 22")]

    both, one, none = (
        ["100.00", "250.50", "350.50"],
        ["100.00", "0.00", "100.00"],
        ["0.00", "0.00", "0.00"],
    )
    form.click(form.key("6 4"))
    app.screen.type("100")
    form.click(form.key("6 8"))
    app.screen.type("250.50")
    app.screen.press("enter")
    report.equal("two amounts and their total", state(), both)
    app.screen.press("ctrl+z")
    report.equal("undo takes back one amount and its total", state(), one)
    app.screen.press("ctrl+z")
    report.equal("undo again takes back the other", state(), none)
    app.screen.press("ctrl+y", times=2)
    report.equal("redo twice brings both and the total back", state(), both)
    app.menu("Edit", "Undo")
    report.equal("Edit > Undo does the same", state(), one)
    app.menu("Edit", "Redo")
    report.equal("Edit > Redo does the same", state(), both)
    # Tab always leaves a box open, so this is where most people will be.
    form.click(form.key("6 8"))
    app.screen.press("tab")
    time.sleep(0.6)
    report.check("Tab left an untouched box open", form.active() is not None)
    app.screen.press("ctrl+z")
    report.equal("Ctrl+Z works with that box open", state(), one)
    report.shot(app.shot(), "undo-with-a-box-open")
    app.screen.press("ctrl+y")
    report.equal("and Ctrl+Y brings it back", state(), both)
    run.close(app)


def undo_reset(run: Run, path: Path) -> None:
    report, app = run.report, run.open(path)
    form = Form(app, path)
    fill_tax_form(form)
    app.save()
    report.equal("the tax form is filled in", tax_entries(path), TAX_ENTRIES)
    button = middle(form.place(form.key("RESET FORM")))
    for reply in ("No", "Yes"):
        app.screen.click(*button)
        question = app.wait_window("Reset form")
        time.sleep(0.4)
        report.shot(app.shot(), f"reset-question-{reply}")
        answer(app, question, reply)
        time.sleep(0.4)
        report.equal(f"after answering {reply}, is anything changed", app.dirty, reply == "Yes")
    app.save()
    report.equal("the reset form is empty", set(tax_entries(path).values()), {""})
    report.shot(app.shot(), "after-reset")
    app.screen.press("ctrl+z")
    time.sleep(0.6)
    app.save()
    report.equal("undo brings every entry back", tax_entries(path), TAX_ENTRIES)
    run.close(app)


# --- 5. printing -------------------------------------------------------------
def crop(image: np.ndarray, plain: np.ndarray, box, dpi: int) -> np.ndarray:
    """``box`` (page points) cut out of a print that may be scaled or shifted.

    ``plain`` is the page without its boxes, drawn at ``dpi``. The two pictures
    are lined up by the printing they have in common.
    """
    px0, py0, px1, py1 = ink_box(plain)
    qx0, qy0, qx1, qy1 = ink_box(image)
    across, down = (qx1 - qx0) / (px1 - px0), (qy1 - qy0) / (py1 - py0)
    x0, y0, x1, y1 = (v * dpi / 72 for v in box)
    return image[
        round(qy0 + (y0 - py0) * down) : round(qy0 + (y1 - py0) * down),
        round(qx0 + (x0 - px0) * across) : round(qx0 + (x1 - px0) * across),
    ]


SLIP = 3  # pixels a print may sit off after lining up: a thin digit is only 2 wide


def alike(a: np.ndarray, b: np.ndarray) -> float:
    """How alike two pictures of a box are, 1.0 at best, moved to where they match."""
    size = (b.shape[1], b.shape[0])
    first = np.asarray(winput.Image.fromarray(a).convert("L").resize(size), dtype=float)
    second = np.asarray(winput.Image.fromarray(b).convert("L"), dtype=float)
    second = second[SLIP:-SLIP, SLIP:-SLIP]
    down, across = second.shape
    best = 0.0
    for y in range(2 * SLIP + 1):
        for x in range(2 * SLIP + 1):
            part = first[y : y + down, x : x + across]
            if part.std() > 0 and second.std() > 0:
                best = max(best, float(np.corrcoef(part.ravel(), second.ravel())[0, 1]))
    return best


def orange(image: np.ndarray) -> int:
    """Pixels in the colour of the SIGN tag drawn on an empty signature box."""
    r, g, b = (image[..., i].astype(int) for i in range(3))
    return int(((r > 220) & (g > 80) & (g < 150) & (b > 40) & (b < 120)).sum())


@scenario
def form_printing(run: Run) -> None:
    """Print filled forms: entries on the paper, screen-only things not."""
    report = run.report
    usual = default_printer()
    jobs = []
    if (path := sample(run, TAX)) is not None:
        jobs.append(("tax", path))
    jobs.append(("made-up", made_form(run.work / "made-up form.pdf")))
    for name, path in jobs:
        app = run.open(path)
        form = Form(app, path)
        if name == "tax":
            fill_tax_form(form)
            filled = list(TAX_ENTRIES)
        else:
            entries = {"name": "Māia Zebra", "qty": "3", "price": "12.50", "screen only": "XXXXXXX"}
            for box, text in entries.items():
                form.click(form.key(box))
                app.screen.type(text)
            app.screen.press("enter")
            time.sleep(0.5)
            filled = ["name", "qty", "price", "total"]
        app.save()
        report.shot(app.shot(), f"{name}-on-screen")
        app.menu("File", "Print")
        own = app.wait_window("Print")
        time.sleep(0.4)
        answer(app, own, "Print")
        out = run.work / f"{name}-printed.pdf"
        print_to_pdf(app, out, lambda image, name=name: report.shot(image, f"{name}-window"))
        app.wait_no_window("Print")
        run.close(app)
        judge_print(report, name, path, out, filled)
    report.equal("the default printer is as it was", default_printer(), usual)


def judge_print(report: Report, name: str, path: Path, out: Path, filled: list[str]) -> None:
    with load(path) as want, load(out) as got:
        report.equal(f"{name}: every page is there", got.page_count, want.page_count)
    dpi = 200
    printed, screen = render(out, dpi=dpi), render(path, dpi=dpi)
    plain = render(path, dpi=dpi, annots=False)
    report.shot(winput.Image.fromarray(printed), f"{name}-printed")
    boxes = {s.name: s.box for s in stored(path).values()}

    def cut(image: np.ndarray, box: str, by: float = 0.0) -> np.ndarray:
        area = grow(boxes[box], by)
        if image is printed:
            return crop(printed, plain, area, dpi)
        x0, y0, x1, y1 = (round(v * dpi / 72) for v in area)
        return image[y0:y1, x0:x1]

    # A box's own border looks alike either way, so an entry must also make the
    # paper look more like the filled form than like the empty one.
    scores = {
        box: tuple(round(alike(cut(printed, box), cut(page, box)), 2) for page in (screen, plain))
        for box in filled
    }
    there = all(full > 0.87 and full > empty + 0.05 for full, empty in scores.values())
    report.check(f"{name}: every entry is on the paper (like filled, like empty)", there, scores)
    for box in ("Signature1", "sign here"):
        if box in boxes:
            tag = orange(cut(screen, box, 12))
            report.check(f"{name}: this check can see a SIGN tag", tag > 20, tag)
            report.equal(f"{name}: no SIGN tag on the paper", orange(cut(printed, box, 12)), 0)
    if "screen only" in boxes:
        there = cut(screen, "screen only").min()
        report.check(f"{name}: the screen-only box does hold something", there < 100, there)
        paper = cut(printed, "screen only").min()
        report.check(f"{name}: the screen-only box is left off the paper", paper > 200, paper)


# --- 6. themes, zoom and a turned page ---------------------------------------
FRAME = 6.0  # points between a box and the red frame drawn round it


def red_frame(app: PdfEditor) -> winput.Rect | None:
    """Where the red frame is on the screen, whatever the zoom."""
    left, top, right, bottom = app.canvas().rect
    image = np.asarray(screenshot((left, top, right, bottom))).astype(int)
    red = (image[..., 0] > 190) & (image[..., 1] < 110) & (image[..., 2] < 110)
    across = red.sum(axis=1)
    if across.max() <= 20:
        return None
    # Only its top and bottom run this wide. An empty signature box carries a
    # small red SIGN tag, which is not part of it.
    rows = np.flatnonzero(across > 0.6 * across.max())
    columns = np.flatnonzero(red[rows[0] : rows[-1] + 1].sum(axis=0) > 8)
    if not len(columns):
        return None
    return (
        left + int(columns[0]),
        top + int(rows[0]),
        left + int(columns[-1]),
        top + int(rows[-1]),
    )


def on_its_field(form: Form, name: str) -> tuple[bool, tuple]:
    """The open box starts where its field does, inside the red frame.

    Returns that, and (frame, box, pixels per point).
    """
    form.app.park()
    time.sleep(0.9)
    frame, box = red_frame(form.app), form.active()
    if frame is None or box is None:
        return False, (frame, box and box.rect, 0.0)
    x0, _y0, x1, _y1 = form.boxes[form.key(name)].bbox
    scale = (frame[2] - frame[0]) / (x1 - x0 + 2 * FRAME)
    left, top, _right, bottom = box.rect
    level = abs((top + bottom) / 2 - (frame[1] + frame[3]) / 2) < 8
    ok = level and abs(left - (frame[0] + FRAME * scale)) < 8
    return ok, (frame, box.rect, round(scale, 2))


def backdrop(app: PdfEditor) -> float:
    """How light the area round the page is."""
    left, top, _right, bottom = app.canvas().rect
    y = (top + bottom) // 2
    return float(np.asarray(screenshot((left + 10, y - 40, left + 40, y + 40))).mean())


@scenario
def form_look(run: Run) -> None:
    """Light and dark, zooming while a box is open, and a page turned sideways."""
    zoom_and_themes(run)
    turned_page(run)


def zoom_and_themes(run: Run) -> None:
    report = run.report
    path = made_form(run.work / "framed form.pdf", frame="name")
    app = run.open(path)
    form = Form(app, path)
    form.click(form.key("name"))
    app.screen.type("Zebra ")
    report.check("the box opens on its field", *on_its_field(form, "name"))
    dark = backdrop(app)
    report.shot(app.shot(), "dark")
    scales = {}
    steps = (
        ("zoomed in", lambda: app.screen.press("ctrl+shift+plus", times=2)),
        ("zoomed out", lambda: app.screen.press("ctrl+minus", times=4)),
        ("fit width", lambda: app.screen.press("ctrl+1")),
        ("fit page", lambda: app.screen.press("ctrl+0")),
        ("light theme", lambda: app.menu("View", "Light theme")),
    )
    for what, act in steps:
        act()
        ok, where = on_its_field(form, "name")
        scales[what] = where[2]
        report.check(f"{what}: the box stays on its field", ok, where)
        report.shot(app.shot(), what.replace(" ", "-"))
    bigger = scales["zoomed in"] > 1.1 * scales["fit page"]
    smaller = scales["zoomed out"] < 0.9 * scales["fit page"]
    report.check("zooming really changed the size", bigger and smaller, scales)
    light = backdrop(app)
    report.check("the light theme is lighter", light > dark + 60, (dark, light))
    app.screen.type("Māia")
    app.screen.press("enter")
    app.menu("View", "Dark theme")
    app.park()
    time.sleep(1.0)
    report.near("and dark again afterwards", [backdrop(app)], [dark], 5)
    app.save()
    report.equal("typing went on through all of it", by_name(path)["name"], "Zebra Māia")
    run.close(app)


def turned_page(run: Run) -> None:
    report = run.report
    path = made_form(run.work / "turned form.pdf", turned=90)
    app = run.open(path)
    form = Form(app, path)
    form.click(form.key("name"))
    app.screen.type("Māia Zebra")
    report.shot(app.shot(), "turned-typing")
    form.tab(form.key("when"))
    app.screen.type("26/12/2026")
    form.tab(form.key("qty"))
    app.screen.type("3")
    form.click(form.key("price"))
    app.screen.type("12.50")
    for name in ("total", "code", "agree"):
        form.tab(form.key(name))
    app.screen.press("space")
    form.click(form.key("often"))
    pick(app, "Monthly")
    form.tab(form.key("screen only"))
    app.screen.press("esc")
    app.park()
    time.sleep(0.4)
    report.shot(app.shot(), "turned-filled")
    app.save()
    held = {s.name: s for s in stored(path).values()}
    report.equal(
        "turned page: every entry is stored",
        [*(held[n].value for n in ("name", "when", "often")), held["agree"].on],
        ["Māia Zebra", "26/12/2026", "Monthly", True],
    )
    report.equal("turned page: and the total", str(number(held["total"].value)), "37.50")
    run.close(app)


# --- 7. a protected form -----------------------------------------------------
@scenario
def form_protected(run: Run) -> None:
    """A form that may be filled in but not edited."""
    report = run.report
    mask = protect.permissions_mask(
        changes=protect.ChangesAllowed.FORM_FILL, allow_print=True, allow_copy=True
    )
    path = made_form(
        run.work / "protected form.pdf",
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="made-up owner",
        permissions=mask,
    )
    app = run.open(path)
    form = Form(app, path)
    report.check("the Edit button is greyed out", not app.tool("Edit mode").enabled)
    app.screen.press("ctrl+e")
    time.sleep(0.5)
    markup = uia.find(app.hwnd, "Markup", type="Text", exact=True, timeout=2)
    report.check("and Ctrl+E does nothing", markup is not None)
    form.click(form.key("name"))
    app.screen.type("Māia Zebra")
    form.click(form.key("qty"))
    app.screen.type("3")
    form.tab(form.key("price"))
    app.screen.type("12.50")
    app.screen.press("enter")
    time.sleep(0.5)
    app.screen.click(*middle(form.place(form.key("sign here"))))
    said = form.explains("Use File > Unlock document.")
    report.check("the signature box explains instead of signing", said)
    signing = [w for w in app.windows() if winput.window_title(w) == "Sign document"]
    report.equal("and no Sign window opened", signing, [])
    report.shot(app.shot(), "signature-box")
    app.save()
    held = by_name(path)
    report.equal("the entry is in the file", held["name"], "Māia Zebra")
    report.equal("and the total", str(number(held["total"])), "37.50")
    with PdfDocument.open(path) as doc:
        report.check("still protected", doc.is_protected)
        report.check("still not editable", not doc.permissions.can_modify)
        report.check("still fillable", doc.form_lock_reason() is None)
    run.close(app)
    app = run.open(path)
    form = Form(app, path)
    seen = form.click(form.key("name")).value
    report.equal("opened again, the app shows it", seen, "Māia Zebra")
    app.screen.press("esc")
    run.close(app)


# --- 8. click to sign --------------------------------------------------------
PURPLE = (150, 0, 200)


def signature_picture(path: Path) -> None:
    """A purple squiggle on a see-through background."""
    from PIL import ImageDraw

    image = winput.Image.new("RGBA", (900, 240), (0, 0, 0, 0))
    points = [(40 + i * 20, 120 + (80 if i % 2 else -80)) for i in range(41)]
    ImageDraw.Draw(image).line(points, fill=(*PURPLE, 255), width=14)
    image.save(path)


def purple(image: np.ndarray) -> int:
    return int((np.abs(image.astype(int) - PURPLE).max(axis=2) < 40).sum())


@scenario
def form_signing(run: Run) -> None:
    """Click the tax form's own signature box and sign in it, twice over."""
    report = run.report
    if (path := sample(run, TAX)) is None:
        return
    signer, password = "Zebra Testperson", "made-up 4417"
    app = run.open(path)
    form = Form(app, path)
    fill_tax_form(form)
    app.save()
    filled, before = path.read_bytes(), stored(path)

    manager = make_certificate(run, app, signer, password, run.work / "made-up.p12")
    picture = run.work / "made-up signature.png"
    signature_picture(picture)
    app.screen.click(*uia.find(manager, "Add", type="Button").centre)
    adding = app.wait_window("Add signature")
    time.sleep(0.4)
    fill(app, adding, "Name:", signer)
    fill(app, adding, "Signature image:", str(picture))
    answer(app, adding, "OK")
    report.shot(app.shot(), "signature-added")
    answer(app, manager, "Close")

    for with_picture in (False, True):
        what = "with a picture" if with_picture else "without a picture"
        signed = run.work / f"tax signed {what}.pdf"
        app.screen.click(*middle(form.place(form.key("Signature1"))))
        dialog = app.wait_window("Sign document")
        time.sleep(0.5)
        if with_picture:
            app.screen.click(*uia.find(dialog, type="ComboBox", timeout=5).centre)
            time.sleep(0.5)
            pick(app, signer)
        fill(app, dialog, "Password:", password)
        report.shot(app.shot(), f"sign-window-{what}")
        answer(app, dialog, "Sign")
        app.file_dialog("Save signed copy as", signed)
        notice = app.wait_window("Signed with a self-signed certificate", timeout=20)
        answer(app, notice, "OK")
        report.check(f"{what}: the signed copy opened", signed.name in app.title, app.title)
        check_signed(report, what, signed, before, signer, with_picture)
        report.check(f"{what}: the form it came from is untouched", path.read_bytes() == filled)

        copy = Form(app, signed)
        report.shot(app.shot(), f"signed-{what}")
        for name in ("First Name", "Tax Code", "Signature1", "RESET FORM"):
            app.screen.click(*middle(copy.place(copy.key(name))))
            locked = copy.explains(forms.SIGNED_REASON) and copy.open_box() is None
            report.check(f"{what}: clicking {name} only says it is locked", locked)
            copy.click_away()  # the next note must be a new one
        report.shot(app.shot(), f"locked-{what}")
        report.check(f"{what}: nothing was changed", not app.dirty)
        app.open_file(path)  # back to the form, still open in its own tab
        form.show(0)
    run.close(app)


def check_signed(report: Report, what: str, signed: Path, before, signer: str, picture) -> None:
    data = signed.read_bytes()
    results = verify_pdf_signatures(data)
    names = [r.field_name for r in results]
    report.equal(f"{what}: signed in the form's own box", names, ["Signature1"])
    good = [r.intact and r.valid and not r.tampered and r.signer_name == signer for r in results]
    report.check(f"{what}: the signature is valid", good == [True], results)
    report.check(f"{what}: and covers the whole file", signatures_cover_file(data))
    report.equal(f"{what}: every entry is still there", tax_entries(signed), TAX_ENTRIES)
    held = stored(signed)
    report.equal(f"{what}: no box was added", len(held), len(before))
    was, now = (
        next(s.box for s in boxes.values() if s.name == "Signature1") for boxes in (before, held)
    )
    report.near(f"{what}: and the box did not move", now, was, 0.5)
    x0, y0, x1, y1 = (round(v * 2) for v in was)
    drawn = render(signed, dpi=144)[y0:y1, x0:x1]
    ink = int((drawn.min(axis=2) < 140).sum())
    report.check(f"{what}: something is drawn in the box", ink > 100, ink)
    if picture:
        report.check(f"{what}: it is the picture", purple(drawn) > 200, purple(drawn))
    else:
        report.equal(f"{what}: it is not the picture", purple(drawn), 0)
