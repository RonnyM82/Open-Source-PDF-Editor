"""Number boxes must show their number.

PySide6 6.11.3 squeezes the text area of a styled spin box with its buttons
turned off to 1 pixel, so the toolbar showed "/ 3" with no page number.
"""

import pytest
from PySide6.QtWidgets import QAbstractSpinBox

from pdfapp import theme
from pdfapp.main_window import MainWindow


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_every_number_box_in_the_window_has_room_for_its_number(theme_app, qapp, text_pdf, mode):
    theme.apply_theme(qapp, mode)
    window = MainWindow()
    try:
        window.resize(1600, 900)
        window.open_path(text_pdf)
        window.show()
        qapp.processEvents()
        assert window._page_spin.isVisible()
        for box in window.findChildren(QAbstractSpinBox):
            if box.isVisible():
                needed = box.fontMetrics().horizontalAdvance("999")
                assert box.lineEdit().width() >= needed, box.objectName() or type(box).__name__
    finally:
        window.close()
