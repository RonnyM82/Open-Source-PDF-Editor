"""Page commands must leave PDF forms working (F1, docs/form-filling-plan.md).

A widget is only the box drawn on a page. It is a working field only while the
document's form definition (AcroForm) still lists it, so every check here saves,
reopens and compares BOTH: the boxes on each page and the fields the form knows.
"""

from __future__ import annotations

import re
from collections import namedtuple
from pathlib import Path

import pymupdf
import pytest

import form_builder as fb
from pdfcore import pages, signing
from pdfcore.document import PdfDocument

SAMPLES = Path(__file__).resolve().parents[1] / "samples"
PAGE_COUNT = 4
USER_PW, OWNER_PW = "form-user", "form-owner"

FormPDF = namedtuple("FormPDF", ["path", "pages", "calc_order"])


def _build_form(path: Path, **save_kwargs) -> None:
    """A 4-page form: a plain field per page, one field shown on pages 0 and 2,
    nested names, totals in a deliberate order, a document script and a
    "next page" button."""
    doc = pymupdf.open()
    for i in range(PAGE_COUNT):
        page = doc.new_page()
        page.insert_text((72, 72), f"PAGE-BODY-{i}")
        w = pymupdf.Widget()
        w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        w.field_name = f"text{i}"
        w.field_value = f"value {i}"
        w.rect = pymupdf.Rect(72, 100, 250, 120)
        page.add_widget(w)

    def new(body: str = "<<>>") -> int:
        xref = doc.get_new_xref()
        doc.update_object(xref, body)
        return xref

    def box(page_no: int, top: int, extra: str) -> int:
        page_xref = doc[page_no].xref
        xref = new(
            f"<</Type/Annot/Subtype/Widget/F 4/Rect[72 {822 - top} 250 {842 - top}]"
            f"/P {page_xref} 0 R/DA(/Helv 10 Tf 0 g){extra}>>"
        )
        annots = doc.xref_get_key(page_xref, "Annots")[1]
        doc.xref_set_key(page_xref, "Annots", f"{annots[:-1]} {xref} 0 R]")
        return xref

    shared, top, a, b = new(), new(), new(), new()
    kids = [box(n, 140, f"/Parent {shared} 0 R") for n in (0, 2)]
    doc.update_object(shared, f"<</FT/Tx/T(shared)/V(same)/Kids[{kids[0]} 0 R {kids[1]} 0 R]>>")
    a_name = box(0, 180, f"/Parent {a} 0 R/FT/Tx/T(name)/V(first)")
    a_other = box(3, 180, f"/Parent {a} 0 R/FT/Tx/T(other)/V(third)")
    b_name = box(1, 180, f"/Parent {b} 0 R/FT/Tx/T(name)/V(second)")
    doc.update_object(a, f"<</T(a)/Parent {top} 0 R/Kids[{a_name} 0 R {a_other} 0 R]>>")
    doc.update_object(b, f"<</T(b)/Parent {top} 0 R/Kids[{b_name} 0 R]>>")
    doc.update_object(top, f"<</T(top)/Kids[{a} 0 R {b} 0 R]>>")
    button = box(0, 220, f"/FT/Btn/Ff 65536/T(next)/A<</S/GoTo/D[{doc[3].xref} 0 R /Fit]>>")

    catalog = doc.pdf_catalog()
    fields = doc.xref_get_key(catalog, "AcroForm/Fields")[1]
    doc.xref_set_key(
        catalog, "AcroForm/Fields", f"{fields[:-1]} {shared} 0 R {top} 0 R {button} 0 R]"
    )
    font = new("<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>")
    doc.xref_set_key(catalog, "AcroForm/DR", f"<</Font<</Helv {font} 0 R>>>>")
    # Page 1's total is worked out BEFORE page 0's.
    doc.xref_set_key(catalog, "AcroForm/CO", f"[{b_name} 0 R {a_name} 0 R]")
    script = new("<</S/JavaScript/JS(var formScript = 1;)>>")
    doc.xref_set_key(catalog, "Names", f"<</JavaScript<</Names[(s) {script} 0 R]>>>>")
    doc.save(str(path), **save_kwargs)
    doc.close()


FORM_PAGES = [
    {"text0": "value 0", "shared": "same", "top.a.name": "first", "next": ""},
    {"text1": "value 1", "top.b.name": "second"},
    {"text2": "value 2", "shared": "same"},
    {"text3": "value 3", "top.a.other": "third"},
]
CALC_ORDER = ["top.b.name", "top.a.name"]


@pytest.fixture
def form_pdf(tmp_path) -> FormPDF:
    path = tmp_path / "form.pdf"
    _build_form(path)
    return FormPDF(path, FORM_PAGES, CALC_ORDER)


