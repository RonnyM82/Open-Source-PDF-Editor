"""Tests for printing: target-rect math (Qt-free) + print-to-PDF round-trip."""

from __future__ import annotations

import sys
import time

import pymupdf
import pytest

from pdfapp.print_support import PrintOptions, compute_target_rect
from pdfcore.document import PdfDocument

# --- pure target-rect math (no Qt) --------------------------------------


def test_fit_scales_preserving_aspect_and_centres():
    # target 1000x2000, square 500x500 image -> scale 2 -> 1000x1000, centred.
    x, y, w, h = compute_target_rect((0.0, 0.0, 1000.0, 2000.0), 500, 500, 100, 100, "fit", 300)
    assert (w, h) == (1000.0, 1000.0)
    assert x == 0.0
    assert y == 500.0  # (2000 - 1000) / 2


def test_fit_offsets_by_target_origin():
    x, y, w, h = compute_target_rect((10.0, 20.0, 800.0, 800.0), 400, 200, 100, 100, "fit", 300)
    # 400x200 into 800x800 -> scale 2 -> 800x400, centred horizontally at x=10.
    assert (w, h) == (800.0, 400.0)
    assert x == 10.0
    assert y == 20.0 + (800.0 - 400.0) / 2.0


def test_actual_size_maps_points_to_device_pixels():
    # A4 (595x842 pt) at 300 dpi -> points/72*dpi, anchored at the target origin.
    x, y, w, h = compute_target_rect(
        (10.0, 20.0, 9999.0, 9999.0), 2480, 3508, 595, 842, "actual", 300
    )
    assert x == 10.0 and y == 20.0
    assert abs(w - 595 / 72 * 300) < 1e-6
    assert abs(h - 842 / 72 * 300) < 1e-6


# --- print-to-PDF integration (exercises the whole paint loop headlessly) ---


def test_render_onto_pdf_has_every_page(qapp, multipage_pdf, tmp_path):
    from PySide6.QtPrintSupport import QPrinter

    from pdfapp.print_support import PrintOptions, render_onto
    from pdfcore.document import PdfDocument

    out = tmp_path / "printed.pdf"
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(out))
    printer.setResolution(150)  # keep the test fast; we only assert page count

    with PdfDocument.open(multipage_pdf) as doc:
        render_onto(printer, doc, PrintOptions())

    assert out.exists()
    printed = pymupdf.open(str(out))
    try:
        assert printed.page_count == 5  # one printed page per source page
    finally:
        printed.close()


# --- B3: PrintDialog scaling control ------------------------------------


def test_print_dialog_defaults_to_incoming_fit(qapp):
    from pdfapp.print_support import PrintDialog, PrintOptions

    dialog = PrintDialog(PrintOptions(fit="actual"))
    assert dialog._actual_radio.isChecked()
    assert dialog.options().fit == "actual"


def test_print_dialog_reads_selected_scaling(qapp):
    from pdfapp.print_support import PrintDialog, PrintOptions

    dialog = PrintDialog(PrintOptions(fit="fit"))
    assert dialog.options().fit == "fit"
    dialog._actual_radio.setChecked(True)
    assert dialog.options().fit == "actual"


def test_actual_size_print_to_pdf_has_all_pages(qapp, multipage_pdf, tmp_path):
    from PySide6.QtPrintSupport import QPrinter

    from pdfapp.print_support import PrintOptions, render_onto
    from pdfcore.document import PdfDocument

    out = tmp_path / "actual.pdf"
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(out))
    printer.setResolution(150)  # keep the test fast; we only assert page count
    with PdfDocument.open(multipage_pdf) as doc:
        render_onto(printer, doc, PrintOptions(fit="actual"))
    assert out.exists()
    printed = pymupdf.open(str(out))
    try:
        assert printed.page_count == 5
    finally:
        printed.close()


# --- B4: paper size + orientation ---------------------------------------


