"""Filling a form on screen: clicks, Tab, refusals, totals, undo, reset."""

from __future__ import annotations

import pymupdf
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest

from form_builder import MULTI, MULTILINE, NUMBER, PUSH, READ_ONLY, FormBuilder, calc, date_scripts
from pdfapp.document_view import DocumentView
from pdfcore import protect
from pdfcore.document import PdfDocument


def build(tmp_path, name="form.pdf", *, rotation=0, **save):
    b = FormBuilder(pages=2)
    b.field(0, (100, 60, 300, 80), "name")
    b.field(0, (100, 100, 200, 120), "qty", scripts=NUMBER)
    b.field(0, (100, 140, 200, 160), "price", scripts=NUMBER)
    b.field(1, (100, 60, 200, 80), "total", scripts=calc("SUM", "qty", "price"), ff=READ_ONLY)
    b.field(0, (100, 180, 200, 200), "when", scripts=date_scripts("dd/mm/yyyy"))
    b.checkbox(0, (100, 220, 114, 234), "agree")
    b.radios("size", [(0, (100, 250, 114, 264), "S"), (0, (130, 250, 144, 264), "L")])
    b.choice(0, (100, 280, 200, 300), "often", [("Weekly", "4.33"), ("Monthly", "1")])
    b.choice(0, (100, 320, 200, 380), "pick", ["one", "two", "three"], ff=MULTI)
    b.field(0, (100, 400, 300, 460), "notes", ff=MULTILINE)
    b.field(0, (320, 60, 400, 80), "short", extra="/MaxLen 4")
    b.field(0, (320, 100, 400, 120), "locked", value="fixed", ff=READ_ONLY)
    b.field(0, (320, 140, 400, 160), "reset", ft="Btn", ff=PUSH, extra="/A<</S/ResetForm>>")
    b.field(0, (320, 180, 400, 200), "send", ft="Btn", ff=PUSH, extra="/A<</S/SubmitForm>>")
    b.field(1, (100, 100, 200, 120), "last")
    path = b.save(tmp_path / name, **save)
    if rotation:
        with pymupdf.open(path) as doc:
            for page in doc:
                page.set_rotation(rotation)
            doc.saveIncr()
    return path


@pytest.fixture
def open_view(qapp, tmp_path):
    views = []

    def make(path=None, password=None):
        view = DocumentView(PdfDocument.open(path or build(tmp_path), password=password))
        view.resize(1000, 900)
        view.notes = []
        view.editWarning.connect(view.notes.append)
        views.append(view)
        return view

    yield make
    for view in views:
        view.close_document()
        view.deleteLater()


def field(view, name):
    for n in range(view.page_count):
        for item in view.document.form_fields(n):
            if item.name == name:
                return item
    raise KeyError(name)


def press(view, name, which=0):
    """Press the mouse in the middle of a field, as the canvas reports it."""
    boxes = [f for f in view.document.form_fields(view.current_page) if f.name == name]
    x0, y0, x1, y1 = boxes[which].bbox
    sx, sy = view._page_point_to_scene((x0 + x1) / 2, (y0 + y1) / 2, view.current_page)
    view._commit_open_editor()
    view._on_select_drag_started(sx, sy)


def key(view, code, modifier=Qt.KeyboardModifier.NoModifier):
    QTest.keyClick(view.forms.editor, code, modifier)


def write(view, name, text):
    press(view, name)
    view.forms.editor.selectAll()
    QTest.keyClicks(view.forms.editor, text)


@pytest.mark.parametrize("edit_mode", [False, True])
def test_a_click_opens_the_box_in_both_modes(open_view, edit_mode):
    view = open_view()
    view.set_edit_mode(edit_mode)
    write(view, "name", "Kiri Example")
    key(view, Qt.Key.Key_Return)
    assert field(view, "name").value == "Kiri Example"
    assert view.forms.editor is None
    assert view.dirty


