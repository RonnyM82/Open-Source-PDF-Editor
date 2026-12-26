"""Entries and totals the review of the form engine found going wrong."""

from __future__ import annotations

import pymupdf
import pytest

import form_builder as fb
from pdfcore import forms
from pdfcore.document import PdfDocument


def _make(tmp_path, build) -> PdfDocument:
    b = fb.FormBuilder(1)
    build(b)
    return PdfDocument.open(b.save(tmp_path / "form.pdf"))


def _field(doc: PdfDocument, name: str) -> forms.FormField:
    return next(f for f in doc.form_fields(0) if f.name == name)


def _fill(doc: PdfDocument, name: str, value) -> forms.FillResult:
    return doc.fill_field(0, _field(doc, name).xref, value)


def _shown(doc: PdfDocument, tmp_path, name: str) -> str:
    doc.save(tmp_path / "saved.pdf")
    with PdfDocument.open(tmp_path / "saved.pdf") as saved:
        return saved._doc[0].get_text("text", clip=_field(saved, name).bbox).strip()


def _one(tmp_path, scripts: dict, **more) -> PdfDocument:
    return _make(tmp_path, lambda b: b.field(0, (72, 60, 250, 80), "a", scripts=scripts, **more))


COMMA = {
    "K": 'AFNumber_Keystroke(2, 2, 0, 0, "", true);',
    "F": 'AFNumber_Format(2, 2, 0, 0, "", true);',
}


# --- numbers written with a decimal comma ------------------------------------
@pytest.mark.parametrize(
    ("typed", "stored", "total"),
    [
        ("0,125", "0.125", "0.25"),
        ("1,5", "1.5", "3"),
        ("12,250", "12.250", "24.5"),
        ("1.500", "1500", "3000"),
        ("1.234,56", "1234.56", "2469.12"),
        ("0.376", "0.376", "0.752"),
    ],
)
def test_a_decimal_comma_is_a_decimal(tmp_path, typed, stored, total):
    def build(b):
        b.field(0, (72, 60, 250, 80), "a", scripts=COMMA)
        b.field(0, (72, 90, 250, 110), "b", value="2")
        b.field(0, (72, 120, 250, 140), "t", scripts={"C": 'AFSimple_Calculate("PRD","a,b");'})

    with _make(tmp_path, build) as doc:
        assert _field(doc, "a").decimal_comma
        _fill(doc, "a", typed)
        assert _field(doc, "a").value == stored
        assert _field(doc, "t").value == total


def test_a_stored_value_filled_in_again_stays_the_same(tmp_path):
    percent = {"K": "AFPercent_Keystroke(2, 2);", "F": "AFPercent_Format(2, 2);"}
    with _one(tmp_path, percent) as doc:
        _fill(doc, "a", "12,5%")
        assert _field(doc, "a").value == "0.125"
        assert not _fill(doc, "a", "0.125").changed
    with _one(tmp_path, COMMA, value="12.345") as doc:
        assert not _fill(doc, "a", _field(doc, "a").typed_value).changed


def test_a_range_applies_to_a_decimal_comma(tmp_path):
    with _one(tmp_path, {**COMMA, "V": "AFRange_Validate(true, 0, true, 100);"}) as doc:
        with pytest.raises(forms.EntryRefused, match="from 0 to 100"):
            _fill(doc, "a", "150,5")
        assert _fill(doc, "a", "99,5").value == "99.5"


def test_a_leading_zero_is_never_a_group_of_thousands(tmp_path):
    with _one(tmp_path, fb.NUMBER) as doc, pytest.raises(forms.EntryRefused):
        _fill(doc, "a", "0,125")


# --- dates and times ---------------------------------------------------------
@pytest.mark.parametrize(
    ("fmt", "typed", "shown"),
    [
        ("dd/mm/yy", "05/12/2005", "05/12/05"),
        ("dd/mm/yy", "1/6/2000", "01/06/00"),
        ("mm/yy", "12/05", "12/05"),
        ("yy-mm-dd", "05-12-01", "05-12-01"),
        ("dd/mm/yy", "05/12/15", "05/12/15"),
        ("dd/mm/yyyy", "5/12/2005", "05/12/2005"),
        ("dd/mm/yyyy h:MM tt", "5/12/2026 2:30 pm", "05/12/2026 2:30 pm"),
    ],
)
def test_dates_show_as_the_form_asks(tmp_path, fmt, typed, shown):
    with _one(tmp_path, fb.date_scripts(fmt)) as doc:
        _fill(doc, "a", typed)
        assert _shown(doc, tmp_path, "a") == shown