def test_print_dialog_reads_paper_and_orientation(qapp):
    from PySide6.QtGui import QPageSize

    from pdfapp.print_support import PrintDialog, PrintOptions

    dialog = PrintDialog(PrintOptions())
    assert dialog.options().page_size_id is None  # printer default
    assert dialog.options().orientation == "auto"  # default: match each page

    index = dialog._size_combo.findData(QPageSize.PageSizeId.A4)
    dialog._size_combo.setCurrentIndex(index)
    dialog._orientation_combo.setCurrentIndex(dialog._orientation_combo.findData("landscape"))
    opts = dialog.options()
    assert opts.page_size_id == QPageSize.PageSizeId.A4
    assert opts.orientation == "landscape"


def test_paper_and_orientation_applied_to_output(qapp, multipage_pdf, tmp_path):
    from PySide6.QtGui import QPageSize
    from PySide6.QtPrintSupport import QPrinter

    from pdfapp.print_support import PrintOptions, apply_page_setup, render_onto
    from pdfcore.document import PdfDocument

    out = tmp_path / "a4_landscape.pdf"
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(out))
    printer.setResolution(150)
    options = PrintOptions(page_size_id=QPageSize.PageSizeId.A4, orientation="landscape")
    with PdfDocument.open(multipage_pdf) as doc:
        apply_page_setup(printer, options, doc.page_size(0))
        render_onto(printer, doc, options)

    printed = pymupdf.open(str(out))
    try:
        rect = printed[0].rect
        # A4 landscape ~ 842 x 595 pt: wider than tall, ~A4 long edge.
        assert rect.width > rect.height
        assert abs(rect.width - 842) < 3
    finally:
        printed.close()


# --- orientation auto-detection + mixed documents ------------------------


def test_orientation_for_page_resolves_auto():
    from pdfapp.print_support import orientation_for_page

    assert orientation_for_page("auto", 842, 595) == "landscape"
    assert orientation_for_page("auto", 595, 842) == "portrait"
    assert orientation_for_page("auto", 500, 500) == "portrait"  # square -> portrait
    # Explicit choices pass through regardless of the page shape.
    assert orientation_for_page("portrait", 842, 595) == "portrait"
    assert orientation_for_page("landscape", 595, 842) == "landscape"


def _make_mixed_pdf(path):
    """Page 0 portrait A4, page 1 landscape A4, page 2 portrait A4."""
    doc = pymupdf.open()
    for w, h in ((595, 842), (842, 595), (595, 842)):
        page = doc.new_page(width=w, height=h)
        page.insert_text((72, 72), f"{w}x{h}", fontsize=18)
    doc.save(str(path))
    doc.close()


def test_auto_orientation_matches_each_page_in_mixed_document(qapp, tmp_path):
    from PySide6.QtGui import QPageSize
    from PySide6.QtPrintSupport import QPrinter

    from pdfapp.print_support import PrintOptions, apply_page_setup, render_onto
    from pdfcore.document import PdfDocument

    src = tmp_path / "mixed.pdf"
    _make_mixed_pdf(src)
    out = tmp_path / "mixed_printed.pdf"
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(out))
    printer.setResolution(150)
    options = PrintOptions(page_size_id=QPageSize.PageSizeId.A4, orientation="auto")
    with PdfDocument.open(src) as doc:
        apply_page_setup(printer, options, doc.page_size(0))
        render_onto(printer, doc, options)

    printed = pymupdf.open(str(out))
    try:
        shapes = [printed[i].rect.width > printed[i].rect.height for i in range(3)]
        assert shapes == [False, True, False]  # portrait, LANDSCAPE, portrait
    finally:
        printed.close()


