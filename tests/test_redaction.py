"""Deleting text must remove it from the file and leave the rest alone (F3).

The faults covered here are in PyMuPDF, not in the page: see the module
docstring of pdfcore/redaction.py. Everything goes through the app's own delete
path, then save and reopen, and the check reads the raw streams as well as the
extracted text.
"""

from __future__ import annotations

import pymupdf
import pytest

from pdfcore import redaction
from pdfcore.document import PdfDocument
from pdfcore.textedit import TextStyle

WORDS = ("alpha", "bravo", "charlie", "delta")

# Every way to set the line spacing, against every way to start the next line.
LEADING = {
    "TL Td": b"14 TL 72 700 Td",
    "Td TL": b"72 700 Td 14 TL",
    "TL Tm": b"14 TL 1 0 0 1 72 700 Tm",
    "TD": b"72 714 Td 0 -14 TD",
    "TL TD": b"20 TL 72 714 Td 0 -14 TD",
    "TD Td": b"72 714 Td 0 -14 TD 5 0 Td",
}
NEXT_LINE = {
    "'": b"(%s) '",
    '"': b'0 0 (%s) "',
    "T*": b"T* (%s) Tj",
}


def _pdf(path, content: bytes, *, form: bytes | None = None, inherit: bool = False):
    """One page drawing ``content`` with a non-embedded Helvetica as /F1."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)

    def new(body: str, stream: bytes | None = None) -> int:
        xref = doc.get_new_xref()
        doc.update_object(xref, body)
        if stream is not None:
            doc.update_stream(xref, stream)
        return xref

    font = new("<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>")
    resources = f"/Font<</F1 {font} 0 R>>"
    if form is not None:
        body = f"<</Type/XObject/Subtype/Form/BBox[0 0 595 842]/Resources<<{resources}>>>>"
        resources += f"/XObject<</Fm0 {new(body, form)} 0 R>>"
    holder = page.xref
    if inherit:  # the page tree node carries the resources instead
        holder = int(doc.xref_get_key(page.xref, "Parent")[1].split()[0])
        doc.xref_set_key(page.xref, "Resources", "null")
    doc.xref_set_key(holder, "Resources", f"<<{resources}>>")
    doc.xref_set_key(page.xref, "Contents", f"{new('<<>>', content)} 0 R")
    doc.save(str(path))
    doc.close()
    return path


def _delete(src, out, text: str) -> None:
    with PdfDocument.open(src) as doc:
        span = next(s for s in doc.text_spans(0) if s.text == text)
        doc.replace_text(0, span, "")
        doc.save(out)


def _origins(path) -> dict[str, tuple[float, float]]:
    with PdfDocument.open(path) as doc:
        return {s.text: s.origin for s in doc.text_spans(0)}


def _raw(path) -> bytes:
    doc = pymupdf.open(str(path))
    try:
        streams = (doc.xref_stream(x) for x in range(1, doc.xref_length()) if doc.xref_is_stream(x))
        return b"".join(streams)
    finally:
        doc.close()


def _stroke_widths(path) -> list[float]:
    doc = pymupdf.open(str(path))
    try:
        trace = doc[0].get_texttrace()
        return sorted({round(s["linewidth"], 2) for s in trace if s["type"] == 1})
    finally:
        doc.close()


@pytest.mark.parametrize("next_line", NEXT_LINE)
@pytest.mark.parametrize("leading", LEADING)
def test_deleted_line_is_gone_and_the_others_stay_put(tmp_path, leading, next_line):
    lines = b" ".join(NEXT_LINE[next_line] % w.encode() for w in WORDS[1:])
    content = b"BT /F1 12 Tf " + LEADING[leading] + b" (alpha) Tj " + lines + b" ET"
    src = _pdf(tmp_path / "src.pdf", content)
    before = _origins(src)
    assert set(before) == set(WORDS)
    for victim in WORDS:
        out = tmp_path / f"{victim}.pdf"
        _delete(src, out, victim)
        after = _origins(out)
        assert set(after) == set(WORDS) - {victim}
        assert victim.encode() not in _raw(out)
        for word, origin in after.items():
            assert origin == pytest.approx(before[word], abs=0.05), word


@pytest.mark.parametrize("inherit", [False, True])
def test_deleting_keeps_the_weight_of_stroked_text(tmp_path, inherit):
    """Word's synthetic bold is text stroked with a thin line."""
    content = (
        b"q 0.3 w 1 J [2 1] 0 d BT /F1 24 Tf 2 Tr 72 700 Td (Bold) Tj ET Q "
        b"q BT /F1 24 Tf 2 Tr 0.6 w 72 600 Td (Bolder) Tj ET Q "
        b"BT /F1 12 Tf 0 Tr 72 500 Td (victim) Tj 0 -40 Td (second) Tj ET"
    )
    src = _pdf(tmp_path / "src.pdf", content, inherit=inherit)
    assert _stroke_widths(src) == [0.3, 0.6]
    once, twice = tmp_path / "once.pdf", tmp_path / "twice.pdf"
    _delete(src, once, "victim")
    assert _stroke_widths(once) == [0.3, 0.6]
    _delete(once, twice, "second")  # and again on our own output
    assert _stroke_widths(twice) == [0.3, 0.6]
    assert set(_origins(twice)) == {"Bold", "Bolder"}


