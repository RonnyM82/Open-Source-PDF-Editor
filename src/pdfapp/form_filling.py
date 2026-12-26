"""Filling in a PDF form on the page: one :class:`FormFiller` per DocumentView.

The engine (``pdfcore.forms``) decides everything about a field: whether it may
be changed, whether an entry is allowed, what the totals become. This module
shows the boxes, takes the clicks and keys, and puts each accepted entry on the
document's undo stack as one step.

One field at a time is ACTIVE and carries a small widget over the page:

- text: a line or a tall box to type in. Enter and Tab accept, Esc gives up.
- drop-down and list: the real choices. A pick from the open list is accepted
  at once, a change made with the arrow keys when the box is left.
- tick box and radio button: only a focus ring. The click already changed it,
  and Space changes it from the keyboard.

A refused entry keeps the old value. Leaving with Tab or Enter keeps the box
open with the typed text, to be put right; clicking away drops it. The reason
is shown next to the box and in the status bar.

Filling works in Markup and Edit mode alike and depends on the document's form
filling permission, not on its editing permission.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QPen, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QWidget,
)

from pdfapp import page_coords, theme
from pdfcore import forms
from pdfcore.forms import FormField

_AUTO_SIZE = 12.0  # points: the largest an "automatic" text size gets
_SMALLEST_PX = 9  # nobody can read what they type below this
_NOTE_MS = 9000
NO_SIGNING_NOTE = (
    "A signed copy would lose this document's protection, so its owner's password "
    "is needed first. Use File > Unlock document."
)
OVERFLOW_NOTE = "This entry is longer than its box, so part of it can't be seen or printed."
_UNDO_KEYS = tuple(QKeySequence(keys)[0] for keys in ("Ctrl+Z", "Ctrl+Y", "Ctrl+Shift+Z"))
_ALIGN = {
    "left": Qt.AlignmentFlag.AlignLeft,
    "center": Qt.AlignmentFlag.AlignHCenter,
    "right": Qt.AlignmentFlag.AlignRight,
}


class _FocusRing(QWidget):
    """Marks the tick box or radio button that Space would change. The mouse
    goes straight through it to the page."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setPen(QPen(QColor(theme.accent()), 2))
        painter.drawRect(self.rect().adjusted(1, 1, -1, -1))


class _DropDown(QComboBox):
    """``picked`` fires for a choice made in the OPEN list only: stepping
    through a closed one with the arrow keys must not be one change each."""

    picked = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._listing = False
        self.activated.connect(self._on_activated)

    def showPopup(self) -> None:
        self._listing = True
        hint = self.view().sizeHintForColumn(0) + 28
        self.view().setMinimumWidth(max(hint, self.width()))
        super().showPopup()

    def show_when_released(self) -> None:
        """Open the list once the click that led here is over; its release
        would otherwise pick whatever row is under the pointer."""
        if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
            QTimer.singleShot(15, self.show_when_released)
        elif self.isVisible():
            self.showPopup()

    def _on_activated(self, _index: int) -> None:
        if self._listing:
            self._listing = False
            self.picked.emit()

    def wheelEvent(self, event) -> None:
        event.ignore()  # scrolling the page must never change a choice