def _refs(doc, xref, key) -> list[int]:
    kind, value = doc.xref_get_key(xref, key)
    if kind == "xref":  # the array is stored as an object of its own
        value = doc.xref_object(int(value.split()[0]))
    return [int(x) for x in re.findall(r"(\d+) 0 R", value)] if kind != "null" else []


def _full_name(doc, xref) -> str:
    parts = []
    while xref:
        kind, value = doc.xref_get_key(xref, "T")
        if kind == "string":
            parts.insert(0, value)
        kind, value = doc.xref_get_key(xref, "Parent")
        xref = int(value.split()[0]) if kind == "xref" else 0
    return ".".join(parts)


def _boxes(doc) -> list[dict[str, str]]:
    return [{w.field_name: w.field_value or "" for w in page.widgets()} for page in doc]


def _box_xrefs(doc) -> set[int]:
    return {w.xref for page in doc for w in page.widgets()}


def _calc_order(doc) -> list[str]:
    return [_full_name(doc, x) for x in _refs(doc, doc.pdf_catalog(), "AcroForm/CO")]


def _form_leaves(doc) -> list[int]:
    """Every box reachable from the form definition, walked from the top."""
    leaves: list[int] = []

    def walk(xref):
        kids = _refs(doc, xref, "Kids")
        for kid in kids:
            assert _refs(doc, kid, "Parent") == [] or doc.xref_get_key(kid, "Parent")[1] == (
                f"{xref} 0 R"
            )
            walk(kid)
        if not kids:
            leaves.append(xref)

    for field in _refs(doc, doc.pdf_catalog(), "AcroForm/Fields"):
        assert doc.xref_get_key(field, "Parent")[0] == "null"
        walk(field)
    return leaves


def _assert_working(path, expected, calc_order=None, password=None) -> None:
    """The saved file shows ``expected`` per page and the form owns every box."""
    with pymupdf.open(str(path)) as doc:
        if password:
            assert doc.authenticate(password)
        assert _boxes(doc) == expected
        leaves = _form_leaves(doc)
        assert len(leaves) == len(set(leaves))
        assert set(leaves) == _box_xrefs(doc)
        if any(expected):
            assert doc.is_form_pdf
            assert "Font" in doc.xref_get_key(doc.pdf_catalog(), "AcroForm/DR")[1]
        if calc_order is not None:
            assert _calc_order(doc) == calc_order


def _has_form_script(path) -> bool:
    with pymupdf.open(str(path)) as doc:
        return "Names" in doc.xref_get_key(doc.pdf_catalog(), "Names/JavaScript")[1]


def _page_objects(path) -> int:
    with pymupdf.open(str(path)) as doc:
        return sum(doc.xref_get_key(x, "Type")[1] == "/Page" for x in range(1, doc.xref_length()))


# --- extract --------------------------------------------------------------


@pytest.mark.parametrize("selected", [[0], [1], [2, 0], [3, 1, 2], [0, 1, 2, 3]])
def test_extract_keeps_fields_in_output_and_open_document(form_pdf, tmp_path, selected):
    out, saved = tmp_path / "out.pdf", tmp_path / "saved.pdf"
    with PdfDocument.open(form_pdf.path) as doc:
        doc.extract_pages(selected, out)
        doc.extract_pages(selected, out)  # a second run must behave the same
        doc.save(saved)
    expected = [form_pdf.pages[n] for n in selected]
    present = {name for page in expected for name in page}
    _assert_working(out, expected, [n for n in CALC_ORDER if n in present])
    _assert_working(saved, form_pdf.pages, CALC_ORDER)
    assert _has_form_script(out) and _has_form_script(saved)


def test_extract_then_save_in_place_keeps_the_open_form(form_pdf, tmp_path):
    with PdfDocument.open(form_pdf.path) as doc:
        doc.extract_pages([1], tmp_path / "out.pdf")
        doc.save_in_place()
    _assert_working(form_pdf.path, form_pdf.pages, CALC_ORDER)


def test_extract_carries_nothing_from_unselected_pages(form_pdf, tmp_path):
    """Page 0 shares a field with page 2 and has a button to page 3; neither
    may smuggle those pages into the extracted file."""
    out = tmp_path / "out.pdf"
    with PdfDocument.open(form_pdf.path) as doc:
        doc.extract_pages([0], out)
    assert _page_objects(out) == 1