def test_deleting_keeps_the_weight_of_stroked_text_inside_a_form_xobject(tmp_path):
    src = _pdf(
        tmp_path / "src.pdf",
        b"BT /F1 12 Tf 72 500 Td (victim) Tj ET /Fm0 Do",
        form=b"0.3 w BT /F1 24 Tf 2 Tr 14 TL 72 700 Td (Bold) Tj ET",
    )
    out = tmp_path / "out.pdf"
    _delete(src, out, "victim")
    assert _stroke_widths(out) == [0.3]
    assert set(_origins(out)) == {"Bold"}


def test_deleted_line_inside_a_form_xobject_is_gone(tmp_path):
    src = _pdf(
        tmp_path / "src.pdf",
        b"/Fm0 Do",
        form=b"BT /F1 12 Tf 72 714 Td 0 -14 TD (alpha) Tj (bravo) ' (charlie) ' ET",
    )
    before, out = _origins(src), tmp_path / "out.pdf"
    _delete(src, out, "bravo")
    assert b"bravo" not in _raw(out)
    assert _origins(out) == {w: pytest.approx(before[w], abs=0.05) for w in ("alpha", "charlie")}


def test_text_beside_an_edit_is_not_doubled(tmp_path):
    """Deleting a box laid over an EMBEDDED line clips a few of its letters.
    The repair puts those back, and the rest of the line must not have moved."""
    # Not Arial: that maps to a standard font, so the line is redrawn whole.
    font = r"C:\Windows\Fonts\segoeui.ttf"
    try:
        pymupdf.Font(fontfile=font)
    except Exception:
        pytest.skip("Segoe UI not available")
    src, out = tmp_path / "src.pdf", tmp_path / "out.pdf"
    line = "Meeting your tax obligations means using"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 200), line, fontname="Emb", fontfile=font, fontsize=11)
    doc.save(str(src))
    doc.close()

    def letters(path):
        with PdfDocument.open(path) as pdoc:
            raw = pdoc._doc[0].get_text("rawdict")
        spans = [s for b in raw["blocks"] for ln in b["lines"] for s in ln["spans"]]
        chars = [c for s in spans for c in s["chars"] if c["c"].strip()]
        return sorted((c["origin"][0], c["c"]) for c in chars)

    before = letters(src)
    with PdfDocument.open(src) as pdoc:
        pdoc.insert_text(0, (150, 201), "XYX", style=TextStyle(code="helv", size=9))
        box = next(s for s in pdoc.text_spans(0) if s.text == "XYX")
        pdoc.replace_text(0, box, "")
        pdoc.save(out)
    after = letters(out)
    assert [c for _, c in after] == [c for _, c in before]
    assert [x for x, _ in after] == pytest.approx([x for x, _ in before], abs=0.2)