class FormFiller(QObject):
    def __init__(self, view, canvas) -> None:
        super().__init__(view)
        self._view = view
        self._canvas = canvas
        self._pages: dict[int, list[FormField]] = {}
        self._lock: tuple[str | None] | None = None
        self.active: FormField | None = None
        self.editor: QWidget | None = None
        self._opened_with: object = None  # what the editor held when it opened
        self._last: tuple[int, int] | None = None  # where Tab goes on from
        self._ours = False  # the change being refreshed is our own
        self.refusal = ""  # why the last box left behind kept its old value
        self.note = QLabel(canvas.viewport())
        self.note.setWordWrap(True)
        self.note.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.note.hide()
        self._note_timer = QTimer(self)
        self._note_timer.setSingleShot(True)
        self._note_timer.setInterval(_NOTE_MS)
        self._note_timer.timeout.connect(self.note.hide)
        canvas.viewport().installEventFilter(self)
        for bar in (canvas.horizontalScrollBar(), canvas.verticalScrollBar()):
            bar.valueChanged.connect(self._place)
            bar.rangeChanged.connect(self._place)

    # --- what is on the page ----------------------------------------------
    def fields(self, n: int) -> list[FormField]:
        """The boxes of page ``n`` in Tab order (cached until a change)."""
        if n not in self._pages:
            self._pages[n] = self._view.document.form_fields(n)
        return self._pages[n]

    @property
    def lock_reason(self) -> str | None:
        """Why nothing can be filled in here, or None."""
        if self._lock is None:
            self._lock = (self._view.document.form_lock_reason(),)
        return self._lock[0]

    def field_at(self, n: int, px: float, py: float) -> FormField | None:
        """The box under a page point; the smallest one wins."""
        hits = [
            f
            for f in self.fields(n)
            if f.visible and f.bbox[0] <= px <= f.bbox[2] and f.bbox[1] <= py <= f.bbox[3]
        ]
        return min(
            hits,
            key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]),
            default=None,
        )

    def can_sign(self, item: FormField) -> bool:
        """An empty signature box. It can still be signed after somebody signed
        another one: that adds to the file and leaves their signature valid."""
        return (
            item.kind == forms.SIGNATURE
            and not item.signed
            and item.visible
            and not item.read_only
            and self.lock_reason in (None, forms.SIGNED_REASON)
        )

    def notice(self) -> str:
        """One line about the form for when its document opens, or ""."""
        doc = self._view.document
        if not doc.has_form:
            return ""
        if self.lock_reason:
            return self.lock_reason
        if any(f.fillable for n in range(doc.page_count) for f in self.fields(n)):
            return "This document is a form. Click a shaded box to fill it in."
        return ""

    def changed(self) -> None:
        """The document changed. Our own fills keep the active box; after
        anything else what it shows may be out of date, so it closes."""
        self._pages.clear()
        self._lock = None
        if self.active is not None and not self._ours:
            self.close()

    def refresh(self) -> None:
        """Redraw the shading and move the active box, after a page was shown
        or re-rendered."""
        n = self._view.current_page
        rects = []
        if self._canvas.has_page:
            locked = bool(self.lock_reason)
            rects = [
                self._scene_rect(n, f)
                for f in self.fields(n)
                if self.can_sign(f) or (f.fillable and not locked)
            ]
        self._canvas.set_field_rects(rects)
        self._place()

    def _scene_rect(self, n: int, item: FormField) -> tuple[float, float, float, float]:
        doc = self._view.document
        return page_coords.page_rect_to_scene(
            item.bbox,
            render_zoom=self._canvas.render_zoom,
            rotation=doc.page_rotation(n),
            page_size_pts=doc.page_size(n),
        )

    # --- mouse ---------------------------------------------------------------
    def hover(self, n: int, px: float, py: float) -> bool:
        """Show the pointer and hint for the box under it. False if none."""
        item = self.field_at(n, px, py)
        if item is None:
            return False
        kind, cursor = "field_locked", Qt.CursorShape.ArrowCursor
        if self.can_sign(item):
            kind, cursor = "field_sign", Qt.CursorShape.PointingHandCursor
        elif not self.lock_reason:
            if item.kind == forms.BUTTON:
                kind, cursor = "field_button", Qt.CursorShape.PointingHandCursor
            elif item.fillable:
                typed = item.kind == forms.TEXT
                kind = "field_text" if typed else "field_choice"
                cursor = Qt.CursorShape.IBeamCursor if typed else Qt.CursorShape.PointingHandCursor
        self._canvas.set_field_hover(kind, cursor)
        self._canvas.viewport().setToolTip(item.label)
        return True

    def press(self, n: int, px: float, py: float) -> bool:
        """A click at a page point. True when the form used it up."""
        if not self.refusal:  # this click may be what caused the note
            self.note.hide()
        item = self.field_at(n, px, py)
        if item is None:
            return False
        if self.can_sign(item):
            if self.refusal:
                pass  # this click left an entry behind: its note comes first
            elif self._view.document.permissions.can_modify:
                self._view.signatureBoxClicked.emit(n, item.name)
            else:  # the same rule as the Sign menu
                self.say(NO_SIGNING_NOTE, item)
            return True
        if self.lock_reason:
            self.say(self.lock_reason, item)
            return False
        if item.kind == forms.BUTTON:
            self._press_button(item)
            return True
        if not item.fillable:
            self.say(forms.READ_ONLY_REASON, item)
            return False
        if item.kind in (forms.CHECKBOX, forms.RADIO):
            self.open(item)
            self._toggle()
            return True
        self.open(item)
        if isinstance(self.editor, _DropDown):
            self.editor.show_when_released()
        elif isinstance(self.editor, QLineEdit):
            where = self.editor.mapFrom(self._canvas.viewport(), self._to_viewport(n, px, py))
            self.editor.setCursorPosition(self.editor.cursorPositionAt(where))
        return True

    def _to_viewport(self, n: int, px: float, py: float) -> QPoint:
        doc = self._view.document
        sx, sy = page_coords.page_to_scene(
            px,
            py,
            render_zoom=self._canvas.render_zoom,
            rotation=doc.page_rotation(n),
            page_size_pts=doc.page_size(n),
        )
        return self._canvas.mapFromScene(sx, sy)

    def _press_button(self, item: FormField) -> None:
        action = self._view.document.form_button_action(item.page_index, item.xref)
        if action.kind != "reset":
            self.say(action.message, item)
        elif self.confirm_reset():
            self._apply(
                "Reset form",
                item,
                lambda doc: doc.reset_form(action.names, exclude=action.exclude),
            )

    def confirm_reset(self) -> bool:
        if not self._view.isVisible():
            return True
        answer = QMessageBox.question(
            self._view,
            "Reset form",
            "This puts the form back to how it started and clears what you filled in.\n\n"
            "You can get it back with Undo. Reset the form?",
        )
        return answer == QMessageBox.StandardButton.Yes

    # --- the active box ------------------------------------------------------
    def open(self, item: FormField, *, by_key: bool = False) -> None:
        """Make ``item`` the active box and give it the keyboard."""
        self.close()
        self._view._clear_selection()  # or Delete would act on that instead
        self.active = item
        self._last = (item.page_index, self._index(item))
        parent = self._canvas.viewport()
        if item.kind in (forms.CHECKBOX, forms.RADIO):
            editor = _FocusRing(parent)
        elif item.kind == forms.COMBO:
            editor = self._make_drop_down(item, parent)
        elif item.kind == forms.LIST:
            editor = self._make_list(item, parent)
        elif item.multiline:
            text = item.typed_value.replace("\r\n", "\n").replace("\r", "\n")
            editor = QPlainTextEdit(text, parent)
            editor.moveCursor(QTextCursor.MoveOperation.End)
            editor.textChanged.connect(self._typed)
        else:
            editor = QLineEdit(item.typed_value, parent)
            editor.setAlignment(_ALIGN.get(item.align, _ALIGN["left"]))
            if item.max_length and len(item.value) <= item.max_length:
                editor.setMaxLength(item.max_length)
                editor.inputRejected.connect(self._on_too_long)
            editor.textEdited.connect(self._typed)
            if by_key:
                editor.selectAll()
        self.editor = editor
        self._opened_with = self._entry()
        editor.installEventFilter(self)
        if isinstance(editor, QComboBox) and editor.lineEdit() is not None:
            editor.lineEdit().installEventFilter(self)
            editor.lineEdit().textEdited.connect(self._typed)
        self._place()
        editor.show()
        editor.raise_()
        editor.setFocus(Qt.FocusReason.OtherFocusReason)

    def _make_drop_down(self, item: FormField, parent: QWidget) -> _DropDown:
        combo = _DropDown(parent)
        combo.setEditable(item.editable)
        if item.editable:
            combo.setCompleter(None)  # it would turn "1" into "10" on leaving
        combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        combo.addItems([c.label for c in item.choices])
        combo.setCurrentIndex(item.selected[0] if item.selected else -1)
        if item.editable and not item.selected:
            combo.setEditText(item.typed_value)
        combo.picked.connect(self._on_picked)
        combo.currentIndexChanged.connect(self._typed)
        return combo

    def _make_list(self, item: FormField, parent: QWidget) -> QListWidget:
        rows = QListWidget(parent)
        rows.setSelectionMode(
            QAbstractItemView.SelectionMode.MultiSelection
            if item.multi_select
            else QAbstractItemView.SelectionMode.SingleSelection
        )
        rows.addItems([c.label for c in item.choices])
        for i in item.selected:
            rows.item(i).setSelected(True)
        if item.selected:
            rows.scrollToItem(rows.item(item.selected[0]))
        rows.itemSelectionChanged.connect(self._typed)
        if not item.multi_select:
            rows.itemClicked.connect(self._on_picked)
        return rows

    def _index(self, item: FormField) -> int:
        xrefs = [f.xref for f in self.fields(item.page_index)]
        return xrefs.index(item.xref) if item.xref in xrefs else 0

    def close(self) -> None:
        """Put the active box away without storing anything."""
        editor, self.editor, self.active = self.editor, None, None
        if editor is None:
            return
        if editor.hasFocus() or editor.isAncestorOf(QApplication.focusWidget() or self.note):
            self._canvas.setFocus()  # or Qt would hand it to a toolbar control
        editor.removeEventFilter(self)
        editor.hide()
        editor.deleteLater()

    def _entry(self):
        """What the active box holds now, as the engine takes it."""
        editor = self.editor
        if isinstance(editor, QPlainTextEdit):
            return editor.toPlainText()
        if isinstance(editor, QLineEdit):
            return editor.text()
        if isinstance(editor, QListWidget):
            return tuple(sorted(i.row() for i in editor.selectedIndexes()))
        if isinstance(editor, QComboBox):
            index = editor.currentIndex()
            if editor.isEditable() and editor.currentText() != editor.itemText(index):
                return editor.currentText()
            return index if index >= 0 else ""
        return None

    @property
    def has_unsaved_entry(self) -> bool:
        """True while something typed or picked is not in the document yet."""
        return self.editor is not None and self._entry() != self._opened_with

    def _typed(self, *_args) -> None:
        self.note.hide()
        self._view.stateChanged.emit()

    def _on_too_long(self) -> None:
        if self.active is not None and len(self.editor.text()) >= self.active.max_length:
            limit = self.active.max_length
            self.say(
                f"This box holds {limit} character{'' if limit == 1 else 's'} at most.",
                self.active,
            )

    def _on_picked(self, *_args) -> None:
        if not self.accept() and self.active is not None:
            self.open(self.active)  # refused: show the old choice again

    def accept(self) -> bool:
        """Store what the active box holds. False when the form refused it."""
        if self.active is None or not self.has_unsaved_entry:
            return True
        entry, item = self._entry(), self.active
        ok = self._apply(
            "Fill in form", item, lambda doc: doc.fill_field(item.page_index, item.xref, entry)
        )
        if ok and self.editor is not None:
            self._opened_with = self._entry()
            self._view.stateChanged.emit()
        return ok

    def leave(self) -> bool:
        """Clicking away: keep the entry if the form takes it, then close.
        False when it was refused, with the reason in ``refusal``."""
        ok = self.accept()
        self.refusal = "" if ok else self.note.text()
        self.close()
        if not ok:
            self._view.stateChanged.emit()  # nothing is unsaved any more
        return ok

    def _toggle(self) -> None:
        item = self.active
        self._apply(
            "Fill in form",
            item,
            lambda doc: doc.fill_field(item.page_index, item.xref, not item.checked),
        )

    def _apply(self, label: str, item: FormField, change) -> bool:
        """Run one change; put it on the undo stack only if it did something.

        Nothing is pushed for a refusal or a no-op, because a push throws away
        everything that could be redone.
        """
        view = self._view
        doc = view.document
        before = doc.snapshot()
        try:
            result = change(doc)
        except forms.FormError as exc:  # the engine left the document alone
            self.say(str(exc), item)
            return False
        except Exception as exc:  # noqa: BLE001 - never lose the document to a bad form
            doc.restore(before)
            self.close()
            self.say(f"This box could not be filled in ({exc}).", item)
            return False
        if result.changed:
            self._ours = True
            try:
                view.push_finished(label, before, ("pages", result.pages))
            finally:
                self._ours = False
            if self.active is not None:
                self.active = next(
                    (f for f in self.fields(self.active.page_index) if f.xref == self.active.xref),
                    self.active,
                )
        if result.overflow:
            self.say(OVERFLOW_NOTE, item)
        return True

    # --- keyboard --------------------------------------------------------------
    def step(self, delta: int) -> bool:
        """Tab: accept the active box and go to the next one that can be
        filled, on another page if need be. False if there is none."""
        if self.lock_reason:
            return False
        if self.active is not None and not self.accept():
            if hasattr(self.editor, "selectAll"):
                self.editor.selectAll()
            return True  # the box stays open for the entry to be put right
        target = self._next(delta)
        if target is None:
            return False
        overflow = self.note.text() if self.note.text() == OVERFLOW_NOTE else ""
        if target.page_index != self._view.current_page:
            self.close()
            self._view.go_to_page(target.page_index)
        x0, y0, x1, y1 = self._scene_rect(target.page_index, target)
        self._canvas.ensureVisible(QRectF(x0, y0, x1 - x0, y1 - y0), 40, 40)
        self.open(target, by_key=True)
        if not overflow:
            self.note.hide()
        return True

    def _next(self, delta: int) -> FormField | None:
        count = self._view.page_count
        page, index = self._last or (self._view.current_page, -1 if delta > 0 else 0)
        if self.active is None and page != self._view.current_page:
            page, index = self._view.current_page, -1 if delta > 0 else 0
        for turn in range(count + 1):
            n = (page + turn * delta) % count
            items = self.fields(n)
            order = range(len(items)) if delta > 0 else range(len(items) - 1, -1, -1)
            for i in order:
                past = turn > 0 or (i > index if delta > 0 else i < index)
                if past and items[i].fillable:
                    return items[i]
        return None

    def eventFilter(self, watched, event) -> bool:
        if watched is self._canvas.viewport():
            if event.type() == QEvent.Type.Resize:
                QTimer.singleShot(0, self._place)
            return False
        if event.type() == QEvent.Type.ShortcutOverride and self._is_undo_key(event):
            # A text box claims these keys even with nothing typed to undo. A box
            # is nearly always open here, so the document would never get them.
            # A choice made with the arrow keys leaves the box nothing to undo.
            line = self.editor.lineEdit() if isinstance(self.editor, QComboBox) else None
            choice = isinstance(self.editor, QComboBox) and not (line and line.isUndoAvailable())
            if self.editor is not None and (choice or not self.has_unsaved_entry):
                event.ignore()
                return True
            return False
        if event.type() == QEvent.Type.ShortcutOverride:
            if self.editor is not None and event.matches(QKeySequence.StandardKey.DeleteEndOfWord):
                event.accept()  # in Edit mode these keys delete the PAGE
                return True
            return False
        if event.type() != QEvent.Type.KeyPress or self.editor is None:
            return False
        key = event.key()
        if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            back = (
                key == Qt.Key.Key_Backtab or event.modifiers() & Qt.KeyboardModifier.ShiftModifier
            )
            self.step(-1 if back else 1)
            return True
        if key == Qt.Key.Key_Escape:
            self.note.hide()
            self.close()
            self._view.stateChanged.emit()
            return True
        if isinstance(self.editor, _FocusRing):
            if key == Qt.Key.Key_Space:
                self.note.hide()
                self._toggle()
                return True
            return False
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            tall = isinstance(self.editor, QPlainTextEdit)
            if tall and not event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                return False  # a new line
            if self.accept():
                self.close()
            return True
        return False

    @staticmethod
    def _is_undo_key(event) -> bool:
        return event.keyCombination() in _UNDO_KEYS

    # --- drawing -----------------------------------------------------------------
    def say(self, message: str, item: FormField) -> None:
        """Explain something about ``item``, beside it and in the status bar."""
        self.note.setText(message)
        self.note.setStyleSheet(theme.form_note_qss())
        self.note.setMaximumWidth(340)
        self.note.setFixedWidth(min(340, self.note.fontMetrics().horizontalAdvance(message) + 28))
        self.note.adjustSize()
        self._note_for = item
        self.note.show()
        self.note.raise_()
        self._place()
        self._note_timer.start()
        self._view.editWarning.emit(message)

    def _viewport_rect(self, item: FormField) -> QRect:
        x0, y0, x1, y1 = self._scene_rect(item.page_index, item)
        return self._canvas.mapFromScene(QRectF(x0, y0, x1 - x0, y1 - y0)).boundingRect()

    def _place(self, *_args) -> None:
        """Put the active box and the note where their field is on screen."""
        if self.editor is not None and self.active.page_index == self._view.current_page:
            self._place_editor(self._viewport_rect(self.active))
        if not self.note.isHidden():
            item = self._note_for
            if item.page_index != self._view.current_page:
                self.note.hide()
                return
            box = self._viewport_rect(item)
            if self.editor is not None and self.active.xref == item.xref:
                box = box.united(self.editor.geometry())
            area = self._canvas.viewport().rect()
            y = box.bottom() + 5
            if y + self.note.height() > area.bottom():
                y = box.top() - self.note.height() - 5
            x = min(box.left(), area.right() - self.note.width() - 4)
            self.note.move(max(4, x), max(4, y))

    def _place_editor(self, box: QRect) -> None:
        item, editor, zoom = self.active, self.editor, self._canvas.zoom
        if isinstance(editor, _FocusRing):
            editor.setGeometry(box.adjusted(-3, -3, 3, 3))
            return
        turned = item.rotation + self._view.document.page_rotation(item.page_index)
        if turned % 180 == 90:  # typing is always level, so swap the sides
            box = QRect(box.topLeft(), QSize(max(box.height(), 120), box.width()))
        points = box.height() / zoom
        size = item.font_size or min(_AUTO_SIZE, points * 0.7 if not item.multiline else 9.0)
        font = QFont("Arial")
        font.setPixelSize(max(_SMALLEST_PX, round(size * zoom)))
        editor.setStyleSheet(theme.form_editor_qss(font.pixelSize()))
        editor.setFont(font)
        line = editor.fontMetrics().height() + 4
        rows = {QPlainTextEdit: 2, QListWidget: 3}.get(type(editor), 1)
        height = max(box.height(), line * rows)
        width = max(box.width(), 60 if rows == 1 else 120)
        if isinstance(editor, QComboBox):
            width = max(width, 72)
        area = self._canvas.viewport().rect()
        x = max(min(box.left(), area.right() - width), min(box.left(), 0))
        editor.setGeometry(x, box.center().y() - height // 2, width, height)
