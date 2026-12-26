"""Offscreen tests for page-edit UI wiring (rotate, delete, move, insert)."""

from __future__ import annotations

import pymupdf
import pytest

pytest.importorskip("PySide6")

from pdfapp.main_window import MainWindow  # noqa: E402


def test_rotate_clockwise_mutates_current_page(qapp, multipage_pdf):
    window = MainWindow()
    try:
        window.open_path(multipage_pdf)
        view = window.active_view
        window.go_to_page(1)
        assert view.document.page_rotation(1) == 0

        window.rotate_clockwise()
        assert view.document.page_rotation(1) == 90
        assert view._canvas.has_page  # current page re-rendered after mutation

        window.rotate_counterclockwise()
        assert view.document.page_rotation(1) == 0
    finally:
        window.close()


def test_rotate_actions_require_document_and_edit_mode(qapp, multipage_pdf):
    window = MainWindow()
    try:
        assert not window._rotate_cw_action.isEnabled()
        assert not window._rotate_ccw_action.isEnabled()
        window.open_path(multipage_pdf)  # opens READ-ONLY (U0)
        assert not window._rotate_cw_action.isEnabled()
        assert not window._rotate_ccw_action.isEnabled()
        window.active_view.set_edit_mode(True)
        assert window._rotate_cw_action.isEnabled()
        assert window._rotate_ccw_action.isEnabled()
    finally:
        window.close()


def test_delete_current_page_removes_it(qapp, multipage_pdf):
    window = MainWindow()
    try:
        window.open_path(multipage_pdf)
        view = window.active_view
        assert view.page_count == 5
        window.go_to_page(1)
        window.delete_current_page()
        assert view.page_count == 4
        assert view._thumbnails.count() == 4
        assert view._canvas.has_page
    finally:
        window.close()


def test_delete_disabled_on_single_page_document(qapp, tmp_path):
    path = tmp_path / "one.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "only page", fontsize=14)
    doc.save(str(path))
    doc.close()

    window = MainWindow()
    try:
        window.open_path(path)
        window.active_view.set_edit_mode(True)
        assert window.active_view.page_count == 1
        assert not window._delete_action.isEnabled()  # single page, even in edit mode
    finally:
        window.close()


def test_move_page_down_swaps_and_follows(qapp, multipage_pdf, page_marker):
    window = MainWindow()
    try:
        window.open_path(multipage_pdf)
        view = window.active_view
        window.go_to_page(0)
        window.move_page_down()
        # current follows the moved page to index 1
        assert view.current_page == 1
        # old page 0 (marker 0) now sits at index 1; old page 1 at index 0
        assert view.document._doc[0].get_text().strip() == page_marker(1)
        assert view.document._doc[1].get_text().strip() == page_marker(0)
    finally:
        window.close()


def test_move_actions_respect_bounds(qapp, multipage_pdf):
    window = MainWindow()
    try:
        window.open_path(multipage_pdf)  # at first page
        window.active_view.set_edit_mode(True)
        assert not window._move_up_action.isEnabled()
        assert window._move_down_action.isEnabled()
        window.last_page()
        assert window._move_up_action.isEnabled()
        assert not window._move_down_action.isEnabled()
    finally:
        window.close()


def test_insert_from_path_inserts_after_current(qapp, multipage_pdf, tmp_path):
    src = tmp_path / "src.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "INSERTED", fontsize=24)
    doc.save(str(src))
    doc.close()

    window = MainWindow()
    try:
        window.open_path(multipage_pdf)
        view = window.active_view
        window.go_to_page(1)
        view.insert_from_path(src, at=2)
        assert view.page_count == 6
        assert view.current_page == 2
        assert view.document._doc[2].get_text().strip() == "INSERTED"
        assert view._thumbnails.count() == 6
    finally:
        window.close()


def test_page_menu_exposes_basic_page_management(qapp):
    window = MainWindow()
    try:
        actions = window._page_menu.actions()
        assert window._add_blank_page_action in actions
        assert window._insert_action in actions
        assert window._extract_page_action in actions
        assert window._delete_action in actions
    finally:
        window.close()