def test_awkward_streams_survive_the_rewrite(tmp_path):
    """Escapes, nested brackets, hex, comments, inline images and arrays."""
    content = (
        b"% a comment with (brackets\n"
        b"q 20 0 0 20 300 300 cm BI /W 2 /H 2 /CS /G /BPC 8 ID \x00(\xff) EI Q\n"
        b"BT /F1 12 Tf 72 714 Td 0 -14 TD (one \\(two\\) \\101\\\n (three)) Tj "
        b"[(four) -200 <2066697665>] TJ (victim) ' (last) ' ET 1 0 0 RG 72 90 m 300 90 l S"
    )
    src, out = _pdf(tmp_path / "src.pdf", content), tmp_path / "out.pdf"
    before = _origins(src)
    _delete(src, out, "victim")
    after = _origins(out)
    assert set(after) == set(before) - {"victim"}
    assert "one (two) A (three)four five" in after
    doc = pymupdf.open(str(out))
    assert len(doc[0].get_image_info()) == 1
    assert len(doc[0].get_drawings()) == 1
    doc.close()


def test_a_rewrite_that_changes_the_page_is_thrown_away(tmp_path, monkeypatch):
    src = _pdf(tmp_path / "src.pdf", b"BT /F1 12 Tf 72 700 Td (alpha) Tj (bravo) ' ET")
    monkeypatch.setattr(redaction, "_rewrite", lambda *a, **k: b"BT ET")
    doc = pymupdf.open(str(src))
    original = doc[0].read_contents()
    redaction._restate_content(doc[0], split_strings=True)
    assert doc[0].read_contents() == original
    doc.close()


def test_deleting_leaves_another_page_using_the_same_stream_alone(tmp_path):
    """Two pages can use one content stream; deleting on one is not deleting
    on the other."""
    src, out = tmp_path / "src.pdf", tmp_path / "out.pdf"
    _pdf(src, b"BT /F1 12 Tf 14 TL 72 700 Td (alpha) Tj (bravo) ' ET")
    doc = pymupdf.open(str(src))
    first, second = doc[0].xref, doc.new_page(width=595, height=842).xref
    for key in ("Resources", "Contents"):
        doc.xref_set_key(second, key, doc.xref_get_key(first, key)[1])
    doc.save(str(tmp_path / "two.pdf"))
    doc.close()
    _delete(tmp_path / "two.pdf", out, "bravo")
    doc = pymupdf.open(str(out))
    assert [page.get_text().split() for page in doc] == [["alpha"], ["alpha", "bravo"]]
    doc.close()


@pytest.mark.parametrize("position", ["middle", "end"])
@pytest.mark.parametrize("size", [0.5, 1, 3])
def test_a_tiny_character_does_not_split_a_paragraph(tmp_path, position, size):
    """Why the pin is 2.2 and not 2.3: 2.3 cuts the paragraph after a line
    that ENDS in a very small character."""
    lines = [b"The quick brown fox jumps over", b"the lazy dog and keeps going", b"until the end"]
    cut = 15 if position == "middle" else len(lines[1])
    tiny = b"/F1 %s Tf (.) Tj /F1 11 Tf " % str(size).encode()
    content = (
        b"BT 13 TL /F1 11 Tf 72 700 Td (" + lines[0] + b") Tj T* "
        b"(" + lines[1][:cut] + b") Tj " + tiny + b"(" + lines[1][cut:] + b") Tj T* "
        b"(" + lines[2] + b") Tj ET"
    )
    with PdfDocument.open(_pdf(tmp_path / "src.pdf", content)) as doc:
        (para,) = doc.paragraphs(0)
        assert len(para.lines) == 3


