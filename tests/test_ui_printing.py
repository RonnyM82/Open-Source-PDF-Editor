"""The window stays alive while it prints, so what can arrive meanwhile matters."""

from __future__ import annotations

import pymupdf
import pytest
from PySide6.QtTest import QTest

from pdfapp import main_window
from pdfcore.document import PdfDocument


@pytest.fixture
def printing(qapp, tmp_path, monkeypatch):
    """A shown window on a file with a comment. ``run(act)`` prints, and ``act``
    happens between two pages."""
    path = tmp_path / "in.pdf"
    raw = pymupdf.open()
    for _ in range(3):
        raw.new_page()
    raw.save(path)
    with PdfDocument.open(path) as doc:
        doc.add_comment(0, (100, 100, 200, 130), "Zebra Zebra Zebra", author="Zebra")
        doc.save(tmp_path / "commented.pdf")
    window = main_window.MainWindow()
    window.show()
    window.open_path(tmp_path / "commented.pdf")
    QTest.qWait(300)

    class Accepts:
        DialogCode = main_window.QDialog.DialogCode

        def __init__(self, options, _parent):
            self._options = options
            self.previewRequested = self

        def connect(self, _slot):
            pass

        def options(self):
            return self._options

        def exec(self):
            return self.DialogCode.Accepted

    monkeypatch.setattr(main_window, "PrintDialog", Accepts)

    def run(act):
        def fake_print(_parent, doc, _options):
            doc.set_comments_hidden(True)
            act()
            QTest.qWait(400)
            doc.set_comments_hidden(False)

        monkeypatch.setattr(main_window, "print_document", fake_print)
        window.print_current()
        QTest.qWait(400)

    window.run_print = run
    yield window
    window.hide()
    window.close()


def _red(view) -> int:
    """How much of the comment's frame is in the picture on screen."""
    image = view._canvas._item.pixmap().toImage()
    scale = image.width() / view.document.page_size(0)[0]
    found = 0
    for x in range(int(95 * scale), int(210 * scale)):
        for y in range(int(95 * scale), int(140 * scale)):
            found += image.pixelColor(x, y).lightness() < 128
    return found


def test_a_resize_while_printing_does_not_lose_the_comments(printing):
    window, view = printing, printing.active_view
    assert _red(view) > 20
    window.run_print(lambda: window.resize(window.width() - 150, window.height() - 150))
    assert _red(view) > 20
    view.go_to_page(1)
    view.go_to_page(0)
    assert _red(view) > 20, "nor may the wrong picture be kept for later"
    assert abs(view._canvas.render_zoom - view._render_zoom_for(view._canvas.zoom)) < 1e-9


def test_a_file_opened_from_explorer_while_printing_waits_its_turn(printing, multipage_pdf):
    window, during = printing, []

    def arrive():
        window.handle_external_open([str(multipage_pdf)])
        during.append(window._tabs.count())

    window.run_print(arrive)
    assert during == [1]
    assert window._tabs.count() == 2


def test_the_window_cannot_be_closed_while_it_prints(printing):
    window, seen = printing, []
    window.run_print(lambda: (window.close(), seen.append(window.isVisible())))
    assert seen == [True]
    assert not window.active_view.document._doc.is_closed


def test_a_failed_print_leaves_the_window_working(printing, monkeypatch, multipage_pdf):
    def fails(*_args):
        raise RuntimeError("no paper")

    monkeypatch.setattr(main_window, "print_document", fails)
    with pytest.raises(RuntimeError):
        printing.print_current()
    assert printing.active_view.document.page_count == 3
    printing.handle_external_open([str(multipage_pdf)])
    assert printing._tabs.count() == 2