@pytest.mark.parametrize("whole_paragraph", [True, False])
def test_ctrl_delete_in_a_text_box_deletes_a_word_not_the_page(
    qapp, multipage_pdf, whole_paragraph
):
    """Ctrl+Delete is Windows' delete-the-next-word. The menu shortcut for
    Delete page took it, so typing could remove the page."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    window = MainWindow()
    try:
        window.open_path(multipage_pdf)
        window.show()
        view = window.active_view
        view.set_edit_mode(True)
        qapp.processEvents()
        if whole_paragraph:
            view._begin_paragraph_edit(0, view.document.paragraphs(0)[0])
            editor = view._para_editor
        else:
            view._begin_text_edit(0, view.document.text_spans(0)[0])
            editor = view._editor
        editor.setPlainText("first second")
        editor.setFocus()
        QTest.keyClick(editor, Qt.Key.Key_Home)
        QTest.keyClick(editor, Qt.Key.Key_Delete, Qt.KeyboardModifier.ControlModifier)
        assert view.page_count == 5
        assert editor.toPlainText() == "second"
        editor._cancel()
    finally:
        window.hide()  # a visible window asks about unsaved changes
        window.close()


@pytest.mark.parametrize(
    "command", ["begin_place_signature", "begin_highlight", "begin_insert_comment"]
)
def test_esc_cancels_a_tool_chosen_from_a_menu(qapp, multipage_pdf, command):
    """The page lacked the keyboard until it was clicked, so Esc went nowhere."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    window = MainWindow()
    try:
        window.open_path(multipage_pdf)
        window.show()
        view = window.active_view
        window._page_spin.setFocus()
        qapp.processEvents()
        getattr(view, command)()
        assert view.armed_action
        QTest.keyClick(qapp.focusWidget(), Qt.Key.Key_Escape)
        assert not view.armed_action
    finally:
        window.hide()
        window.close()


def test_the_opening_hint_goes_once_a_document_is_open(qapp, multipage_pdf):
    window = MainWindow()
    try:
        assert "Open a PDF" in window.statusBar().currentMessage()
        window.open_path(multipage_pdf)
        assert "Open a PDF" not in window.statusBar().currentMessage()
    finally:
        window.close()


@pytest.mark.parametrize("keep", [True, False])
def test_the_page_has_the_keyboard_back_after_an_edit(qapp, multipage_pdf, keep):
    """The hidden editor kept it, so Ctrl+Delete and Page Down did nothing."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    window = MainWindow()
    try:
        window.open_path(multipage_pdf)
        window.show()
        view = window.active_view
        view.set_edit_mode(True)
        qapp.processEvents()
        view._begin_paragraph_edit(0, view.document.paragraphs(0)[0])
        editor = view._para_editor
        QTest.keyClicks(editor, "x")
        if keep:
            QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        else:
            QTest.keyClick(editor, Qt.Key.Key_Escape)
        assert qapp.focusWidget() is view._canvas
        QTest.keyClick(view._canvas, Qt.Key.Key_Delete, Qt.KeyboardModifier.ControlModifier)
        assert view.page_count == 4
    finally:
        window.hide()  # a visible window asks about unsaved changes
        window.close()


def test_add_blank_page_is_undoable(qapp, multipage_pdf):
    window = MainWindow()
    try:
        window.open_path(multipage_pdf)
        view = window.active_view
        view.set_edit_mode(True)
        window.go_to_page(1)
        window.add_blank_page()
        assert view.page_count == 6
        assert view.current_page == 2
        assert view.document._doc[2].get_text().strip() == ""
        view.undo_stack.undo()
        assert view.page_count == 5
    finally:
        window.close()


def test_extract_current_page_includes_unsaved_edits(qapp, multipage_pdf, tmp_path):
    window = MainWindow()
    try:
        window.open_path(multipage_pdf)
        view = window.active_view
        window.go_to_page(2)
        window.rotate_clockwise()
        out = tmp_path / "extracted.pdf"
        assert view.extract_current_page(out)
        doc = pymupdf.open(out)
        try:
            assert doc.page_count == 1
            assert doc[0].rotation == 90
        finally:
            doc.close()
    finally:
        window.close()