def test_auto_orientation_on_landscape_document_prints_landscape(qapp, tmp_path):
    from PySide6.QtGui import QPageSize
    from PySide6.QtPrintSupport import QPrinter

    from pdfapp.print_support import PrintOptions, apply_page_setup, render_onto
    from pdfcore.document import PdfDocument

    src = tmp_path / "landscape.pdf"
    doc = pymupdf.open()
    doc.new_page(width=842, height=595).insert_text((72, 72), "wide", fontsize=18)
    doc.save(str(src))
    doc.close()

    out = tmp_path / "landscape_printed.pdf"
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(out))
    printer.setResolution(150)
    options = PrintOptions(page_size_id=QPageSize.PageSizeId.A4, orientation="auto")
    with PdfDocument.open(src) as pdf_doc:
        apply_page_setup(printer, options, pdf_doc.page_size(0))
        render_onto(printer, pdf_doc, options)

    printed = pymupdf.open(str(out))
    try:
        assert printed[0].rect.width > printed[0].rect.height  # landscape paper
    finally:
        printed.close()


# --- B5: colour / black & white -----------------------------------------


def test_print_dialog_reads_colour_mode(qapp):
    from pdfapp.print_support import PrintDialog, PrintOptions

    dialog = PrintDialog(PrintOptions(gray=False))
    assert dialog.options().gray is False
    dialog._bw_radio.setChecked(True)
    assert dialog.options().gray is True


def test_grayscale_print_to_pdf_has_all_pages(qapp, multipage_pdf, tmp_path):
    from PySide6.QtPrintSupport import QPrinter

    from pdfapp.print_support import PrintOptions, render_onto
    from pdfcore.document import PdfDocument

    out = tmp_path / "gray.pdf"
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(out))
    printer.setResolution(150)
    with PdfDocument.open(multipage_pdf) as doc:
        render_onto(printer, doc, PrintOptions(gray=True))  # exercises Grayscale8 path
    assert out.exists()
    printed = pymupdf.open(str(out))
    try:
        assert printed.page_count == 5
    finally:
        printed.close()


# --- B6: preview cache + Preview button ---------------------------------


def _pdf_printer(path, dpi=150):
    from PySide6.QtPrintSupport import QPrinter

    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    printer.setOutputFileName(str(path))
    printer.setResolution(dpi)
    return printer


def test_preview_cache_avoids_re_rendering(qapp, multipage_pdf, tmp_path):
    from pdfapp.print_support import PrintOptions, render_onto
    from pdfapp.render_cache import RenderCache
    from pdfcore.document import PdfDocument

    calls = {"n": 0}
    with PdfDocument.open(multipage_pdf) as doc:
        original = doc.render_page_at_dpi

        def counting(index, dpi, gray=False):
            calls["n"] += 1
            return original(index, dpi, gray=gray)

        doc.render_page_at_dpi = counting  # count engine renders
        cache = RenderCache()

        render_onto(_pdf_printer(tmp_path / "a.pdf"), doc, PrintOptions(), cache)
        assert calls["n"] == 5  # first pass renders every page

        # A second pass (a preview repaint) at the same dpi is fully cache-served.
        render_onto(_pdf_printer(tmp_path / "b.pdf"), doc, PrintOptions(), cache)
        assert calls["n"] == 5


def test_print_dialog_preview_button_emits_signal(qapp):
    from pdfapp.print_support import PrintDialog, PrintOptions

    dialog = PrintDialog(PrintOptions())
    fired = []
    dialog.previewRequested.connect(lambda: fired.append(True))
    dialog._preview_button.click()
    assert fired == [True]


