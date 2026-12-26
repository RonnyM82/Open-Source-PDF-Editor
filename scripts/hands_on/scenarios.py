"""The hands-on scenarios. Each opens the packaged app on copies of files.

Add one by writing a function that takes a ``Run`` and decorating it with
``@scenario``; it is then available to ``hands_on.ps1 -Only name``.
"""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pymupdf
import uia
import winput
from app import (
    FreezeWatch,
    NotFound,
    PageMap,
    PdfEditor,
    default_printer,
    print_to_pdf,
)
from checks import (
    Report,
    annotations,
    changed_outside,
    content_text,
    grow,
    images,
    ink_box,
    load,
    marks_apart,
    render,
    unlike,
    without_a_patch,
    words,
)
from winput import Screen, screenshot, user32, wait_until

from pdfcore.document import PdfDocument
from pdfcore.signing import load_pkcs12_signer, signatures_cover_file, verify_pdf_signatures
from pdfcore.textedit import Paragraph

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS: dict[str, Callable[[Run], None]] = {}


def scenario(function: Callable[[Run], None]) -> Callable[[Run], None]:
    SCENARIOS[function.__name__] = function
    return function


@dataclass
class Run:
    """What a scenario works with."""

    screen: Screen
    report: Report
    exe: Path
    work: Path  # this scenario's own folder of file copies
    home: Path
    editors: list[PdfEditor] = field(default_factory=list)

    def copy(self, sample: str, name: str | None = None) -> Path:
        source = ROOT / "samples" / sample
        target = self.work / (name or source.name)
        shutil.copyfile(source, target)
        return target

    def open(self, *files: Path, fresh: bool = True) -> PdfEditor:
        editor = PdfEditor(self.screen, self.exe, list(files), self.home, fresh=fresh)
        editor.report = self.report
        self.editors.append(editor)
        return editor

    def close(self, editor: PdfEditor, discard: bool = False) -> None:
        """Close like a person, then judge the exit and the diagnostics log."""
        code = editor.close(discard)
        self.report.check("the app closed cleanly", code == 0, f"exit code {code}")
        problems = editor.log_problems()
        self.report.check("nothing went wrong in the diagnostics log", not problems, problems or "")
        log = self.report.out / f"diagnostics-{self.report.scenario}.log"
        log.write_text(editor.log_text(), encoding="utf-8")


# --- shared steps ----------------------------------------------------------
def paragraph(path: Path, starts: str, page: int = 0) -> Paragraph:
    """The text block beginning with ``starts``, as the app itself groups it."""
    with PdfDocument.open(path) as doc:
        for para in doc.paragraphs(page):
            if para.text.replace("\xa0", " ").startswith(starts):
                return para
    raise NotFound(f"no text {starts!r} in {path.name}")


def middle(box) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def open_editor(app: PdfEditor, at: tuple[float, float]) -> uia.Element:
    """Double-click text on the page and wait for the in-place editor."""
    app.screen.double_click(*at)
    editor = uia.find(app.hwnd, cls="ParagraphEditorOverlay", timeout=5)
    if editor is None:
        raise NotFound("the in-place editor did not open")
    time.sleep(0.2)
    return editor


def commit(app: PdfEditor) -> None:
    app.screen.press("ctrl+enter")
    if not wait_until(
        lambda: uia.find(app.hwnd, cls="ParagraphEditorOverlay", timeout=0) is None, 10
    ):
        raise NotFound("the in-place editor did not close")
    time.sleep(0.5)
    if message := app.message():
        raise NotFound(f"the app refused the edit: {message}")


def retype(app: PdfEditor, page: PageMap, box, text: str) -> None:
    """Replace a whole block of text. Empty ``text`` deletes it."""
    open_editor(app, page.to_screen(*middle(box)))
    app.screen.press("ctrl+a")
    if text:
        app.screen.type(text)
    else:
        app.screen.press("delete")
    commit(app)


def search(app: PdfEditor, text: str) -> str:
    """Ctrl+F, type, and read the count the search bar shows."""
    app.screen.focus(app.hwnd)
    app.screen.press("ctrl+f")
    app.screen.press("ctrl+a")
    app.screen.type(text)
    time.sleep(1.0)
    label = uia.find(app.hwnd, type="Text", id="search_count", timeout=3)
    return label.name if label else "(no count shown)"


def page_picture(app: PdfEditor, page: PageMap):
    """The page as it is on the screen, with the pointer out of the way."""
    app.park()
    time.sleep(0.5)
    return screenshot(page.rect())


# --- 1. editing, deleting, saving, reopening, searching ----------------------
def edit_and_search(
    run: Run,
    sample: str,
    replace: tuple[str, str],
    append: tuple[str, str, str],
    empty: str,
    menu_delete: str,
    from_word: bool = False,
) -> None:
    """Replace one block, add to another, delete two (both ways), then check.

    ``replace`` is (start of the block, new text) and ``append`` is (start of the
    block, what to type at its end, how the saved text then reads there).
    ``empty`` and ``menu_delete`` name the blocks to delete, by emptying them in
    the editor and by right-click.
    """
    report = run.report
    path = run.copy(sample)
    if from_word:
        with load(path) as doc:
            creator = doc.metadata["creator"]
        report.check("the sample was exported from Word", "Word" in creator, creator)
    original = render(path)
    old_words = words(path)
    blocks = {key: paragraph(path, key) for key in (replace[0], append[0], empty, menu_delete)}
    app = run.open(path)
    app.edit_mode()
    page = app.page(path)
    retype(app, page, blocks[replace[0]].bbox, replace[1])
    open_editor(app, page.to_screen(*middle(blocks[append[0]].bbox)))
    app.screen.press("ctrl+end")
    app.screen.type(append[1])
    report.shot(app.shot(), "editor-open")
    commit(app)
    retype(app, page, blocks[empty].bbox, "")
    app.context(*page.to_screen(*middle(blocks[menu_delete].bbox)), "Delete text box")
    time.sleep(0.6)
    report.shot(app.shot(), "edited")
    report.check("the title shows unsaved changes", app.dirty, app.title)
    app.save()
    run.close(app)

    text = content_text(path)
    report.check("the new text is in the saved file", replace[1] in text)
    report.check("the added words are in the saved file", append[2] in text)
    for key in (replace[0], empty, menu_delete):
        gone = " ".join(blocks[key].text.replace("\xa0", " ").split())
        report.check(f"{key!r} is gone from the saved file", gone not in text)
    want = +old_words
    for key in (replace[0], empty, menu_delete):
        want.subtract(blocks[key].text.replace("\xa0", " ").split())
    want.update(replace[1].split())
    want.update(append[1].split())
    # An added word that touches the block's last word makes one word of two.
    got = words(path)
    odd = {w: (got[w], want[w]) for w in set(got) | set(want) if got[w] != want[w]}
    report.check("every other word is still there, once each", not odd, odd or "")
    now = render(path)
    boxes = [grow(blocks[key].bbox, 3) for key in blocks]
    boxes[0] = grow(paragraph(path, replace[1][:12]).bbox, 3)
    boxes.append(grow(blocks[replace[0]].bbox, 3))
    boxes.append(grow(paragraph(path, append[0][:12]).bbox, 3))
    stray = changed_outside(original, now, boxes)
    report.check("nothing else on the page changed", stray == 0, f"{stray} pixels")

    app = run.open(fresh=False)
    app.open_file(path)
    status = search(app, replace[1])
    report.equal("search finds the new text after reopening", status, "1 of 1")
    report.shot(app.shot(), "search-found")
    status = search(app, append[2])
    report.equal("search finds the added words", status, "1 of 1")
    gone = blocks[empty].text.replace("\xa0", " ").split("\n")[0].strip("• ").strip()
    status = search(app, gone)
    report.equal("search does not find the deleted text", status, "No matches")
    report.shot(app.shot(), "search-deleted")
    run.close(app)