@pytest.mark.parametrize("text", ["Māori", "Whānau"])
def test_macrons_in_a_form_field_are_not_cut_off(tmp_path, text):
    """1.28.0 drew the whole value too low, so the field's edge cut it off."""
    plain = text.replace("ā", "a")
    path, clip = tmp_path / "field.pdf", pymupdf.Rect(72, 100, 250, 116)
    heights = []
    for value in (plain, text):
        doc = pymupdf.open()
        page = doc.new_page()
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.field_name, widget.field_value = "name", value
        widget.rect, widget.text_fontsize = clip, 11
        page.add_widget(widget)
        doc.save(str(path))
        doc.close()
        doc = pymupdf.open(str(path))
        assert next(doc[0].widgets()).field_value == value
        pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(8, 8), clip=clip, colorspace=pymupdf.csGRAY)
        doc.close()
        rows = [
            y for y in range(pix.height) if min(pix.samples[y * pix.stride :][: pix.width]) < 110
        ]
        assert rows[-1] < pix.height - 8  # clear of the bottom edge
        heights.append(rows[-1] - rows[0])
    assert heights[1] >= heights[0] - 4


# --- the check that the text is really gone -----------------------------------

LEAKY = b"BT /F1 12 Tf 72 714 Td 0 -14 TD (alpha) Tj (bravo) ' (charlie) ' ET"


@pytest.fixture(params=["rewrite changes the page", "unreadable page"])
def gives_up(request, monkeypatch):
    """Content whose deletion runs WITHOUT the protection of the rewrite."""
    if request.param == "unreadable page":
        return LEAKY + b" 5"  # a number with no operator after it
    monkeypatch.setattr(redaction, "_rewrite", lambda *a, **k: b"BT ET")
    return LEAKY


@pytest.mark.parametrize("new_text", ["", "replaced", "bravo"])
def test_text_left_behind_is_refused(tmp_path, gives_up, new_text):
    with PdfDocument.open(_pdf(tmp_path / "src.pdf", gives_up)) as doc:
        span = next(s for s in doc.text_spans(0) if s.text == "bravo")
        with pytest.raises(redaction.TextNotRemoved, match="couldn't be fully removed"):
            doc.replace_text(0, span, new_text)


def test_paragraph_text_left_behind_is_refused(tmp_path, gives_up):
    with PdfDocument.open(_pdf(tmp_path / "src.pdf", gives_up)) as doc:
        (para,) = doc.paragraphs(0)
        with pytest.raises(redaction.TextNotRemoved):
            doc.replace_paragraph(0, para, "")


def test_giving_up_is_fine_when_the_text_does_go(tmp_path, monkeypatch):
    monkeypatch.setattr(redaction, "_restate_content", lambda *a, **k: None)
    content = b"BT /F1 12 Tf 72 700 Td (alpha) Tj 0 -20 Td (bravo) Tj ET"
    _delete(_pdf(tmp_path / "src.pdf", content), tmp_path / "out.pdf", "bravo")
    assert set(_origins(tmp_path / "out.pdf")) == {"alpha"}


def test_the_same_text_elsewhere_is_allowed_and_kept(tmp_path):
    content = b"BT /F1 12 Tf 72 700 Td (bravo) Tj 0 -40 Td (bravo) Tj 0 -40 Td (other) Tj ET"
    out = tmp_path / "out.pdf"
    with PdfDocument.open(_pdf(tmp_path / "src.pdf", content)) as doc:
        doc.replace_text(0, doc.text_spans(0)[0], "")
        doc.save(out)
    with PdfDocument.open(out) as doc:
        assert [s.text for s in doc.text_spans(0)] == ["bravo", "other"]


