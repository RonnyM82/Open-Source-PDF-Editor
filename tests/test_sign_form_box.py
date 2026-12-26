"""Signing in a form's own signature box, by clicking it."""

from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

import form_builder as fb
from pdfapp.main_window import MainWindow
from pdfcore import forms, signing
from pdfcore.document import PdfDocument

TAX = Path(__file__).parent.parent / "samples" / "IR330.pdf"
BOX = (100, 400, 300, 450)


@pytest.fixture(scope="session")
def signer(signer_p12):
    return signing.load_pkcs12_signer(signer_p12.path, signer_p12.password)


def _form(tmp_path, boxes=("signature",)) -> Path:
    b = fb.FormBuilder(pages=1)
    b.field(0, (100, 60, 300, 80), "name")
    b.field(0, (100, 100, 200, 120), "qty", scripts=fb.NUMBER)
    for i, name in enumerate(boxes):
        b.field(0, (100, 400 + 70 * i, 300, 450 + 70 * i), name, ft="Sig")
    return b.save(tmp_path / "form.pdf")


def _checks(path: Path):
    return signing.verify_pdf_signatures(path.read_bytes())


def _dark(path: Path, rect, page=0) -> int:
    with pymupdf.open(path) as doc:
        pix = doc[page].get_pixmap(clip=rect, colorspace=pymupdf.csGRAY, dpi=144)
        return sum(v < 140 for v in pix.samples)


@pytest.mark.parametrize("image", [False, True])
def test_signing_an_existing_box(tmp_path, signer, sample_png, image):
    out = tmp_path / "signed.pdf"
    with PdfDocument.open(_form(tmp_path)) as doc:
        doc.fill_field(0, doc.form_fields(0)[0].xref, "Kiri")
        doc.save_signed(
            out, signer, field_name="signature", image_path=sample_png if image else None
        )
    (check,) = _checks(out)
    assert (check.field_name, check.intact, check.valid, check.tampered) == (
        "signature",
        True,
        True,
        False,
    )
    assert _dark(out, BOX) > 100, "the signature shows in its box"
    with PdfDocument.open(out) as signed:
        fields = signed.form_fields(0)
        assert [f.name for f in fields] == ["name", "qty", "signature"], "no second box"
        assert fields[0].value == "Kiri"
        with pytest.raises(forms.FieldLocked, match="already been signed"):
            signed.fill_field(0, fields[0].xref, "Someone else")


def test_an_image_still_needs_somewhere_to_go(text_pdf, signer, sample_png):
    with pytest.raises(ValueError, match="rectangle"):
        signing.sign_pdf_bytes(text_pdf.read_bytes(), signer, image_path=sample_png)


@pytest.fixture
def window(qapp):
    made = MainWindow()
    yield made
    made.close()


def _press(view, name: str) -> None:
    field = next(f for f in view.document.form_fields(0) if f.name == name)
    x0, y0, x1, y1 = field.bbox
    view._commit_open_editor()
    view._on_select_drag_started(*view._page_point_to_scene((x0 + x1) / 2, (y0 + y1) / 2, 0))


def _catch_flow(window, monkeypatch) -> list:
    asked = []
    monkeypatch.setattr(window, "_run_sign_flow", lambda view, **kw: asked.append(kw))
    return asked


@pytest.mark.parametrize("edit_mode", [False, True])
def test_clicking_the_box_opens_the_sign_window(window, tmp_path, monkeypatch, edit_mode):
    window.open_path(_form(tmp_path))
    view = window.active_view
    view.set_edit_mode(edit_mode)
    asked = _catch_flow(window, monkeypatch)
    _press(view, "signature")
    assert asked == [{"page_index": 0, "rect": None, "field_name": "signature"}]


def test_a_protected_form_is_not_signed_without_its_password(window, tmp_path, monkeypatch):
    """Signing makes an unprotected copy, which filling alone does not allow."""
    path = tmp_path / "protected.pdf"
    with pymupdf.open(_form(tmp_path)) as doc:
        doc.save(
            path,
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            owner_pw="owner",
            permissions=pymupdf.PDF_PERM_FORM,
        )
    window.open_path(path)
    view = window.active_view
    asked, said = _catch_flow(window, monkeypatch), []
    view.editWarning.connect(said.append)
    _press(view, "signature")
    assert asked == [] and "Unlock document" in said[-1]
    assert view.document.unlock("owner")
    _press(view, "signature")
    assert len(asked) == 1