@scenario
def edit_quote(run: Run) -> None:
    edit_and_search(
        run,
        "sample_quote.pdf",
        replace=("EFT Bank Payment", "Pay Zebra 7731"),
        append=("+61 2 5550 0100", " 5", "000 770 5"),
        empty="Customer Notes:",
        menu_delete="New Zealand",
    )


@scenario
def edit_word_links(run: Run) -> None:
    edit_and_search(
        run,
        "document_with_hyperlink.pdf",
        replace=("Tolerance: h6 default", "Tolerance rule Zebra 7731"),
        append=("Full family list", "Checked by hand 5520", "Checked by hand 5520"),
        empty="JU03 (wood working)",
        menu_delete="JF25UF-h6",
        from_word=True,
    )


@scenario
def edit_word_report(run: Run) -> None:
    edit_and_search(
        run,
        "Bortome-Darren Edit Bug.pdf",
        replace=("Tolerance: h6 default", "Tolerance rule Zebra 7731"),
        append=("Full family list", "Checked by hand 5520", "Checked by hand 5520"),
        empty="JU03 (wood working)",
        menu_delete="JF25UF-h6",
        from_word=True,
    )


@scenario
def edit_list(run: Run) -> None:
    """Bulleted text: a small edit is accepted, and emptying an item removes it."""
    report = run.report
    path = run.copy("sample_quote.pdf")
    original = run.work / "original.pdf"
    shutil.copy2(path, original)
    terms = paragraph(path, "• The above prices")
    last = paragraph(path, "• Quotation is valid")
    app = run.open(path)
    app.edit_mode()
    page = app.page(path)
    open_editor(app, page.to_screen(*middle(terms.bbox)))
    app.screen.press("ctrl+end")
    app.screen.press("backspace", times=len(" surcharge"))
    app.screen.press("ctrl+enter")
    time.sleep(0.8)
    refusal = app.message()
    report.check("shortening a bullet is accepted", not refusal, refusal)
    if refusal:
        report.shot(app.shot(), "refused")
        app.click("OK", type="Button")
    retype(app, page, last.bbox, "")
    app.save()
    report.shot(app.shot(), "emptied")
    text = content_text(path)
    listed = paragraph(path, "• The above prices").text.replace("\xa0", " ")
    wanted = terms.text.replace("\xa0", " ").removesuffix(" surcharge")
    report.equal("the list was saved with its last bullet shortened", listed, wanted)
    report.check("the emptied item is gone", "Quotation is valid for" not in text)
    # The line of capitals under the list starts and ends with two of its own.
    report.equal("emptying a bulleted item leaves no stray bullet", text.count("•"), 3 + 4)
    left = [round(paragraph(p, "• The above prices").bbox[0]) for p in (path, original)]
    report.equal("the bullets are where they were", left[0], left[1])
    run.close(app)


@scenario
def edit_punctuation(run: Run) -> None:
    """Dashes, curly quotes, macrons and the euro sign must survive an edit."""
    report = run.report
    path = run.copy("sample_quote.pdf")
    cell = paragraph(path, "C-Thru® Separator")
    old = " ".join(cell.text.split())
    added = "Tāmaki €5 “ok” – done"
    app = run.open(path)
    app.edit_mode()
    page = app.page(path)
    open_editor(app, page.to_screen(*middle(cell.bbox)))
    app.screen.press("ctrl+end")
    app.screen.type(" " + added)
    report.shot(app.shot(), "typed")
    commit(app)
    app.save()
    report.shot(app.shot(), "saved")
    text = content_text(path)
    report.check("the cell's own dashes and quotes are unchanged", old in text, text[-1100:][:330])
    report.check("typed macrons, euro, quotes and dash were saved", added in text)
    run.close(app)


# --- Word's square bullets --------------------------------------------------------
def word_bullets(path: Path, items: tuple[str, ...], mapped: bool) -> None:
    """A list with Wingdings squares, written into the file the way Word does.

    ``mapped`` says what the symbol means (U+F0A7), as newer files do. Without
    that a reader sees the code itself, which is a section sign in other fonts.
    """
    fonts = Path(r"C:\Windows\Fonts")
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.insert_font("Body", fontfile=str(fonts / "calibri.ttf"))
        page.insert_text((72, 80), "Zebra heading", fontname="Body", fontsize=14)
        page.clean_contents()

        def new(body: str, data: bytes | None = None) -> int:
            xref = doc.get_new_xref()
            doc.update_object(xref, body)
            if data is not None:
                doc.update_stream(xref, data)
            return xref

        file = new("<<>>", (fonts / "wingding.ttf").read_bytes())
        about = new(
            "<</Type/FontDescriptor/FontName/ABCDEE+Wingdings/Flags 4"
            "/FontBBox[0 -211 1359 899]/ItalicAngle 0/Ascent 898/Descent -210"
            f"/CapHeight 898/StemV 80/FontFile2 {file} 0 R>>"
        )
        meaning = ""
        if mapped:
            cmap = (
                b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
                b"/CMapName /X def /CMapType 2 def\n"
                b"1 begincodespacerange <00> <FF> endcodespacerange\n"
                b"1 beginbfchar <A7> <F0A7> endbfchar\nendcmap end end"
            )
            meaning = f"/ToUnicode {new('<<>>', cmap)} 0 R"
        font = new(
            "<</Type/Font/Subtype/TrueType/BaseFont/ABCDEE+Wingdings/FirstChar 167"
            f"/LastChar 167/Widths[458]/FontDescriptor {about} 0 R{meaning}>>"
        )
        doc.xref_set_key(page.xref, "Resources/Font/Sym", f"{font} 0 R")
        for i, item in enumerate(items):
            y = 200 + i * 15
            last = page.get_contents()[-1]
            square = f"\nq BT /Sym 11 Tf 1 0 0 1 90 {842 - y} Tm <A7> Tj ET Q\n"
            doc.update_stream(last, doc.xref_stream(last) + square.encode())
            page.insert_text((108, y), item, fontname="Body", fontsize=11)
        doc.save(path, garbage=4, deflate=True)