def test_the_same_text_elsewhere_does_not_hide_a_leftover(tmp_path, gives_up):
    content = b"BT /F1 12 Tf 72 300 Td (bravo) Tj ET " + gives_up
    with PdfDocument.open(_pdf(tmp_path / "src.pdf", content)) as doc:
        span = next(s for s in doc.text_spans(0) if s.text == "bravo" and s.origin[1] < 400)
        with pytest.raises(redaction.TextNotRemoved):
            doc.replace_text(0, span, "")


def test_text_put_back_on_purpose_is_allowed(tmp_path):
    """The same words again (a move or restyle), and a clipped neighbour that
    happens to hold the same letters."""
    content = b"BT /F1 12 Tf 72 700 Td (bravo) Tj 8 3 Td (bravo) Tj ET"
    with PdfDocument.open(_pdf(tmp_path / "src.pdf", content)) as doc:
        first = doc.text_spans(0)[0]
        doc.replace_text(0, first, "bravo")
        assert [s.text for s in doc.text_spans(0)].count("bravo") == 2
        doc.replace_text(0, next(s for s in doc.text_spans(0) if s.origin == first.origin), "")
        assert [s.text for s in doc.text_spans(0)] == ["bravo"]


def test_a_leftover_pushed_off_the_page_is_still_found(tmp_path, monkeypatch):
    """Text outside the page area is not shown, but it is in the file."""
    monkeypatch.setattr(redaction, "_restate_content", lambda *a, **k: None)

    def push_off(page, **kwargs):
        page.parent.update_stream(page.get_contents()[0], b"BT /F1 12 Tf 72 5000 Td (bravo) Tj ET")
        for annot in list(page.annots()):
            page.delete_annot(annot)

    monkeypatch.setattr(pymupdf.Page, "apply_redactions", push_off)
    src = _pdf(tmp_path / "src.pdf", b"BT /F1 12 Tf 72 700 Td (bravo) Tj ET")
    with PdfDocument.open(src) as doc, pytest.raises(redaction.TextNotRemoved):
        doc.replace_text(0, doc.text_spans(0)[0], "")


def test_a_form_field_value_is_neither_offered_nor_reported_deleted(tmp_path):
    """A field's value is not page text, so deleting it here cannot work. It
    used to be reported as deleted. The editor no longer offers it, and the check
    behind every deletion still refuses it."""
    path = tmp_path / "field.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    widget = pymupdf.Widget()
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_name, widget.field_value = "name", "secret"
    widget.rect, widget.text_fontsize = pymupdf.Rect(72, 100, 250, 116), 11
    page.add_widget(widget)
    doc.save(str(path))
    doc.close()
    with PdfDocument.open(path) as pdoc:
        assert pdoc.text_spans(0) == [] and pdoc.paragraphs(0) == []
        page = pdoc._doc[0]
        assert "secret" in page.get_text()
        rect = page.search_for("secret")[0]
        check = redaction.RemovalCheck(page, [("secret", tuple(rect))], [])
        page.add_redact_annot(rect)
        redaction.apply(page, images=0, graphics=0, text=0)
        with pytest.raises(redaction.TextNotRemoved):
            check.verify(page)


def test_a_box_over_a_form_field_can_still_be_deleted(tmp_path):
    """The field's letters are near the box but no redaction can take them, so
    they must not count as letters it took."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 300), "secret", fontname="helv")
    widget = pymupdf.Widget()
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_name, widget.field_value = "name", "secret"
    widget.rect, widget.text_fontsize = pymupdf.Rect(72, 100, 250, 116), 11
    page.add_widget(widget)
    doc.save(str(tmp_path / "field.pdf"))
    doc.close()
    with PdfDocument.open(tmp_path / "field.pdf") as pdoc:
        pdoc.insert_text(0, (76, 113), "set", style=TextStyle(code="helv", size=9))
        box = next(s for s in pdoc.text_spans(0) if s.text == "set")
        pdoc.replace_text(0, box, "")
        assert [s.text for s in pdoc.text_spans(0)] == ["secret"]
        assert [f.value for f in pdoc.form_fields(0)] == ["secret"]