def test_what_is_being_typed_is_signed_too(window, tmp_path, signer):
    from PySide6.QtTest import QTest

    window.open_path(_form(tmp_path))
    view = window.active_view
    _press(view, "name")
    QTest.keyClicks(view.forms.editor, "Kiri")
    window._run_sign_flow(view, page_index=0, rect=None, field_name="signature")
    out = tmp_path / "signed.pdf"
    assert window._execute_signing(view, out, signer, field_name="signature") is not None
    signed = window.active_view
    assert signed.path == out and signed.document.form_fields(0)[0].value == "Kiri"
    assert not view.document.has_signatures(), "the open form itself stays unsigned"


def test_the_signed_copy_is_locked_with_a_reason(window, tmp_path, signer):
    window.open_path(_form(tmp_path))
    out = tmp_path / "signed.pdf"
    window._execute_signing(window.active_view, out, signer, field_name="signature")
    view = window.active_view
    said = []
    view.editWarning.connect(said.append)
    for name in ("name", "signature"):
        _press(view, name)
        assert view.forms.editor is None
        assert "already been signed" in said[-1]
    assert view._canvas._field_rects == []


def test_a_second_person_signs_the_next_box(window, tmp_path, signer, monkeypatch):
    window.open_path(_form(tmp_path, boxes=("first", "second")))
    one, two = tmp_path / "one.pdf", tmp_path / "two.pdf"
    window._execute_signing(window.active_view, one, signer, field_name="first")
    view = window.active_view
    assert len(view._canvas._field_rects) == 1, "only the empty signature box is still shaded"
    with monkeypatch.context() as patch:
        asked = _catch_flow(window, patch)
        _press(view, "second")
        assert asked[0]["field_name"] == "second"
    assert window._execute_signing(view, two, signer, field_name="second") is not None
    checks = _checks(two)
    assert [c.field_name for c in checks] == ["first", "second"]
    assert all(c.intact and c.valid and not c.tampered for c in checks)


def test_a_second_signature_is_refused_if_it_breaks_the_first(window, tmp_path, signer):
    """The first signer's box can lock the whole form, the other box included."""
    b = fb.FormBuilder(pages=1)
    lock = "/Lock<</Type/SigFieldLock/Action/All>>"
    b.field(0, (100, 400, 300, 450), "first", ft="Sig", extra=lock)
    b.field(0, (100, 470, 300, 520), "second", ft="Sig")
    window.open_path(b.save(tmp_path / "form.pdf"))
    one, two = tmp_path / "one.pdf", tmp_path / "two.pdf"
    assert window._execute_signing(window.active_view, one, signer, field_name="first")
    view = window.active_view
    assert window._execute_signing(view, two, signer, field_name="second") is None
    assert not two.exists()
    assert "would break" in window.statusBar().currentMessage()
    (check,) = _checks(one)
    assert check.intact and check.valid


@pytest.mark.skipif(not TAX.exists(), reason="sample form not present")
@pytest.mark.parametrize("image", [False, True])
def test_signing_the_filled_tax_form(tmp_path, signer, sample_png, image):
    out = tmp_path / "signed.pdf"
    with PdfDocument.open(TAX) as doc:
        page, box = next(
            (n, f)
            for n in range(doc.page_count)
            for f in doc.form_fields(n)
            if f.kind == "signature"
        )
        name = next(f for f in doc.form_fields(0) if f.fillable and not f.max_length)
        doc.fill_field(0, name.xref, "Māia Example")
        doc.save_signed(out, signer, field_name=box.name, image_path=sample_png if image else None)
    (check,) = _checks(out)
    assert check.intact and check.valid and not check.tampered
    assert _dark(out, box.bbox, page) > 50
    with PdfDocument.open(out) as signed:
        assert "already been signed" in signed.form_lock_reason()
        assert any(f.value == "Māia Example" for f in signed.form_fields(0))