BULLET_DPI = 720  # a bullet is only 3 points across


def bullet_at(path: Path, y: float, x: float = 90.0) -> np.ndarray:
    """The picture of whatever is drawn where a bullet on baseline ``y`` goes."""
    page = render(path, dpi=BULLET_DPI)
    box = (x - 3, y - 11, x + 14, y + 4)
    left, top, right, bottom = (round(v * BULLET_DPI / 72) for v in box)
    return page[top:bottom, left:right]


def is_square(picture: np.ndarray, like: np.ndarray) -> bool:
    """One solid square and nothing else, about the size and place of ``like``.

    The app may write the symbol in another font, so its size may differ by a
    third and its middle by 2.5 points. A round bullet has no corners; a section
    sign, or text printed over the square, is not solid.
    """
    dark = picture.min(axis=2) < 128
    if dark.sum() < 100:
        return False
    x0, y0, x1, y1 = ink_box(picture)
    a0, b0, a1, b1 = ink_box(like)
    wide, high, usual = x1 - x0, y1 - y0, (a1 - a0 + b1 - b0) / 2
    even = 0.75 < wide / high < 1.33 and 0.67 < (wide + high) / 2 / usual < 1.5
    slack = 2.5 * BULLET_DPI / 72
    placed = abs(x0 + x1 - a0 - a1) / 2 < slack and abs(y0 + y1 - b0 - b1) / 2 < slack
    ink, w, h = dark[y0:y1, x0:x1], max(2, wide // 8), max(2, high // 8)
    corners = min(c.mean() for c in (ink[:h, :w], ink[:h, -w:], ink[-h:, :w], ink[-h:, -w:]))
    return bool(even and placed and ink.mean() > 0.85 and corners > 0.4)


def left_of(path: Path, starts: str) -> tuple[float, float]:
    """Where the line of text beginning with ``starts`` begins (x, baseline)."""
    with PdfDocument.open(path) as doc:
        for span in doc.text_spans(0):
            if span.text.replace("\xa0", " ").startswith(starts):
                return span.origin
    raise NotFound(f"no line {starts!r} in {path.name}")


def box_of(path: Path, words: str) -> tuple[tuple[float, float], list[str]]:
    """A point where the app picks the text box holding ``words``, and that
    box's lines. Boxes of tightly set lines overlap; the app takes the smaller."""
    with PdfDocument.open(path) as doc:
        boxes = doc.paragraphs(0)
    lines = {id(b): b.text.replace("\xa0", " ").split("\n") for b in boxes}
    box = next(b for b in boxes if any(words in t for t in lines[id(b)]))
    x = box.bbox[2] - 20

    def area(b: Paragraph) -> float:
        return (b.bbox[2] - b.bbox[0]) * (b.bbox[3] - b.bbox[1])

    others = [
        b.bbox
        for b in boxes
        if b is not box and b.bbox[0] <= x <= b.bbox[2] and area(b) <= area(box) + 200
    ]
    heights = np.arange(box.bbox[1] + 1, box.bbox[3] - 1, 0.5)
    free = [y for y in heights if not any(o[1] - 1 <= y <= o[3] + 1 for o in others)]
    if not free:
        raise NotFound(f"a point only in the box of {words!r}")
    return (x, float(free[len(free) // 2])), lines[id(box)]


@scenario
def edit_word_bullet(run: Run) -> None:
    """A line with a Wingdings bullet can be edited and moved, and stays square."""
    report = run.report
    items = tuple(f"Zebra {n} item on the list" for n in ("first", "second", "third"))
    baselines = (200.0, 215.0, 230.0)
    for name, mapped in (("mapped", True), ("unmapped", False)):
        path = run.work / f"word bullets {name}.pdf"
        word_bullets(path, items, mapped)
        square = bullet_at(path, baselines[1])
        blank = bullet_at(path, 500.0)
        knows = is_square(square, square) and not is_square(blank, square)
        report.check(f"{name}: this check knows a square", knows)
        app = run.open(path)
        app.edit_mode()
        page = app.page(path)

        spot, lines = box_of(path, "Zebra second")
        open_editor(app, page.to_screen(*spot))
        app.screen.press("ctrl+home")
        app.screen.press("down", times=next(i for i, t in enumerate(lines) if "second" in t))
        app.screen.press("end")
        app.screen.press("backspace", times=len(" the list"))
        report.shot(app.shot(), f"{name}-editor")
        app.screen.press("ctrl+enter")
        time.sleep(0.8)
        refusal = app.message()
        report.check(f"{name}: the edit is accepted", not refusal, refusal)
        if refusal:
            app.click("OK", type="Button")
            app.screen.press("esc")
        else:
            app.save()
        report.shot(app.shot(), f"{name}-edited")
        text = content_text(path)
        shorter = "Zebra second item on"
        report.check(f"{name}: the shorter text was saved", f"{shorter} the" not in text, text)
        report.near(f"{name}: it starts where it did", left_of(path, shorter), (108, 215), 0.6)
        kept = [is_square(bullet_at(path, y), square) for y in baselines]
        report.equal(f"{name}: after the edit all three bullets are squares", kept, [True] * 3)

        # A list may be one box, and then it moves as one.
        spot, lines = box_of(path, "Zebra third")
        names = [f"Zebra {n}" for n in ("first", "second", "third")]
        before = [left_of(path, n) for n in names]
        goes = [any(n in t for t in lines) for n in names]
        click_then_drag(
            app,
            page.to_screen(*spot),
            page.to_screen(*spot),
            page.to_screen(spot[0] + 60, spot[1] + 200),
        )
        refusal = app.message()
        report.check(f"{name}: the move is accepted", not refusal, refusal)
        if refusal:
            app.click("OK", type="Button")
        else:
            app.save()
        report.shot(app.shot(), f"{name}-moved")
        for item, (x, y), moves in zip(names, before, goes, strict=True):
            now_x, now_y = left_of(path, item)
            went = (now_x - x, now_y - y)
            want = (60, 200) if moves else (0, 0)
            report.near(f"{name}: {item} is where it should be", went, want, _DRAG_TOLERANCE)
            own = is_square(bullet_at(path, now_y, 90 + went[0]), square)
            report.check(f"{name}: {item} has its square beside it", own)
            if moves:
                left_behind = is_square(bullet_at(path, y), square)
                report.check(f"{name}: and left none behind", not left_behind)
        run.close(app, discard=app.dirty)


# --- 2. text under a comment ---------------------------------------------------
@scenario
def under_comment(run: Run) -> None:
    report = run.report
    path = run.copy("sample_quote.pdf")
    terms = paragraph(path, "• The above prices")
    payment = paragraph(path, "EFT Bank Payment")
    notes = {"Wattle note 8842": (110, 503), "Banksia note 6619": (62, 166)}
    app = run.open(path)
    page = app.page(path)
    for text, spot in notes.items():  # comments are allowed without edit mode
        app.menu("Annotate", "Insert comment")
        app.screen.click(*page.to_screen(*spot))
        if uia.find(app.hwnd, cls="ParagraphEditorOverlay") is None:
            raise NotFound("the comment editor did not open")
        app.screen.type(text)
        commit(app)
    app.save()
    placed = annotations(path)
    report.equal("both comments were saved", sorted(a["text"] for a in placed), sorted(notes))
    for note, block in zip(placed, (terms, payment), strict=True):
        over = pymupdf.Rect(note["rect"]).intersects(pymupdf.Rect(block.bbox))
        report.check(f"{note['text']!r} really covers part of the text", over)
    report.shot(app.shot(), "covered")

    app.edit_mode()
    page = app.page(path)
    app.context(*page.to_screen(terms.bbox[0] + 30, middle(terms.bbox)[1]), "Delete text box")
    time.sleep(0.6)
    open_editor(app, page.to_screen(payment.bbox[0] + 15, middle(payment.bbox)[1]))
    app.screen.press("ctrl+end")
    app.screen.press("backspace", times=len("Payment"))
    app.screen.type("refund")
    commit(app)
    report.shot(app.shot(), "deleted")
    app.save()
    text = content_text(path)
    report.check("the text under the first comment is gone", "above prices" not in text)
    report.check("the edit under the second comment was saved", "EFT Bank refund" in text)
    for note in notes:
        copied = any(word in text for word in note.split() if word != "note")
        report.check(f"the words of {note!r} are not in the page's own text", not copied)
    after = annotations(path)
    report.equal("both comments are still there", [a["text"] for a in after], list(notes))
    for old, new in zip(placed, after, strict=True):
        report.near(f"{old['text']!r} did not move", new["rect"], old["rect"], 0.6)
    run.close(app)

    # The same with a note made by another program.
    path = run.work / "other-note.pdf"
    doc = pymupdf.open()
    sheet = doc.new_page()
    sheet.insert_text((72, 100), "Delete this sentence that runs well past the note", fontsize=14)
    sheet.insert_text((72, 160), "Leave this one alone", fontsize=14)
    note = sheet.add_freetext_annot((220, 84, 330, 110), "Kauri 3307", fontsize=10)
    note.set_info(title="Another program", subject="Text Box")
    note.update()
    doc.save(path)
    doc.close()
    placed = annotations(path)
    app = run.open(path, fresh=False)
    app.edit_mode()
    page = app.page(path)
    app.context(*page.to_screen(100, 96), "Delete text box")
    time.sleep(0.6)
    report.shot(app.shot(), "other-program")
    app.save()
    text = content_text(path)
    report.equal("only the chosen sentence went", text, "Leave this one alone")
    after = annotations(path)
    report.equal(
        "the other program's note survived",
        [(a["type"], a["text"]) for a in after],
        [("FreeText", "Kauri 3307")],
    )
    if after:
        report.near("and stayed where it was", after[0]["rect"], placed[0]["rect"], 0.6)
    run.close(app)


# --- 3. images -----------------------------------------------------------------
_QUADRANTS = {"red": (220, 30, 30), "green": (30, 170, 60), "blue": (30, 60, 220)}


def picture_file(path: Path, width: int, height: int) -> None:
    """Red, green / blue, yellow quarters: any turn or flip shows."""
    image = winput.Image.new("RGB", (width, height), (240, 210, 40))
    half = (width // 2, height // 2)
    image.paste(_QUADRANTS["red"], (0, 0, *half))
    image.paste(_QUADRANTS["green"], (half[0], 0, width, half[1]))
    image.paste(_QUADRANTS["blue"], (0, half[1], half[0], height))
    image.save(path)


def quarters(path: Path, box) -> str:
    """The colours at the four quarters of ``box``, e.g. 'rgby'."""
    pixels = render(path)
    x0, y0, x1, y1 = box
    letters = []
    for fx, fy in ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)):
        r, g, b = pixels[round((y0 + (y1 - y0) * fy) * 2), round((x0 + (x1 - x0) * fx) * 2)]
        letters.append("y" if r > 180 and g > 150 else "r" if r > 150 else "g" if g > 120 else "b")
    return "".join(letters)


def click_then_drag(app: PdfEditor, select, start, end) -> None:
    """Select, wait out the double-click time (that would replace), drag."""
    app.screen.click(*select)
    time.sleep(0.9)
    app.screen.drag(start, end)
    time.sleep(0.6)


# The app reads the pointer in whole logical pixels, about 1 pt each at the zoom
# these pages open at, and a drag has two ends.
_DRAG_TOLERANCE = 1.5


def image_steps(run: Run, name: str, box, keep: bool) -> None:
    report = run.report
    picture = run.work / f"{name}.png"
    picture_file(picture, 400, 240)
    path = run.work / f"{name}.pdf"
    doc = pymupdf.open()
    sheet = doc.new_page()
    sheet.insert_image(box, filename=str(picture), keep_proportion=keep)
    sheet.insert_text((72, 700), "Text that must stay put")
    doc.save(path)
    doc.close()
    start = images(path)[0]
    width, height = start[2] - start[0], start[3] - start[1]
    report.check(
        f"{name}: the starting picture is as intended",
        abs(width / height - 400 / 240) < 0.02 if keep else abs(width / height - 400 / 240) > 0.5,
        f"shown {width:.0f} x {height:.0f}",
    )
    app = run.open(path)
    app.edit_mode()
    page = app.page(path)

    cx, cy = middle(start)
    here, there = page.to_screen(cx, cy), page.to_screen(cx + 90, cy + 140)
    click_then_drag(app, here, here, there)
    app.save()
    moved = images(path)[0]
    want = (start[0] + 90, start[1] + 140, start[2] + 90, start[3] + 140)
    report.near(f"{name}: moved by what was dragged, same size", moved, want, _DRAG_TOLERANCE)
    report.equal(f"{name}: the picture is the same way up", quarters(path, moved), "rgby")
    report.shot(app.shot(), f"{name}-moved")

    corner = (moved[2] - 4, moved[3] - 4)
    target = (moved[0] + width * 1.5, moved[1] + height * 1.5)
    click_then_drag(
        app, page.to_screen(*middle(moved)), page.to_screen(*corner), page.to_screen(*target)
    )
    app.save()
    bigger = images(path)[0]
    want = (moved[0], moved[1], *target)
    report.near(f"{name}: resized to 1.5 times, shape kept", bigger, want, _DRAG_TOLERANCE)
    report.equal(f"{name}: still the same way up", quarters(path, bigger), "rgby")

    app.context(*page.to_screen(*middle(bigger)), "Rotate 90° clockwise")
    time.sleep(0.8)
    app.save()
    turned = images(path)[0]
    mx, my = middle(bigger)
    w, h = bigger[2] - bigger[0], bigger[3] - bigger[1]
    want = (mx - h / 2, my - w / 2, mx + h / 2, my + w / 2)
    report.near(f"{name}: turned about its middle, shape kept", turned, want, 1.0)
    report.equal(f"{name}: turned clockwise", quarters(path, turned), "bryg")
    report.shot(app.shot(), f"{name}-turned")

    app.context(*page.to_screen(*middle(turned)), "Rotate 90° counter-clockwise")
    time.sleep(0.8)
    app.save()
    back = images(path)[0]
    report.near(f"{name}: turned back again", back, bigger, 1.0)
    report.equal(f"{name}: and the right way up", quarters(path, back), "rgby")
    report.equal(f"{name}: still one picture", len(images(path)), 1)
    report.equal(f"{name}: the text stayed", content_text(path), "Text that must stay put")
    run.close(app)


@scenario
def image_normal(run: Run) -> None:
    image_steps(run, "normal", (100, 100, 250, 190), keep=True)


@scenario
def image_stretched(run: Run) -> None:
    image_steps(run, "stretched", (100, 100, 340, 160), keep=False)


_SPOTS = {  # three plain pictures: where they start and their colour
    "red": ((60.0, 60.0, 180.0, 180.0), (220, 30, 30)),
    "green": ((240.0, 60.0, 400.0, 140.0), (30, 170, 60)),
    "blue": ((60.0, 240.0, 160.0, 400.0), (30, 60, 220)),
}


@scenario
def picture_after_save(run: Run) -> None:
    """Delete a page, save, then move a picture: that one must move, not another.

    A save renumbers the pictures in the file. The app once kept the old
    numbers, and one of those can belong to a different picture afterwards.
    """
    report = run.report
    path = run.work / "three-pictures.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((60, 90), "Zebra page to delete")
    sheet = doc.new_page()
    for name, (box, colour) in _SPOTS.items():
        picture = run.work / f"{name}.png"
        size = (round(box[2] - box[0]) * 2, round(box[3] - box[1]) * 2)
        winput.Image.new("RGB", size, colour).save(picture)
        sheet.insert_image(box, filename=str(picture))
    doc.save(path)
    doc.close()

    trial = run.work / "trial.pdf"
    shutil.copyfile(path, trial)
    with PdfDocument.open(trial) as copy:
        copy.delete([0])
        before = [i.xref for i in copy.images(0)]
        copy.save_in_place()
        after = [i.xref for i in copy.images(0)]
    confusable = [n for n, number in enumerate(before) if number in after[:n] + after[n + 1 :]]
    report.check("this file could catch the fault", confusable, f"{before} became {after}")
    order = list(_SPOTS)
    # Move one whose old number belongs to another picture after the save.
    chosen = order[confusable[0]] if confusable else order[0]

    app = run.open(path)
    app.edit_mode()
    app.screen.press("ctrl+delete")
    time.sleep(0.8)
    page = app.page(path, 1)
    here = page.to_screen(*middle(_SPOTS[chosen][0]))
    app.screen.click(*here)  # the app now knows the pictures by number
    time.sleep(0.6)
    app.save()
    with load(path) as saved:
        report.equal("the first page is gone from the file", saved.page_count, 1)
    click_then_drag(app, here, here, (here[0] + 150 * page.zoom, here[1] + 330 * page.zoom))
    app.save()
    report.shot(app.shot(), "moved")
    pixels = render(path)
    placed = images(path)
    report.equal("still three pictures", len(placed), 3)
    for name, (box, colour) in _SPOTS.items():
        dx, dy = (150, 330) if name == chosen else (0, 0)
        want = (box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy)
        report.check(
            f"the {name} one is where it belongs" + (" (moved)" if dx else ""),
            any(max(abs(g - w) for g, w in zip(b, want, strict=True)) < 1.5 for b in placed),
            placed,
        )
        x, y = middle(want)
        report.near(f"and it is {name}", pixels[round(y * 2), round(x * 2)], colour, 6)
    run.close(app)


# --- 4. undo and redo --------------------------------------------------------------
@scenario
def undo_redo(run: Run) -> None:
    report = run.report
    path = run.copy("sample_quote.pdf")
    original = run.work / "untouched.pdf"
    shutil.copyfile(path, original)
    app = run.open(path)
    app.edit_mode()
    page = app.page(path)
    looks = [page_picture(app, page)]

    def step() -> None:
        app.screen.press("esc")
        looks.append(page_picture(app, page))

    retype(app, page, paragraph(path, "EFT Bank Payment").bbox, "Pay Zebra 7731")
    step()
    app.context(*page.to_screen(*middle(paragraph(path, "• The above").bbox)), "Delete text box")
    time.sleep(0.6)
    step()
    logo = images(path)[0]
    spot = middle(logo)
    click_then_drag(
        app, page.to_screen(*spot), page.to_screen(*spot), page.to_screen(spot[0], spot[1] + 150)
    )
    step()
    app.menu("Annotate", "Highlight text")
    name = paragraph(path, "Quotation:").bbox
    app.screen.drag(
        page.to_screen(name[0] - 3, name[1] - 1), page.to_screen(name[2] + 3, name[3] + 1)
    )
    app.screen.press("esc")
    step()
    for i in range(1, len(looks)):
        report.check(f"step {i} changed the page", unlike(looks[i], looks[i - 1]) > 0.0005)
    app.save()
    finished = run.work / "finished.pdf"
    shutil.copyfile(path, finished)

    for i in range(len(looks) - 2, -1, -1):
        app.screen.press("ctrl+z")
        time.sleep(0.8)
        seen = page_picture(app, page)
        differs = unlike(seen, looks[i])
        report.check(f"undo back to step {i} looks as it did", differs < 0.0002, f"{differs:.5f}")
    report.check("undoing past a save marks the file unsaved", app.dirty)
    app.save()
    report.shot(app.shot(), "all-undone")
    report.equal("the saved file has the original words", words(path), words(original))
    stray = changed_outside(render(original), render(path), [])
    report.check("the saved file looks like the original", stray == 0, f"{stray} pixels")
    report.equal("and has no highlight", annotations(path), [])

    for i in range(1, len(looks)):
        app.screen.press("ctrl+y")
        time.sleep(0.8)
        differs = unlike(page_picture(app, page), looks[i])
        report.check(f"redo to step {i} looks as it did", differs < 0.0002, f"{differs:.5f}")
    app.save()
    report.shot(app.shot(), "all-redone")
    stray = changed_outside(render(finished), render(path), [])
    report.check("the redone file looks like the first one", stray == 0, f"{stray} pixels")
    report.equal("with the same words", words(path), words(finished))
    report.equal("and the highlight", [a["type"] for a in annotations(path)], ["Highlight"])
    run.close(app)


# --- 5. the window -------------------------------------------------------------------
@scenario
def window(run: Run) -> None:
    report, screen = run.report, run.screen
    path = run.copy("sample_cad_drawing.pdf")
    app = run.open(path)
    page = app.page(path)
    sizes = set()

    def note_size() -> None:
        sizes.add(winput.window_rect(app.hwnd))

    def settled(what: str) -> None:
        """After each kind of change the window must answer and show the page."""
        time.sleep(0.8)
        answer = winput.response_ms(app.hwnd)
        report.check(f"answers after {what}", answer is not None and answer < 1000, answer)

    def title_bar() -> tuple[int, int]:
        left, top, right, _b = winput.window_rect(app.hwnd)
        return (left + right) // 2, top + 30

    with FreezeWatch(app.hwnd) as watch:
        for fit in ("ctrl+0", "ctrl+1"):  # fit page, fit width (scroll bars)
            screen.press(fit)
            left, top, right, bottom = winput.window_rect(app.hwnd)
            corner = (right - 16, bottom - 16)
            screen.drag_path(
                [corner]
                + [
                    (corner[0] - dx, corner[1] - dy)
                    for dx, dy in ((1500, 200), (300, 900), (1700, 1000), (60, 40), (1200, 500))
                ]
                + [corner],
                midway=note_size,
            )
            settled(f"dragging the corner about ({fit})")
            note_size()
        report.check("the corner drag really resized the window", len(sizes) > 1, len(sizes))

        left, top, right, bottom = winput.window_rect(app.hwnd)
        edge = (left + 15, (top + bottom) // 2)
        screen.drag_path([edge, (edge[0] + 700, edge[1]), (edge[0] + 50, edge[1]), edge])
        settled("dragging the left edge")

        handle = app.find(cls="QSplitterHandle", type="Thumb").centre
        for reach in (900, 1300):
            screen.drag_path([handle, (handle[0] + reach, handle[1]), (handle[0] + 80, handle[1])])
            wide = app.find(cls="QSplitterHandle", type="Thumb").centre
            screen.drag(wide, handle)
        moved = app.find(cls="QSplitterHandle", type="Thumb").centre
        report.check("the thumbnail divider follows the pointer", abs(moved[0] - handle[0]) < 60)
        settled("dragging the thumbnail divider")

        for _ in range(6):
            screen.double_click(*title_bar())
            time.sleep(0.35)
        for name in ("Maximise", "Restore") * 4:
            app.click(name, type="Button", timeout=4)
            time.sleep(0.25)
        report.check("the window is back to normal size", not user32.IsZoomed(app.hwnd))
        settled("maximising and restoring")

        # Windows may offer to fill the other half after a snap; Esc closes it.
        screen.allowed_shell = {("explorer.exe", "XamlExplorerHostIslandWindow")}
        # An opposite arrow first takes a snapped window back to where it was.
        normal = winput.window_rect(app.hwnd)
        wide, high = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        left_half, right_half = (0, 0, wide // 2, high), (wide // 2, 0, wide, high)
        full = (0, 0, wide, high)
        for key, want in (
            ("left", left_half),
            ("right", normal),
            ("right", right_half),
            ("left", normal),
            ("up", full),
            ("down", normal),
            ("down", None),  # minimised
        ):
            screen.press(f"win+{key}")
            time.sleep(0.8)
            got = winput.window_rect(app.hwnd)
            if want is None:
                report.check(f"Win+{key} minimised it", user32.IsIconic(app.hwnd))
            else:
                # The taskbar and the invisible border account for the slack.
                off = max(abs(g - w) for g, w in zip(got[:3], want[:3], strict=True))
                report.check(f"Win+{key} put it at {want}", off < 40, got)
            if want == right_half:
                report.shot(screenshot(), "snapped")
            back_in_front(app)
        settled("Win+arrow snapping")

        # Drag by the title bar: to the top (maximise), away, to the side, away.
        width = user32.GetSystemMetrics(0)
        middle_y = user32.GetSystemMetrics(1) // 2
        for target in ((width // 2, 0), (0, middle_y), (width - 1, middle_y)):
            screen.drag(title_bar(), target, steps=30, settle=0.4)
            time.sleep(0.6)
            back_in_front(app)
            screen.drag(title_bar(), (width // 2, middle_y // 2), steps=20)
            screen.focus(app.hwnd)
        settled("docking with the mouse")
        screen.allowed_shell = set()

        for _ in range(6):
            app.menu("View", "Thumbnails")
        settled("hiding and showing the thumbnails")
    report.check("Windows never called it Not Responding", watch.hung == 0, watch.hung)
    report.check(
        "the slowest answer was under 2 seconds",
        watch.worst_ms < 2000,
        f"{watch.worst_ms:.0f} ms over {watch.samples} tries",
    )
    # The last drag left it hanging off the screen, where nobody can see the page.
    screen.press("win+up")
    report.check("it can still be maximised", wait_until(lambda: user32.IsZoomed(app.hwnd), 3))
    time.sleep(0.5)
    page = app.page(path)
    report.shot(app.shot(), "afterwards")
    seen = np.asarray(page_picture(app, page).convert("RGB"))
    seen = seen[3:-3, 3:-3]  # its outermost pixels can be the dark area around it
    drawn = render(path, dpi=150)
    report.equal("the page is drawn in full afterwards", marks_apart(seen, drawn), (0, 0))
    noticed = marks_apart(without_a_patch(seen), drawn)[0]
    report.check("a small missing piece would have been noticed", noticed > 0, noticed)
    run.close(app)


def back_in_front(app: PdfEditor) -> None:
    """Undo what a snap can do to the focus, and nothing else.

    Windows may put its picker for the other half in front (Esc closes it), or
    Win+Down may have minimised the app, which leaves someone else's window in
    front. Any other window there is a surprise, and the guard stops the run.
    """
    screen = app.screen
    if user32.IsIconic(app.hwnd):
        user32.ShowWindow(app.hwnd, 9)  # SW_RESTORE
        time.sleep(0.5)
    elif user32.GetForegroundWindow() != app.hwnd:
        screen.press("esc")
        time.sleep(0.4)
    screen.focus(app.hwnd)


# --- 6. the two dropdown buttons ------------------------------------------------------
def line_ends(path: Path, box) -> list[tuple[float, float]]:
    """(left, right) of each line of text inside ``box`` in the saved file.

    By place, not by text block: MuPDF puts right-aligned lines in blocks of
    their own, so asking for the block would leave some of them unmeasured.
    """
    with load(path) as doc:
        blocks = doc[0].get_text("dict")["blocks"]
    lines = [line["bbox"] for block in blocks for line in block.get("lines", [])]
    return [(x0, x1) for x0, y0, x1, y1 in lines if box[1] < (y0 + y1) / 2 < box[3]]


def spread(values) -> float:
    values = list(values)
    return max(values) - min(values)


@scenario
def dropdowns(run: Run) -> None:
    report = run.report
    path = run.copy("document_with_hyperlink.pdf")
    app = run.open(path)
    page = app.page(path)
    pick_from(app, "Highlighter colour", "Pink", "colours")
    app.screen.press("ctrl+shift+h")
    block = paragraph(path, "Tolerance").bbox
    app.screen.drag(
        page.to_screen(block[0] - 3, block[1] - 1), page.to_screen(block[2] + 3, block[3] + 1)
    )
    app.screen.press("esc")
    app.save()
    marks = annotations(path)
    # Bold and plain stretches of a line are marked separately.
    report.equal("only highlights were saved", {m["type"] for m in marks}, {"Highlight"})
    pink = (1, 64 / 255, 129 / 255)
    for mark in marks:
        report.near("in the pink that was picked", mark["stroke"], pink, 0.01)
    corners = [x for m in marks for x, _y in m["vertices"]]
    report.near("covering the line", (min(corners), max(corners)), (block[0], block[2]), 4)
    report.shot(app.shot(), "highlighted")
    pick_from(app, "Highlighter colour", "Green", "colours-again")
    app.menu("Annotate", "Highlight text")
    word = next(w for w in page_words(path) if w[4] == "working):")
    app.screen.click(*page.to_screen(*middle(word[:4])))
    app.screen.press("esc")
    app.save()
    both = annotations(path)
    report.equal("clicking a word added one more highlight", len(both), len(marks) + 1)
    report.near("in green", both[-1]["stroke"], (118 / 255, 1, 3 / 255), 0.01)
    report.near("the first is still pink", both[0]["stroke"], pink, 0.01)

    app.edit_mode()
    page = app.page(path)
    starts = "Full family list"
    box = paragraph(path, starts).bbox
    before = line_ends(path, box)
    report.equal("the paragraph has two lines", len(before), 2)
    report.check("the paragraph starts out aligned left", spread(x for x, _ in before) < 1, before)
    open_editor(app, page.to_screen(*middle(box)))
    pick_from(app, "Align ", "Align right", "alignments")
    report.shot(app.shot(), "editor-right")
    commit(app)
    app.save()
    after = line_ends(path, box)
    report.equal("and still two after aligning", len(after), 2)
    report.check(
        "saved with its lines flush on the right", spread(x for _, x in after) < 1.5, after
    )
    report.check("and no longer flush on the left", spread(x for x, _ in after) > 20, after)
    report.check("the right edge stayed in the column", abs(after[0][1] - before[0][1]) < 4)

    pick_from(app, "Align ", "Centre", "alignments-centre")
    app.menu("Edit", "Insert text")
    app.screen.click(*page.to_screen(120, 640))
    if uia.find(app.hwnd, cls="ParagraphEditorOverlay") is None:
        raise NotFound("the insert editor did not open")
    app.screen.type("Zebra\nA much longer second line")
    commit(app)
    app.save()
    report.shot(app.shot(), "centred")
    inserted = line_ends(path, paragraph(path, "Zebra").bbox)
    report.equal("the inserted text has two lines", len(inserted), 2)
    report.check("centred on each other", spread((a + b) / 2 for a, b in inserted) < 1.5, inserted)
    run.close(app)


def page_words(path: Path) -> list[tuple]:
    with load(path) as doc:
        return doc[0].get_text("words")


def pick_from(app: PdfEditor, button: str, option: str, shot: str) -> None:
    """Open a toolbar dropdown, photograph it, and choose."""
    app.screen.click(*app.tool(button).centre)
    item = app.popup_item(option)
    app.report.shot(app.shot(), shot)
    app.screen.click(*item.centre)
    time.sleep(0.4)


# --- 7. printing ------------------------------------------------------------------------
def mixed_pages(path: Path) -> None:
    """Upright, sideways and upright A4 pages, each with something to recognise."""
    doc = pymupdf.open()
    for number, (width, height) in enumerate(((595, 842), (842, 595), (595, 842)), 1):
        sheet = doc.new_page(width=width, height=height)
        sheet.insert_text((60, 90), f"Zebra page {number}", fontsize=30)
        sheet.draw_rect((60, 120, width - 60, 120 + 90 * number), fill=(0.2, 0.4, 0.8))
        sheet.draw_line((60, height - 60), (width - 60, height - 60), width=4)
    doc.save(path)


@scenario
def printing(run: Run) -> None:
    """File > Print to Microsoft Print to PDF, judged against the original."""
    report = run.report
    usual = default_printer()
    mixed = run.work / "mixed.pdf"
    mixed_pages(mixed)
    for path in (run.copy("sample_quote.pdf"), run.copy("sample_cad_drawing.pdf"), mixed):
        name = path.stem
        app = run.open(path)
        app.menu("File", "Print")
        own = app.wait_window("Print")
        time.sleep(0.4)
        app.screen.click(*uia.find(own, "Print", type="Button", exact=True).centre)
        out = run.work / f"{name}-printed.pdf"
        print_to_pdf(app, out, lambda image, name=name: report.shot(image, f"{name}-window"))
        app.wait_no_window("Print")
        with load(path) as want, load(out) as got:
            shapes = [
                ["sideways" if p.rect.width > p.rect.height else "upright" for p in doc]
                for doc in (got, want)
            ]
        report.equal(f"{name}: pages and which way round", *shapes)
        for page in range(min(len(s) for s in shapes)):
            printed, original = render(out, page, dpi=150), render(path, page, dpi=150)
            apart = marks_apart(printed, original)
            report.equal(f"{name} page {page + 1} looks like the original", apart, (0, 0))
            noticed = marks_apart(without_a_patch(printed), original)[0]
            report.check(
                f"{name}: a small missing piece would have been noticed", noticed > 0, noticed
            )
            report.shot(winput.Image.fromarray(printed), f"{name}-{page + 1}-printed")
        run.close(app)
    report.equal("the default printer is as it was", default_printer(), usual)


@scenario
def page_number(run: Run) -> None:
    """The box beside "/ 3" must show the page you are on, not just know it."""
    report = run.report
    path = run.work / "mixed.pdf"
    mixed_pages(path)
    app = run.open(path)
    app.screen.press("ctrl+0")
    pictures = []
    for number in (1, 2, 3):
        if number > 1:
            app.screen.press("pagedown")
        app.park()
        time.sleep(0.6)
        box = app.find(id="page_spin", type="Spinner")
        report.check(f"the box knows it is page {number}", box.value == str(number), box.value)
        left, top, right, bottom = box.rect
        image = screenshot((left + 6, top + 6, right - 6, bottom - 10))
        grey = np.asarray(image.convert("L")).astype(int)
        drawn = int((np.abs(grey - np.median(grey)) > 60).sum())
        report.check(f"and page {number} can be read in it", drawn > 40, f"{drawn} pixels of ink")
        pictures.append(image)
    report.shot(app.shot(), "page-3")
    report.check("the numbers look different", unlike(pictures[0], pictures[1]) > 0.005)
    run.close(app)


# --- 8. signing -------------------------------------------------------------------------
@scenario
def ctrl_delete(run: Run) -> None:
    """Ctrl+Delete takes a word while text is being edited, and a page otherwise."""
    report = run.report
    path = run.work / "three pages.pdf"
    mixed_pages(path)
    app = run.open(path)
    app.edit_mode()
    page = app.page(path)
    open_editor(app, page.to_screen(*middle(paragraph(path, "Zebra page 1").bbox)))
    app.screen.press("ctrl+home")
    app.screen.press("ctrl+delete")
    time.sleep(0.5)
    still = uia.find(app.hwnd, cls="ParagraphEditorOverlay", timeout=0) is not None
    report.check("the editor is still open", still)
    report.shot(app.shot(), "in-the-editor")
    commit(app)
    app.save()
    first = content_text(path)
    report.check("the first word is gone from the page", first == "page 1", first)
    with load(path) as doc:
        report.equal("and all three pages are still there", doc.page_count, 3)
    # The same keys with no editor open must still delete the page, or the
    # check above would pass on an app that ignores them.
    app.park()
    app.screen.press("ctrl+delete")
    time.sleep(1.0)
    if app.message():
        app.click("Yes", type="Button")
        time.sleep(0.6)
    app.save()
    with load(path) as doc:
        report.equal("with no editor open they delete the page", doc.page_count, 2)
    report.shot(app.shot(), "page-deleted")
    run.close(app)


def fill(app: PdfEditor, dialog: int, label: str, text: str) -> None:
    """Click a labelled box in one of the app's own dialogs and type in it."""
    caption = uia.find(dialog, label, type="Text", exact=True, timeout=5)
    if caption is None:
        raise NotFound(f"the {label!r} label")
    # Some labels do not name their box, so take the box beside the label.
    height = caption.centre[1]
    boxes = [
        e
        for e in uia.window(dialog).find_all("Edit")
        if e.rect[1] <= height <= e.rect[3] and e.rect[0] >= caption.rect[2]
    ]
    if not boxes:
        raise NotFound(f"the {label!r} box")
    box = min(boxes, key=lambda e: e.rect[0])
    app.screen.click(*box.centre)
    app.screen.press("ctrl+a")
    app.screen.type(text)
    time.sleep(0.2)


def answer(app: PdfEditor, dialog: int, button: str) -> None:
    app.screen.click(*uia.find(dialog, button, type="Button", exact=True, timeout=5).centre)
    time.sleep(0.6)


def make_certificate(
    run: Run, app: PdfEditor, signer: str, password: str, certificate: Path
) -> int:
    """Make a certificate in the signature manager and leave the manager open."""
    app.menu("Sign", "Manage signatures")
    manager = app.wait_window("Manage signatures")
    app.screen.click(*uia.find(manager, "Generate self-signed certificate", type="Button").centre)
    form = app.wait_window("Generate self-signed certificate")
    time.sleep(0.4)
    fill(app, form, "Name:", signer)
    fill(app, form, "Password:", password)
    fill(app, form, "Confirm password:", password)
    fill(app, form, "Save to:", str(certificate))
    run.report.shot(app.shot(), "certificate-form")
    answer(app, form, "OK")
    said = app.wait_window("Certificate created")
    answer(app, said, "OK")
    run.report.check("the certificate file was made", certificate.exists())
    run.report.check("and the password opens it", load_pkcs12_signer(certificate, password))
    return manager


@scenario
def signing(run: Run) -> None:
    """Make a certificate in the app, sign a copy with it, and verify the file."""
    report = run.report
    path = run.copy("sample_quote.pdf")
    original = path.read_bytes()
    signer, password = "Zebra Testperson", "made-up 4417"
    certificate, signed = run.work / "made-up.p12", run.work / "quote-signed.pdf"
    app = run.open(path)

    manager = make_certificate(run, app, signer, password, certificate)
    answer(app, manager, "Close")

    page = app.page(path)
    app.menu("Sign", "Place signature")
    report.shot(app.shot(), "ready-to-drag")
    if not uia.find(app.hwnd, "Drag where the signature should appear", type="Text", timeout=5):
        raise NotFound("the hint that says where to drag")
    spot = (320.0, 340.0, 520.0, 400.0)
    app.screen.drag(page.to_screen(*spot[:2]), page.to_screen(*spot[2:]))
    dialog = app.wait_window("Sign document")
    time.sleep(0.4)
    fill(app, dialog, "Password:", "not the password")
    answer(app, dialog, "Sign")
    report.check("a wrong password keeps the dialog open", app.wait_window("Sign document"))
    report.shot(app.shot(), "wrong-password")
    report.check("and nothing was signed", not signed.exists())
    fill(app, dialog, "Password:", password)
    fill(app, dialog, "Reason:", "Zebra trial")
    answer(app, dialog, "Sign")
    app.file_dialog("Save signed copy as", signed)
    notice = app.wait_window("Signed with a self-signed certificate", timeout=20)
    report.shot(app.shot(), "signed-notice")
    answer(app, notice, "OK")
    report.check("the signed copy opened", signed.name in app.title, app.title)
    banner = uia.find(app.hwnd, "Digitally signed by", type="Text", timeout=5)
    report.check("and says who signed it", banner and signer in banner.name, banner and banner.name)
    app.page(signed)
    report.shot(app.shot(), "signed")

    report.check("the file it was signed from is untouched", path.read_bytes() == original)
    data = signed.read_bytes()
    results = verify_pdf_signatures(data)
    report.equal("one signature in the file", len(results), 1)
    report.equal("by the made-up signer", results[0].signer_name, signer)
    report.check("intact and valid", results[0].intact and results[0].valid, results[0])
    report.check("the whole file is covered", signatures_cover_file(data))
    with load(signed) as doc:
        stamps = [tuple(w.rect) for w in doc[0].widgets() if w.field_type_string == "Signature"]
    report.equal("one signature box on the page", len(stamps), 1)
    report.near("where it was drawn", stamps[0], spot, 1.5)
    report.equal("the page's words are unchanged", words(signed), words(path))
    # The same check must notice a changed byte, or it proves nothing.
    spoilt = bytearray(data)
    spoilt[len(original) // 2] ^= 1
    report.check("one changed byte is noticed", not _all_good(bytes(spoilt)))
    run.close(app)


def _all_good(data: bytes) -> bool:
    try:
        results = verify_pdf_signatures(data)
    except ValueError:
        return False
    return bool(results) and all(r.intact and r.valid for r in results)


# --- the script's own proof that it can fail ----------------------------------------
WRONG_ON_PURPOSE = "WRONG ON PURPOSE: the saved file says 'Zebra 9999'"


def self_test(run: Run) -> None:
    """A real edit in the real app, judged once rightly and once wrongly."""
    path = run.copy("sample_quote.pdf")
    app = run.open(path)
    app.edit_mode()
    retype(app, app.page(path), paragraph(path, "EFT Bank Payment").bbox, "Zebra 7731")
    app.save()
    text = content_text(path)
    run.report.check("the saved file says 'Zebra 7731'", "Zebra 7731" in text)
    run.report.check(WRONG_ON_PURPOSE, "Zebra 9999" in text)
    run.report.shot(app.shot(), "edited")
    run.close(app)


SELF_TEST = self_test