def test_tab_fills_and_moves_in_stored_order(open_view):
    view = open_view()
    write(view, "name", "Kiri")
    key(view, Qt.Key.Key_Tab)
    assert (field(view, "name").value, view.forms.active.name) == ("Kiri", "qty")
    key(view, Qt.Key.Key_Tab)
    assert view.forms.active.name == "price"
    key(view, Qt.Key.Key_Backtab)
    assert view.forms.active.name == "qty"
    assert view.undo_stack.count() == 1, "visiting a box without changing it is not a step"


def test_tab_reaches_every_box_skips_locked_ones_and_crosses_pages(open_view):
    view = open_view()
    press(view, "name")
    seen = ["name"]
    for _ in range(11):
        key(view, Qt.Key.Key_Tab)
        seen.append(view.forms.active.name)
    middle = ["qty", "price", "when", "agree", "size", "size", "often", "pick", "notes", "short"]
    assert seen == ["name", *middle, "last"]
    assert view.current_page == 1
    key(view, Qt.Key.Key_Tab)  # and round to the start
    assert (view.current_page, view.forms.active.name) == (0, "name")


def test_escape_leaves_the_old_value(open_view):
    view = open_view()
    write(view, "name", "nobody")
    key(view, Qt.Key.Key_Escape)
    assert field(view, "name").value == ""
    assert view.forms.editor is None and not view.dirty


def test_clicking_away_accepts(open_view):
    view = open_view()
    write(view, "name", "Kiri")
    press(view, "qty")
    assert field(view, "name").value == "Kiri"
    assert view.forms.active.name == "qty"


def test_enter_is_a_new_line_in_a_tall_box(open_view):
    view = open_view()
    press(view, "notes")
    QTest.keyClicks(view.forms.editor, "one")
    key(view, Qt.Key.Key_Return)
    QTest.keyClicks(view.forms.editor, "two")
    key(view, Qt.Key.Key_Tab)
    assert field(view, "notes").value.replace("\r", "\n").split("\n") == ["one", "two"]


def test_totals_on_another_page_are_one_step_and_redrawn(open_view):
    view = open_view()
    before = view._page_pixmap(1, 1.0).toImage()
    write(view, "qty", "1,200.50")
    key(view, Qt.Key.Key_Tab)
    assert (field(view, "qty").value, field(view, "total").value) == ("1200.50", "1200.5")
    assert view._page_pixmap(1, 1.0).toImage() != before
    assert view.undo_stack.count() == 1
    view.undo_stack.undo()
    assert (field(view, "qty").value, field(view, "total").value) == ("", "")
    view.undo_stack.redo()
    assert field(view, "total").value == "1200.5"


def test_a_refused_entry_says_why_and_stays_open_on_tab(open_view):
    view = open_view()
    write(view, "qty", "12")
    key(view, Qt.Key.Key_Return)
    write(view, "qty", "lots")
    key(view, Qt.Key.Key_Tab)
    assert field(view, "qty").value == "12"
    assert view.forms.active.name == "qty", "the entry stays there to be put right"
    assert "number" in view.notes[-1].lower()
    assert view.forms.note.text() == view.notes[-1] and not view.forms.note.isHidden()
    assert view.undo_stack.count() == 1
    key(view, Qt.Key.Key_Escape)
    assert view.forms.note.isHidden()


def test_a_refused_entry_goes_back_when_clicking_away(open_view):
    view = open_view()
    write(view, "when", "31/02/2026")
    press(view, "name")
    assert field(view, "when").value == ""
    assert view.forms.active.name == "name"
    assert view.notes and view.undo_stack.count() == 0


def test_a_refused_entry_keeps_redo(open_view):
    view = open_view()
    write(view, "name", "Kiri")
    key(view, Qt.Key.Key_Return)
    view.undo_stack.undo()
    write(view, "qty", "lots")
    key(view, Qt.Key.Key_Tab)
    key(view, Qt.Key.Key_Escape)
    press(view, "price")
    key(view, Qt.Key.Key_Tab)
    assert view.undo_stack.canRedo()


def test_typing_past_the_limit_is_explained(open_view):
    view = open_view()
    write(view, "short", "abcde")
    assert view.forms.editor.text() == "abcd"
    assert "4 characters" in view.notes[-1]