@pytest.mark.parametrize(
    ("fmt", "typed"), [("d/m/yyyy", "26122026"), ("d/m/yy", "261226"), ("m/d/yyyy", "12262026")]
)
def test_a_date_without_separators_is_refused(tmp_path, fmt, typed):
    """MuPDF read 26122026 as 2 January 2026."""
    with _one(tmp_path, fb.date_scripts(fmt)) as doc:
        with pytest.raises(forms.EntryRefused, match="needs a date"):
            _fill(doc, "a", typed)
        assert _field(doc, "a").value == ""


def test_a_year_alone_needs_no_separator(tmp_path):
    with _one(tmp_path, fb.date_scripts("yyyy")) as doc:
        assert _fill(doc, "a", "2026").value == "2026"


@pytest.mark.parametrize(
    ("typed", "shown"),
    [
        ("2:30 pm", "2:30 pm"),
        ("2:30PM", "2:30 pm"),
        ("11:59 pm", "11:59 pm"),
        ("12:30 pm", "12:30 pm"),
        ("12:30 am", "12:30 am"),
        ("9:00 am", "9:00 am"),
        ("14:30", "2:30 pm"),
    ],
)
def test_afternoon_times_are_accepted(tmp_path, typed, shown):
    with _one(tmp_path, {"K": "AFTime_Keystroke(1);", "F": "AFTime_Format(1);"}) as doc:
        _fill(doc, "a", typed)
        assert _shown(doc, tmp_path, "a") == shown


# --- totals ------------------------------------------------------------------
@pytest.mark.parametrize(
    ("typed", "total"),
    [
        ("$1,234.50", "1334.5"),
        ("$ 1,234", "1334"),
        ("NZD 2,000", "2100"),
        ("1 234", "1334"),
        ("$1,234,567.00", "1234667"),
        ("-$1,234", "-1134"),
        ("1,234.50", "1334.5"),
        ("$500", "600"),
        ("none", "100"),
    ],
)
def test_an_amount_in_a_plain_box_counts_in_full(tmp_path, typed, total):
    def build(b):
        b.field(0, (72, 60, 250, 80), "a")
        b.field(0, (72, 90, 250, 110), "b", value="100")
        b.field(0, (72, 120, 250, 140), "t", scripts={"C": 'AFSimple_Calculate("SUM","a,b");'})

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", typed)
        assert _field(doc, "t").value == total


def _with_total(script: str, ff: int = fb.READ_ONLY):
    def build(b):
        b.field(0, (72, 60, 250, 80), "a", value="1,000")
        b.field(0, (72, 90, 250, 110), "t", ff=ff, value="100", scripts={"C": script})

    return build


def test_value_as_string_works_in_a_script(tmp_path):
    script = 'event.value = this.getField("a").valueAsString.replace(/,/g, "") * 2;'
    with _make(tmp_path, _with_total(script)) as doc:
        _fill(doc, "a", "7")
        assert _field(doc, "t").value == "14"


def test_a_total_whose_script_fails_is_blanked(tmp_path):
    build = _with_total('event.value = this.getField("gone").value + 1; // the end')
    with _make(tmp_path, build) as doc:
        script = doc._doc.xref_get_key(_field(doc, "t").xref, "AA/C/JS")
        _fill(doc, "a", "7")
        assert _field(doc, "t").value == ""
        assert doc._doc.xref_get_key(_field(doc, "t").xref, "AA/C/JS") == script


def test_a_failing_script_never_wipes_what_a_person_typed(tmp_path):
    with _make(tmp_path, _with_total("somethingUnknown();", ff=0)) as doc:
        _fill(doc, "a", "7")
        assert _field(doc, "t").value == "100"


