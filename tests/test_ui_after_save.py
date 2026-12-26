"""Editing straight after a save (Ctrl+S) must act on what was clicked.

A save renumbers the file's objects. The view kept the numbers from before, so
the next move of an image could place a different picture or fail.
"""

from __future__ import annotations

import pymupdf
import pytest

from pdfapp.document_view import DocumentView
from pdfcore.document import PdfDocument


def _picture(rgb: tuple[int, int, int], size: tuple[int, int]) -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, *size), False)
    pix.set_rect(pix.irect, rgb)
    return pix.tobytes("png")


@pytest.fixture
def view(qapp, tmp_path):
    """Pictures and a link on the second of two pages."""
    raw = pymupdf.open()
    raw.new_page().insert_text((50, 50), "a page to delete")
    page = raw.new_page()
    page.insert_image((50, 50, 110, 110), stream=_picture((255, 0, 0), (60, 60)))
    page.insert_image((200, 50, 280, 90), stream=_picture((0, 0, 255), (80, 40)))
    page.insert_image((50, 200, 110, 260), stream=_picture((0, 128, 0), (30, 30)))
    page.insert_link({"kind": 2, "from": pymupdf.Rect(300, 300, 360, 320), "uri": "http://a.b"})
    raw.save(tmp_path / "a.pdf")
    raw.close()
    view = DocumentView(PdfDocument.open(tmp_path / "a.pdf"))
    view.set_edit_mode(True)
    view.delete_current_page()
    yield view
    view.close_document()
    view.deleteLater()


def test_objects_are_looked_up_again_after_a_save(view):
    old = {i.xref for i in view.page_geometry(0).images}
    view.page_links(0)
    assert view.save()
    fresh = view.document.images(0)
    assert {i.xref for i in fresh} != old, "the save must renumber, or this proves nothing"
    assert list(view.page_geometry(0).images) == fresh
    assert view.page_links(0) == view.document.links(0)


@pytest.mark.parametrize("save_as", [False, True])
def test_a_save_drops_an_armed_action_that_holds_a_number(view, tmp_path, save_as):
    """'Redefine clickable area' kept the link's number across a save, and the
    next rectangle then moved whichever link had that number by now."""
    view._redefine_link_area(0, view.document.links(0)[0])
    assert view._pending_redefine is not None
    assert view.save_as_path(tmp_path / "b.pdf") if save_as else view.save()
    assert view._pending_redefine is None
    assert not view._canvas.link_rect_armed


def test_the_picture_that_was_clicked_is_the_one_that_moves(view):
    red = next(i for i in view.page_geometry(0).images if i.bbox[:2] == (50, 50))
    view._selection = ("image", 0, red)
    assert view.save()
    assert view._selection is None
    red = next(i for i in view.page_geometry(0).images if i.bbox[:2] == (50, 50))
    view.document.move_image(0, red, (0, 300))
    pix = view.document._doc[0].get_pixmap()
    assert pix.pixel(80, 380) == (255, 0, 0)
    assert pix.pixel(240, 70) == (0, 0, 255)
    assert pix.pixel(80, 230) == (0, 128, 0)


@pytest.mark.parametrize("save_as", [False, True])
def test_a_comment_being_typed_is_saved_to_the_right_comment(view, tmp_path, save_as):
    """The open editor remembers its comment by number, so it is applied before
    the save changes the numbers."""
    view.document.add_comment(0, (300, 400, 0, 0), "one", "Me")
    view.document.add_comment(0, (300, 500, 0, 0), "two", "Me")
    second = next(c for c in view.document.comments(0) if c.text == "two")
    view._begin_comment_edit(0, second)
    view._para_editor.setPlainText("changed")
    out = tmp_path / "out.pdf"
    assert view.save_as_path(out) if save_as else view.save()
    with PdfDocument.open(out if save_as else tmp_path / "a.pdf") as saved:
        assert sorted(c.text for c in saved.comments(0)) == ["changed", "one"]