def test_one_click_ticks_and_unticks(open_view):
    view = open_view()
    press(view, "agree")
    assert field(view, "agree").checked
    press(view, "agree")
    assert not field(view, "agree").checked
    assert view.undo_stack.count() == 2


def test_a_double_click_on_a_tick_box_ticks_it_once(open_view):
    view = open_view()
    view.set_edit_mode(True)
    press(view, "agree")
    x0, y0, x1, y1 = field(view, "agree").bbox
    view._on_point_activated(*view._page_point_to_scene((x0 + x1) / 2, (y0 + y1) / 2, 0))
    assert field(view, "agree").checked and not view.has_open_editor


def test_space_works_a_tick_box_and_tab_goes_on(open_view):
    view = open_view()
    press(view, "when")
    key(view, Qt.Key.Key_Tab)
    assert view.forms.active.name == "agree"
    key(view, Qt.Key.Key_Space)
    assert field(view, "agree").checked
    key(view, Qt.Key.Key_Tab)
    assert view.forms.active.name == "size"


def test_radio_buttons_take_one_choice(open_view):
    view = open_view()
    states = lambda: [f.checked for f in view.document.form_fields(0) if f.name == "size"]  # noqa: E731
    press(view, "size", 0)
    assert states() == [True, False]
    press(view, "size", 1)
    assert states() == [False, True]


def test_a_drop_down_shows_names_and_stores_values(open_view):
    view = open_view()
    press(view, "often")
    combo = view.forms.editor
    assert [combo.itemText(i) for i in range(combo.count())] == ["Weekly", "Monthly"]
    combo.showPopup()
    combo.setCurrentIndex(0)
    combo.activated.emit(0)
    combo.hidePopup()
    assert field(view, "often").value == "4.33"
    assert view.undo_stack.count() == 1


def test_arrow_keys_in_a_drop_down_are_one_step(open_view):
    view = open_view()
    press(view, "often")
    key(view, Qt.Key.Key_Down)
    key(view, Qt.Key.Key_Down)
    assert view.undo_stack.count() == 0 and view.dirty
    key(view, Qt.Key.Key_Tab)
    assert field(view, "often").value == "1"
    assert view.undo_stack.count() == 1


def test_a_list_takes_several_choices_in_one_step(open_view):
    view = open_view()
    press(view, "pick")
    view.forms.editor.clearSelection()
    for row in (0, 2):
        view.forms.editor.item(row).setSelected(True)
    key(view, Qt.Key.Key_Tab)
    assert field(view, "pick").selected == (0, 2)
    assert view.undo_stack.count() == 1


def test_locked_boxes_say_why(open_view):
    view = open_view()
    press(view, "locked")
    assert view.forms.editor is None and "read-only" in view.notes[-1]
    press(view, "send")
    assert view.notes[-1] and not view.dirty


def test_the_forms_own_reset_button(open_view, monkeypatch):
    view = open_view()
    write(view, "name", "Kiri")
    key(view, Qt.Key.Key_Return)
    write(view, "qty", "5")
    key(view, Qt.Key.Key_Return)
    monkeypatch.setattr(view.forms, "confirm_reset", lambda: False)
    press(view, "reset")
    assert field(view, "name").value == "Kiri"
    monkeypatch.setattr(view.forms, "confirm_reset", lambda: True)
    press(view, "reset")
    assert [field(view, n).value for n in ("name", "qty", "total")] == ["", "", "0"]
    view.undo_stack.undo()
    assert (field(view, "name").value, field(view, "total").value) == ("Kiri", "5")


def test_a_form_that_allows_filling_but_not_editing(open_view, tmp_path):
    mask = protect.permissions_mask(
        changes=protect.ChangesAllowed.FORM_FILL, allow_print=True, allow_copy=True
    )
    path = build(tmp_path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="own", permissions=mask)
    view = open_view(path)
    assert not view.can_edit_content
    write(view, "name", "Kiri")
    key(view, Qt.Key.Key_Return)
    assert field(view, "name").value == "Kiri"
    assert view.save()
    with PdfDocument.open(path) as again:
        assert again.is_protected and again.form_fields(0)[0].value == "Kiri"