@pytest.mark.parametrize("orientation", ["auto", "landscape"])
def test_picking_another_printer_keeps_paper_and_direction(
    qapp, tmp_path, monkeypatch, orientation
):
    """Windows resets both to the new printer's own settings, so a landscape
    quote came out small on upright paper (2026-12-26)."""
    from PySide6.QtGui import QPageLayout, QPageSize
    from PySide6.QtPrintSupport import QPrinter

    from pdfapp import print_support

    src = tmp_path / "landscape.pdf"
    with pymupdf.open() as raw:
        raw.new_page(width=842, height=595).insert_text((72, 72), "wide")
        raw.save(src)
    out = tmp_path / "printed.pdf"

    class PicksAnotherPrinter:
        DialogCode = print_support.QPrintDialog.DialogCode

        def __init__(self, printer, _parent):
            self.printer = printer

        def exec(self):
            self.printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            self.printer.setOutputFileName(str(out))
            self.printer.setPageSize(QPageSize(QPageSize.PageSizeId.Letter))
            self.printer.setPageOrientation(QPageLayout.Orientation.Portrait)
            return self.DialogCode.Accepted

    monkeypatch.setattr(print_support, "QPrintDialog", PicksAnotherPrinter)
    names = iter(["first printer", "another printer"])
    monkeypatch.setattr(print_support, "_printer_name", lambda _printer: next(names))
    options = PrintOptions(orientation=orientation, page_size_id=QPageSize.PageSizeId.A4)
    with PdfDocument.open(src) as doc:
        print_support.print_document(None, doc, options)
    with pymupdf.open(out) as printed:
        width, height = printed[0].rect.width, printed[0].rect.height
    assert (round(width), round(height)) == (842, 595)


@pytest.mark.parametrize(("asked", "drawn"), [(1200, 600), (300, 300)])
def test_a_page_is_never_drawn_finer_than_600_dpi(qapp, multipage_pdf, tmp_path, asked, drawn):
    """Print to PDF asks for 1200, which froze the window for 5 seconds a page."""
    from pdfapp.print_support import PrintOptions, render_onto

    with PdfDocument.open(multipage_pdf) as doc:
        used, original = [], doc.render_page_at_dpi

        def noting(index, dpi, gray=False):
            used.append(dpi)
            return original(index, 40, gray=gray)

        doc.render_page_at_dpi = noting
        render_onto(_pdf_printer(tmp_path / "a.pdf", asked), doc, PrintOptions())
        assert set(used) == {drawn}