# --- appearance and unusual files --------------------------------------------
@pytest.mark.parametrize("size", ["6", "0"])
def test_the_forms_own_default_style_is_used(tmp_path, size):
    def build(b):
        b.field(0, (72, 60, 130, 74), "a")

    with _make(tmp_path, build) as made:
        raw = made._doc
        raw.xref_set_key(_field(made, "a").xref, "DA", "null")
        form = raw.xref_get_key(raw.pdf_catalog(), "AcroForm")
        style = f"(/Helv {size} Tf 0 0 1 rg)"
        if form[0] == "xref":
            raw.xref_set_key(int(form[1].split()[0]), "DA", style)
        else:
            raw.xref_set_key(raw.pdf_catalog(), "AcroForm/DA", style)
        made.save(tmp_path / "styled.pdf")
    with PdfDocument.open(tmp_path / "styled.pdf") as doc:
        assert not _fill(doc, "a", "Wellington 6011").overflow
        assert _shown(doc, tmp_path, "a") == "Wellington 6011"
        spans = [
            s
            for b in doc._doc[0].get_text("dict")["blocks"]
            for ln in b["lines"]
            for s in ln["spans"]
            if "Wellington" in s["text"]
        ]
        assert spans[0]["color"] == 0x0000FF
        assert spans[0]["size"] < 9


def test_boxes_that_repeat_the_shared_value_follow_it(tmp_path):
    def build(b):
        parent = b.new()
        old = b.text("old")
        kids = [
            b.box(0, (72, 60 + 30 * i, 250, 80 + 30 * i), f"/Parent {parent} 0 R/V{old}")
            for i in range(2)
        ]
        listed = " ".join(f"{k} 0 R" for k in kids)
        b.doc.update_object(
            parent, f"<</FT/Tx/T{b.text('p')}/DA(/Helv 10 Tf 0 g)/V{old}/Kids[{listed}]>>"
        )
        b.fields.append(parent)

    with _make(tmp_path, build) as doc:
        assert _fill(doc, "p", "new").value == "new"
        assert [f.value for f in doc.form_fields(0)] == ["new", "new"]
        assert doc._doc[0].get_text().count("new") == 2


def test_boxes_stored_inside_the_page_are_refused(tmp_path):
    """They have no number of their own, so one could be taken for another."""
    with _make(tmp_path, lambda b: b.field(0, (72, 60, 250, 80), "a")) as made:
        raw = made._doc
        inline = "".join(
            f"<</Type/Annot/Subtype/Widget/F 4/FT/Tx/T({n})/DA(/Helv 10 Tf 0 g)"
            f"/Rect[72 {y} 250 {y + 20}]>>"
            for n, y in (("one", 600), ("two", 560))
        )
        raw.xref_set_key(raw[0].xref, "Annots", f"[{inline}]")
        made.save(tmp_path / "inline.pdf")
    with PdfDocument.open(tmp_path / "inline.pdf") as doc:
        target = _field(doc, "one")
        assert target.xref == 0
        with pytest.raises(forms.FieldLocked, match="can't fill"):
            doc.fill_field(0, 0, "x")
        assert [f.value for f in doc.form_fields(0)] == ["", ""]


def test_printing_restores_boxes_stored_inside_the_page(tmp_path):
    with _make(tmp_path, lambda b: b.field(0, (72, 60, 250, 80), "a", flags=0)) as made:
        raw = made._doc
        keep = _field(made, "a").xref
        inline = (
            "<</Type/Annot/Subtype/Widget/F 0/FT/Tx/T(one)/DA(/Helv 10 Tf 0 g)"
            "/Rect[72 600 250 620]>>"
        )
        raw.xref_set_key(raw[0].xref, "Annots", f"[{inline} {keep} 0 R]")
        made.save(tmp_path / "inline.pdf")
    with PdfDocument.open(tmp_path / "inline.pdf") as doc:
        assert all(f.visible for f in doc.form_fields(0))
        changed = forms.prepare_for_print(doc._doc)
        assert [f.visible for f in doc.form_fields(0) if f.xref] == [False]
        forms.restore_after_print(doc._doc, changed)
        assert all(f.visible for f in doc.form_fields(0))


# --- files that are not PDFs -------------------------------------------------
def test_a_picture_named_pdf_is_refused_in_plain_words(tmp_path):
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 20), False)
    pix.clear_with(200)
    (tmp_path / "scan.pdf").write_bytes(pix.tobytes("png"))
    with pytest.raises(ValueError, match="isn't a PDF"):
        PdfDocument.open(tmp_path / "scan.pdf")


def test_the_form_code_survives_a_document_that_is_not_a_pdf(tmp_path):
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 20, 20), False)
    with pymupdf.open(stream=pix.tobytes("png"), filetype="png") as doc:
        assert not forms.has_form(doc)
        assert not forms.is_xfa(doc)
        assert forms.prepare_for_print(doc) is not None