def test_a_form_that_forbids_filling_says_so(open_view, tmp_path):
    mask = protect.permissions_mask(
        changes=protect.ChangesAllowed.NONE, allow_print=True, allow_copy=True
    )
    path = build(tmp_path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="own", permissions=mask)
    view = open_view(path)
    press(view, "name")
    assert view.forms.editor is None and "permissions" in view.notes[-1]
    assert view._canvas._field_rects == []


def test_saving_takes_what_is_being_typed(open_view, tmp_path):
    view = open_view()
    write(view, "name", "Kiri")
    assert view.dirty, "an entry being typed counts as unsaved"
    assert view.save()
    assert not view.dirty
    with PdfDocument.open(view.path) as again:
        assert again.form_fields(0)[0].value == "Kiri"
    write(view, "qty", "7")  # and filling goes on after the save
    key(view, Qt.Key.Key_Tab)
    assert field(view, "total").value == "7"


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_filling_a_turned_page(open_view, tmp_path, rotation):
    view = open_view(build(tmp_path, rotation=rotation))
    write(view, "name", "Kiri")
    editor = view.forms.editor
    assert editor.width() >= 60 and editor.height() <= 60, "typing stays level and readable"
    key(view, Qt.Key.Key_Return)
    press(view, "agree")
    assert field(view, "name").value == "Kiri" and field(view, "agree").checked


def test_the_editor_follows_zoom_and_page_changes(open_view):
    view = open_view()
    view._canvas._set_zoom(1.0)
    write(view, "name", "Kiri")
    before = view.forms.editor.geometry()
    view.zoom_in()
    view._canvas.flush_pending_render()
    assert view.forms.editor.width() > before.width()
    view.go_to_page(1)
    assert view.forms.editor is None
    assert field(view, "name").value == "Kiri"


def test_fillable_boxes_are_tinted(open_view):
    view = open_view()
    count = sum(f.fillable for f in view.document.form_fields(0))
    assert len(view._canvas._field_rects) == count == 11
    view.go_to_page(1)
    assert len(view._canvas._field_rects) == 1


def test_the_text_editor_leaves_field_values_alone(open_view):
    view = open_view()
    write(view, "name", "Kiri Example")
    key(view, Qt.Key.Key_Return)
    text = " ".join(p.text for p in view.document.paragraphs(0))
    assert "PAGE-BODY-0" in text and "Kiri" not in text
    assert not any("Kiri" in s.text for s in view.document.text_spans(0))
    assert "Kiri" in view.document.page_text(0).text, "search and Extract Text still see it"
    view.document.add_comment(0, (400, 700, 0, 0), "a note", "Me")
    assert not any("Kiri" in s.text for s in view.document.text_spans(0))


def test_the_tooltip_is_the_forms_own_label_and_the_hint_is_ours(open_view):
    view = open_view()
    hints = []
    view.hoverHintChanged.connect(hints.append)
    x0, y0, x1, y1 = field(view, "name").bbox
    view._on_hover_moved(*view._page_point_to_scene((x0 + x1) / 2, (y0 + y1) / 2, 0))
    assert "Tab" in hints[-1]
    view._on_hover_moved(*view._page_point_to_scene(500, 700, 0))
    assert hints[-1] == ""


def test_real_mouse_and_keys_through_the_canvas(open_view):
    """The same path with Qt's own events, in a shown window."""
    view = open_view()
    view.show()
    QTest.qWait(200)
    canvas = view._canvas

    def click(name):
        x0, y0, x1, y1 = field(view, name).bbox
        sx, sy = view._page_point_to_scene((x0 + x1) / 2, (y0 + y1) / 2, 0)
        QTest.mouseClick(
            canvas.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(canvas.mapFromScene(sx, sy))
        )

    click("qty")
    QTest.keyClicks(view.forms.editor, "8")
    QTest.keyClick(view.forms.editor, Qt.Key.Key_Tab)
    QTest.keyClicks(view.forms.editor, "2")
    click("agree")
    assert field(view, "total").value == "10" and field(view, "agree").checked
    QTest.keyClick(view.forms.editor, Qt.Key.Key_Tab)
    assert view.forms.active.name == "size"


