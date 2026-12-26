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
    raw = pymupdf.open()
    page = raw.new_page()
    page.insert_image((50, 50, 110, 110), stream=_picture((255, 0, 0), (60, 60)))
    page.insert_image((200, 50, 280, 90), stream=_picture((0, 0, 255), (80, 40)))
    page.insert_image((50, 200, 110, 260), stream=_picture((0, 128, 0), (30, 30)))
    page.insert_link({"kind": 2, "from": pymupdf.Rect(300, 300, 360, 320), "uri": "http://a.b"})
    raw.save(tmp_path / "a.pdf")
    raw.close()
    view = DocumentView(PdfDocument.open(tmp_path / "a.pdf"))
    view.set_edit_mode(True)
    yield view
    view.close_document()
    view.deleteLater()


def test_objects_are_looked_up_again_after_a_save(view):
    first = view.page_geometry(0).images[0]
    view._delete_image_at(0, first)
    view.page_geometry(0)
    view.page_links(0)
    assert view.save()
    fresh = {i.bbox: i.xref for i in view.document.images(0)}
    assert {i.bbox: i.xref for i in view.page_geometry(0).images} == fresh
    assert [k.xref for k in view.page_links(0)] == [k.xref for k in view.document.links(0)]


def test_a_selected_image_moves_correctly_after_a_save(view):
    images = {i.bbox[:2]: i for i in view.page_geometry(0).images}
    view._delete_image_at(0, min(images.values(), key=lambda i: i.bbox[1]))
    blue = next(i for i in view.page_geometry(0).images if i.bbox[0] == 200)
    view._selection = ("image", 0, blue)
    assert view.save()
    assert view._selection is None or view._selection[2] in view.document.images(0)
    blue = next(i for i in view.page_geometry(0).images if i.bbox[0] == 200)
    view.document.move_image(0, blue, (0, 300))
    pix = view.document._doc[0].get_pixmap()
    assert pix.pixel(240, 370) == (0, 0, 255)
    assert pix.pixel(80, 230) == (0, 128, 0)