def test_extract_uses_unsaved_form_state(form_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    with PdfDocument.open(form_pdf.path) as doc:
        doc.reorder([3, 2, 1, 0])
        doc.extract_pages([0], out)
    _assert_working(out, [form_pdf.pages[3]])


def test_extract_from_form_keeps_text_box_identity(form_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    with PdfDocument.open(form_pdf.path) as doc:
        doc.add_box(2, (72, 300, 200, 320), "typed")
        doc.extract_pages([1, 2], out)
    with PdfDocument.open(out) as doc:
        assert [(b.page, b.text) for b in doc.boxes()] == [(1, "typed")]


# --- split ----------------------------------------------------------------


@pytest.mark.parametrize(
    "ranges",
    [[(0, 0), (1, 1), (2, 2), (3, 3)], [(0, 1), (2, 3)], [(0, 2), (1, 3)], [(0, 3)]],
)
def test_split_keeps_fields_in_every_output(form_pdf, tmp_path, ranges):
    before = form_pdf.path.read_bytes()
    outputs = pages.split(form_pdf.path, ranges, tmp_path / "parts")
    for (start, end), out in zip(ranges, outputs, strict=True):
        expected = form_pdf.pages[start : end + 1]
        present = {name for page in expected for name in page}
        _assert_working(out, expected, [n for n in CALC_ORDER if n in present])
        assert _page_objects(out) == end - start + 1
        assert _has_form_script(out)
    assert form_pdf.path.read_bytes() == before


# --- reorder --------------------------------------------------------------


def test_reorder_keeps_the_form(form_pdf, tmp_path):
    out = tmp_path / "out.pdf"
    order = [2, 0, 3, 1]
    with PdfDocument.open(form_pdf.path) as doc:
        doc.reorder(order)
        doc.reorder([1, 0, 2, 3])  # and again, on the already reordered document
        doc.save(out)
    _assert_working(out, [form_pdf.pages[n] for n in (0, 2, 3, 1)], CALC_ORDER)
    assert _has_form_script(out)


def test_undo_and_redo_of_a_reorder_keep_the_form(qapp, form_pdf, tmp_path):
    from pdfapp.document_view import DocumentView

    view = DocumentView(PdfDocument.open(form_pdf.path))
    try:
        moved = [form_pdf.pages[n] for n in (1, 0, 2, 3)]
        for step, expected in (
            (view.move_page_down, moved),
            (view.undo_stack.undo, form_pdf.pages),
            (view.undo_stack.redo, moved),
        ):
            step()
            out = tmp_path / "step.pdf"
            view.document.save(out)
            _assert_working(out, expected, CALC_ORDER)
    finally:
        view.document.close()


# --- password-protected forms ---------------------------------------------


@pytest.mark.parametrize("user_pw", ["", USER_PW])
def test_protected_form_survives_extract_reorder_and_undo(tmp_path, user_pw):
    path = tmp_path / "locked.pdf"
    _build_form(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw=OWNER_PW, user_pw=user_pw)
    out, moved, undone = (tmp_path / n for n in ("out.pdf", "moved.pdf", "undone.pdf"))
    with PdfDocument.open(path, password=OWNER_PW) as doc:
        doc.extract_pages([2, 0], out)
        before = doc.snapshot()
        doc.reorder([3, 2, 1, 0])
        doc.save(moved)
        doc.restore(before)
        doc.save(undone)
    # An extracted page has always been a new, unprotected file.
    _assert_working(out, [FORM_PAGES[2], FORM_PAGES[0]])
    _assert_working(moved, FORM_PAGES[::-1], CALC_ORDER, password=OWNER_PW)
    _assert_working(undone, FORM_PAGES, CALC_ORDER, password=OWNER_PW)
    with PdfDocument.open(moved, password=OWNER_PW) as doc:
        assert doc.is_protected


@pytest.mark.parametrize("in_place", [False, True], ids=["save", "save_in_place"])
@pytest.mark.parametrize("user_pw", ["", USER_PW], ids=["owner_only", "user_and_owner"])
def test_signing_a_protected_form_leaves_the_original_readable(
    tmp_path, signer_p12, user_pw, in_place
):
    """The signed copy is unprotected; making it must not garble the text
    strings in later protected saves (or undo snapshots) of the original."""
    path = tmp_path / "locked.pdf"
    _build_form(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw=OWNER_PW, user_pw=user_pw)
    signer = signing.load_pkcs12_signer(signer_p12.path, signer_p12.password)
    signed, undone = tmp_path / "signed.pdf", tmp_path / "undone.pdf"
    saved = path if in_place else tmp_path / "saved.pdf"
    # Open the way a recipient does: with the user password, or with none.
    with PdfDocument.open(path, password=user_pw or None) as doc:
        doc.save_signed(signed, signer)
        snapshot = doc.snapshot()
        if in_place:
            doc.save_in_place()
        else:
            doc.save(saved)
        doc.restore(snapshot)
        doc.save(undone)

    for original in (saved, undone):
        _assert_working(original, FORM_PAGES, CALC_ORDER, password=OWNER_PW)
        with PdfDocument.open(original, password=OWNER_PW) as doc:
            assert doc.is_protected
            assert doc.needs_pass is bool(user_pw)

    with PdfDocument.open(signed) as doc:
        assert not doc.is_protected
        fields = _boxes(doc._doc)
    fields[0].pop(signing.DEFAULT_FIELD_NAME, None)  # the signature's own field
    assert fields == FORM_PAGES
    checks = signing.verify_pdf_signatures(signed.read_bytes())
    assert len(checks) == 1 and checks[0].intact and checks[0].valid


def test_split_permissions_locked_form(tmp_path):
    path = tmp_path / "locked.pdf"
    _build_form(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw=OWNER_PW, user_pw="")
    outputs = pages.split(path, [(0, 1), (2, 3)], tmp_path / "parts")
    _assert_working(outputs[0], FORM_PAGES[:2])
    _assert_working(outputs[1], FORM_PAGES[2:])


def test_split_refuses_a_form_that_needs_a_password(tmp_path):
    path = tmp_path / "locked.pdf"
    _build_form(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw=OWNER_PW, user_pw=USER_PW)
    with pytest.raises(ValueError):
        pages.split(path, [(0, 1)], tmp_path / "parts")
    assert not list((tmp_path / "parts").glob("*.pdf"))


# --- real forms (local-only samples, never committed) ---------------------


@pytest.fixture(params=["IR330.pdf", "Home Loan Top Up Application Form*.pdf"])
def real_form_pdf(request) -> Path:
    found = sorted(SAMPLES.glob(request.param))
    if not found:
        pytest.skip("real form sample not present (samples/ is local-only)")
    return found[0]


def test_real_forms_survive_every_command(real_form_pdf, tmp_path):
    with pymupdf.open(str(real_form_pdf)) as doc:
        original, calc = _boxes(doc), _calc_order(doc)
    n = len(original)

    def check(path, selected):
        present = {name for i in selected for name in original[i]}
        _assert_working(path, [original[i] for i in selected], [c for c in calc if c in present])

    parts = pages.split(real_form_pdf, [(i, i) for i in range(n)], tmp_path / "parts")
    for i, part in enumerate(parts):
        check(part, [i])
    out, saved, moved = (tmp_path / x for x in ("out.pdf", "saved.pdf", "moved.pdf"))
    with PdfDocument.open(real_form_pdf) as doc:
        doc.extract_pages([1, 0], out)
        doc.save(saved)
        doc.reorder(list(reversed(range(n))))
        doc.save(moved)
    check(out, [1, 0])
    check(saved, range(n))
    check(moved, list(reversed(range(n))))


# --- text around form boxes --------------------------------------------------
def _text_and_box(tmp_path, value=None):
    b = fb.FormBuilder(1)
    page = b.doc[0]
    page.insert_text((72, 200), "A paragraph of two lines that sits", fontsize=11)
    page.insert_text((72, 214), "right above a box to fill in.", fontsize=11)
    page.insert_text((320, 226), "Signature of applicant", fontsize=11)
    b.field(0, (72, 218, 300, 236), "a", value=value)
    b.field(0, (310, 210, 500, 240), "sig", ft="Sig")
    return b.save(tmp_path / "around.pdf")


@pytest.mark.parametrize("value", [None, "FILLED VALUE"])
def test_a_growing_paragraph_stops_at_a_form_box(tmp_path, value):
    with PdfDocument.open(_text_and_box(tmp_path, value=value)) as doc:
        para = next(p for p in doc.paragraphs(0) if "two lines" in p.text)
        with pytest.raises(ValueError, match="form box"):
            doc.replace_paragraph(0, para, para.text + " and now says quite a lot more" * 3)
        assert "quite a lot" not in doc._doc[0].get_text()


def test_the_room_beside_a_text_box_ends_at_a_form_box(tmp_path):
    b = fb.FormBuilder(1)
    b.doc[0].insert_text((72, 200), "Label", fontsize=11)
    b.field(0, (200, 188, 300, 206), "a")
    with PdfDocument.open(b.save(tmp_path / "beside.pdf")) as doc:
        para = next(p for p in doc.paragraphs(0) if p.text == "Label")
        assert doc.available_wrap_width(0, para) == pytest.approx(200 - 72 - 4, abs=1)


def test_words_printed_inside_a_signature_box_can_be_found(tmp_path):
    with PdfDocument.open(_text_and_box(tmp_path)) as doc:
        text = doc.page_text(0).text
        assert "Signature of applicant" in text
        assert "SIGN" not in text.split()