def test_the_same_size_on_paper_whatever_the_dpi(qapp, tmp_path):
    from pdfapp.print_support import PrintOptions, render_onto

    raw = pymupdf.open()
    raw.new_page(width=400, height=400).draw_rect((40, 60, 240, 160), fill=(0, 0, 0))
    raw.save(tmp_path / "in.pdf")
    boxes = []
    with PdfDocument.open(tmp_path / "in.pdf") as doc:
        for dpi in (600, 1200):
            out = tmp_path / f"{dpi}.pdf"
            render_onto(_pdf_printer(out, dpi), doc, PrintOptions(fit="actual"))
            with pymupdf.open(out) as made:
                pix = made[0].get_pixmap(dpi=144, colorspace=pymupdf.csGRAY)
                dark = [i for i, v in enumerate(pix.samples) if v < 100]
                xs = [i % pix.stride for i in dark]
                boxes.append((min(xs), max(xs), dark[0] // pix.stride, dark[-1] // pix.stride))
    assert boxes[0] == pytest.approx(boxes[1], abs=1)
    assert boxes[0][1] - boxes[0][0] == pytest.approx(400, abs=2)


def test_printing_can_be_cancelled_between_pages(qapp, multipage_pdf, tmp_path):
    from pdfapp.print_support import PrintOptions, render_onto

    with PdfDocument.open(multipage_pdf) as doc:
        seen = []

        def progress(index):
            seen.append(index)
            return index < 2

        render_onto(_pdf_printer(tmp_path / "a.pdf"), doc, PrintOptions(), progress=progress)
        assert seen == [0, 1, 2]
        assert not doc._doc.is_closed


def test_the_progress_box_names_the_page_and_stops_on_cancel(qapp):
    from pdfapp.print_support import _progress_box, _show_page_number

    box = _progress_box(None, 3)
    assert _show_page_number(box, 1) and box.labelText() == "Printing page 2 of 3..."
    box.cancel()
    assert not _show_page_number(box, 2)


def test_the_progress_box_never_appears_after_the_job(qapp, multipage_pdf, tmp_path, monkeypatch):
    from PySide6.QtPrintSupport import QPrinter
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QProgressDialog

    from pdfapp import print_support

    class Accepts:
        DialogCode = print_support.QPrintDialog.DialogCode

        def __init__(self, printer, _parent):
            printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            printer.setOutputFileName(str(tmp_path / "out.pdf"))
            printer.setResolution(72)

        def exec(self):
            return self.DialogCode.Accepted

    monkeypatch.setattr(print_support, "QPrintDialog", Accepts)
    with PdfDocument.open(multipage_pdf) as doc:
        print_support.print_document(None, doc, print_support.PrintOptions())
        QTest.qWait(1300)
    boxes = [w for w in qapp.topLevelWidgets() if isinstance(w, QProgressDialog)]
    assert not any(w.isVisible() for w in boxes)


class _SlowToClose:
    """A painter whose last step takes as long as Microsoft Print to PDF's does."""

    def __init__(self, seconds=0.6):
        self.seconds, self.ended = seconds, False

    def end(self):
        time.sleep(self.seconds)
        self.ended = True


def test_the_window_stays_alive_while_windows_closes_the_print_job(qapp):
    from PySide6.QtCore import QTimer

    from pdfapp.print_support import _close_job

    beats, timer = [], QTimer()
    timer.timeout.connect(lambda: beats.append(1))
    timer.start(20)
    painter = _SlowToClose()
    _close_job(painter)
    assert painter.ended, "it must not come back before the job is closed"
    assert len(beats) > 10


def test_quitting_meanwhile_still_waits_for_the_job(qapp):
    from PySide6.QtCore import QTimer

    from pdfapp.print_support import _close_job

    painter = _SlowToClose()
    QTimer.singleShot(50, qapp.quit)
    _close_job(painter)
    assert painter.ended


def test_the_document_is_back_to_normal_before_the_job_is_closed(qapp, multipage_pdf, tmp_path):
    """The window is alive by then, so it may draw the page again."""
    from pdfapp.print_support import PrintOptions, render_onto

    with PdfDocument.open(multipage_pdf) as doc:
        doc.add_comment(0, (50, 50, 90, 90), "Zebra", author="Zebra")
        hidden, original, seen = [], doc.set_comments_hidden, []

        def noting(hide):
            hidden.append(hide)
            return original(hide)

        doc.set_comments_hidden = noting

        def finish(painter):
            seen.append(list(hidden))
            painter.end()

        render_onto(_pdf_printer(tmp_path / "a.pdf"), doc, PrintOptions(), finish=finish)
        assert seen == [[True, False]]


@pytest.mark.parametrize("way", ["file menu", "preview"])
def test_both_ways_of_printing_close_the_job_in_the_background(
    qapp, multipage_pdf, tmp_path, monkeypatch, way
):
    from PySide6.QtPrintSupport import QPrinter

    from pdfapp import print_support

    closed, real = [], print_support._close_job
    monkeypatch.setattr(print_support, "_close_job", lambda p: (closed.append(1), real(p)))

    def to_file(printer):
        printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
        printer.setOutputFileName(str(tmp_path / "out.pdf"))
        printer.setResolution(72)

    class Accepts:
        DialogCode = print_support.QPrintDialog.DialogCode

        def __init__(self, printer, _parent):
            to_file(printer)

        def exec(self):
            return self.DialogCode.Accepted

    monkeypatch.setattr(print_support, "QPrintDialog", Accepts)
    with PdfDocument.open(multipage_pdf) as doc:
        options = print_support.PrintOptions()
        if way == "file menu":
            print_support.print_document(None, doc, options)
        else:
            dialog = print_support._build_preview_dialog(None, doc, options)
            to_file(dialog._printer)
            dialog.preview_widget.updatePreview()
            assert not closed, "drawing the preview prints nothing"
            dialog._print()
        assert closed == [1]
        with pymupdf.open(tmp_path / "out.pdf") as made:
            assert made.page_count == doc.page_count


def test_the_job_is_closed_with_other_python_code_free_to_run(qapp):
    """``QPainter.end`` stops every Python thread, so a thread alone cured nothing."""
    from PySide6.QtGui import QImage, QPainter

    from pdfapp.print_support import _end_painting

    image = QImage(20, 20, QImage.Format.Format_RGB32)
    painter = QPainter(image)
    assert _end_painting(painter), "Qt's own function was not found"
    assert not painter.isActive()


@pytest.fixture
def usual_printer():
    """Windows can make the last printer used the default. Put the person's back."""
    import ctypes
    from ctypes import wintypes

    if sys.platform != "win32":
        pytest.skip("Windows printing")
    spool = ctypes.WinDLL("winspool.drv")

    def default() -> str:
        size = wintypes.DWORD(512)
        name = ctypes.create_unicode_buffer(size.value)
        spool.GetDefaultPrinterW(name, ctypes.byref(size))
        return name.value

    usual = default()
    yield usual
    until = time.monotonic() + 2  # Windows can take a moment to change it
    while usual and default() == usual and time.monotonic() < until:
        time.sleep(0.05)
    if usual and default() != usual:
        spool.SetDefaultPrinterW(usual)
        assert default() == usual


def test_the_window_answers_all_through_a_real_print_to_pdf(
    qapp, tmp_path, monkeypatch, usual_printer
):
    from PySide6.QtCore import QTimer
    from PySide6.QtPrintSupport import QPrinterInfo

    from pdfapp import print_support

    name = "Microsoft Print to PDF"
    if name not in QPrinterInfo.availablePrinterNames():
        pytest.skip(f"no {name} here")
    out = tmp_path / "out.prn"  # not .pdf: then Qt would write it without Windows

    class Accepts:
        DialogCode = print_support.QPrintDialog.DialogCode

        def __init__(self, printer, _parent):
            printer.setPrinterName(name)
            printer.setOutputFileName(str(out))
            assert printer.outputFormat() == printer.OutputFormat.NativeFormat

        def exec(self):
            return self.DialogCode.Accepted

    monkeypatch.setattr(print_support, "QPrintDialog", Accepts)
    raw = pymupdf.open()
    raw.new_page().insert_text((72, 72), "Zebra")
    raw.save(tmp_path / "in.pdf")
    beats, closing, timer = [time.perf_counter()], [], QTimer()
    timer.timeout.connect(lambda: beats.append(time.perf_counter()))
    timer.start(20)
    close = print_support._close_job

    def timed(painter):
        closing.append(time.perf_counter())
        close(painter)
        closing.append(time.perf_counter())

    monkeypatch.setattr(print_support, "_close_job", timed)
    with PdfDocument.open(tmp_path / "in.pdf") as doc:
        print_support.print_document(None, doc, print_support.PrintOptions())
    beats.append(time.perf_counter())

    def longest(times):
        return max(b - a for a, b in zip(times, times[1:], strict=False))

    start, end = closing
    # Closing the job takes Windows 3 to 7 seconds, and used to be one long freeze.
    assert longest([start, *(b for b in beats if start < b < end), end]) < 0.5
    # Before that Windows looks the printers up: 1 to 2 seconds, longer for one
    # on the network. The app's own log calls 4 seconds a freeze.
    assert longest(beats) < 4
    with pymupdf.open(out, filetype="pdf") as made:
        assert made.page_count == 1


def test_the_window_answers_between_pages_before_the_box_is_up(qapp):
    from PySide6.QtCore import QTimer

    from pdfapp.print_support import _progress_box, _show_page_number

    beats = []
    QTimer.singleShot(0, lambda: beats.append(1))
    box = _progress_box(None, 3)
    _show_page_number(box, 0)
    assert beats and not box.isVisible()
    box.reset()