def test_printing_shows_entries_and_hides_do_not_print_boxes(qapp, tmp_path):
    from PySide6.QtPrintSupport import QPrinter

    from pdfapp.print_support import PrintOptions, render_onto

    b = FormBuilder(pages=1)
    b.field(0, (100, 60, 300, 80), "name")
    b.field(0, (100, 200, 300, 260), "screen", value="XXXXXXXX", da="/Helv 40 Tf 0 g", flags=0)
    path = b.save(tmp_path / "form.pdf", form_extra="/NeedAppearances true")
    out = tmp_path / "out.pdf"
    printer = QPrinter()
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(out))
    with PdfDocument.open(path) as doc:
        first, second = doc.form_fields(0)
        doc.fill_field(0, first.xref, "MMMMMMMM")
        doc.fill_field(0, second.xref, "XXXXXXX")
        before = doc.render_page(0, zoom=1.0).samples
        render_onto(printer, doc, PrintOptions(fit="actual"))
        assert doc.render_page(0, zoom=1.0).samples == before, "back on screen afterwards"
    with pymupdf.open(out) as printed:
        pix = printed[0].get_pixmap()

        def dark(rect):
            clip = printed[0].get_pixmap(clip=rect, colorspace=pymupdf.csGRAY)
            return sum(v < 128 for v in clip.samples)

        assert pix.width and dark((90, 50, 310, 90)) > 20
        assert dark((90, 190, 310, 270)) == 0


def test_the_notice_when_a_form_opens(open_view, multipage_pdf):
    assert "shaded box" in open_view().forms.notice()
    assert open_view(multipage_pdf).forms.notice() == ""


# --- undo and redo from the keyboard with a box open ----------------------------
@pytest.fixture
def typing(qapp, tmp_path):
    """A shown window with "Kiri" typed in the first box and the next one open."""
    from pdfapp.main_window import MainWindow

    b = FormBuilder(pages=1)
    b.field(0, (100, 60, 300, 80), "name")
    b.field(0, (100, 100, 300, 120), "town")
    b.field(0, (100, 140, 300, 200), "notes", ff=MULTILINE)
    window = MainWindow()
    window.open_path(b.save(tmp_path / "form.pdf"))
    window.show()
    window.activateWindow()
    qapp.processEvents()
    view = window.active_view
    view.forms.step(1)
    QTest.keyClicks(view.forms.editor, "Kiri")
    QTest.keyClick(view.forms.editor, Qt.Key.Key_Tab)
    assert view.document.form_fields(0)[0].value == "Kiri" and view.undo_stack.count() == 1
    yield view
    view.undo_stack.setClean()
    window.close()


@pytest.mark.parametrize("extra_tabs", [0, 1])
def test_undo_and_redo_keys_reach_the_document(typing, extra_tabs):
    view, control = typing, Qt.KeyboardModifier.ControlModifier
    for _ in range(extra_tabs):  # the tall box behaves the same
        QTest.keyClick(view.forms.editor, Qt.Key.Key_Tab)
    QTest.keyClick(view.forms.editor, Qt.Key.Key_Z, control)
    assert view.document.form_fields(0)[0].value == ""
    QTest.keyClick(view._canvas, Qt.Key.Key_Y, control)
    assert view.document.form_fields(0)[0].value == "Kiri"


def test_undo_key_takes_back_typing_first(typing):
    view, control = typing, Qt.KeyboardModifier.ControlModifier
    QTest.keyClicks(view.forms.editor, "Bluff")
    QTest.keyClick(view.forms.editor, Qt.Key.Key_Z, control)
    assert view.forms.editor.text() == ""
    assert view.document.form_fields(0)[0].value == "Kiri", "only the typing went"
    QTest.keyClick(view.forms.editor, Qt.Key.Key_Z, control)
    assert view.document.form_fields(0)[0].value == ""
