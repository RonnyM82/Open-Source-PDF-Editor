"""Faults found when the fixes from the first review were themselves reviewed."""

from __future__ import annotations

import pytest

import form_builder as fb
from pdfcore import forms, textsource
from pdfcore.document import PdfDocument

A, B, C = (72, 60, 250, 80), (72, 90, 250, 110), (72, 120, 250, 140)
SUM_A = {"C": 'AFSimple_Calculate("SUM", "a");'}
COMMA = {
    "K": 'AFNumber_Keystroke(2, 2, 0, 0, "", true);',
    "F": 'AFNumber_Format(2, 2, 0, 0, "", true);',
}


def _make(tmp_path, build) -> PdfDocument:
    b = fb.FormBuilder(1)
    build(b)
    return PdfDocument.open(b.save(tmp_path / "form.pdf"))


def _named(doc: PdfDocument, name: str) -> list[forms.FormField]:
    return [f for f in doc.form_fields(0) if f.name == name]


def _value(doc: PdfDocument, name: str) -> str:
    return _named(doc, name)[0].value


def _fill(doc: PdfDocument, name: str, value) -> forms.FillResult:
    return doc.fill_field(0, _named(doc, name)[0].xref, value)


# --- a script that fails part of the way ---------------------------------------
AFTERWARDS = [
    'this.getField("a").setFocus();',
    'this.getField("nothing").value = "x";',
    'this.getField("c").checkThisBox(0, true);',
]


@pytest.mark.parametrize("then", AFTERWARDS)
def test_a_total_worked_out_before_its_script_fails_is_kept(tmp_path, then):
    script = f'event.value = Number(this.getField("a").value) * 2; {then}'

    def build(b):
        b.field(0, A, "a", scripts=fb.NUMBER)
        b.field(0, B, "t", ff=fb.READ_ONLY, value="6", scripts={"C": script})

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", "7")
        assert _value(doc, "t") == "14"
        _fill(doc, "a", "8")
        assert _value(doc, "t") == "16"


@pytest.mark.parametrize("then", AFTERWARDS)
def test_a_total_that_comes_out_the_same_before_its_script_fails_is_kept(tmp_path, then):
    script = f'event.value = Math.min(5, Number(this.getField("a").value)); {then}'

    def build(b):
        b.field(0, A, "a", scripts=fb.NUMBER, value="7")
        b.field(0, B, "t", ff=fb.READ_ONLY, value="5", scripts={"C": script})

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", "8")
        assert _value(doc, "t") == "5"


@pytest.mark.parametrize("then", AFTERWARDS)
def test_a_failing_script_that_is_no_total_leaves_its_box_alone(tmp_path, then):
    def build(b):
        b.field(0, A, "a", scripts=fb.NUMBER)
        b.field(0, B, "ref", ff=fb.READ_ONLY, value="INV-00123", scripts={"C": then})

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", "7")
        assert _value(doc, "ref") == "INV-00123"


def test_a_total_whose_script_fails_first_is_still_blanked(tmp_path):
    script = 'this.getField("nothing").value = 1; event.value = this.getField("a").value;'

    def build(b):
        b.field(0, A, "a", scripts=fb.NUMBER)
        b.field(0, B, "t", ff=fb.READ_ONLY, value="6", scripts={"C": script})

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", "7")
        assert _value(doc, "t") == ""


# --- one field shown in several boxes, each with its own copy -------------------
def _copies(b: fb.FormBuilder, name: str, own, copies, *, extra="", scripts=None, ft="Tx", ff=0):
    parent = b.new()
    kids = [
        b.box(
            0,
            (300, 60 + 30 * i, 450, 80 + 30 * i),
            f"/Parent {parent} 0 R/DA(/Helv 10 Tf 0 g)"
            + ("" if copy is None else f"/V{b.text(copy)}"),
        )
        for i, copy in enumerate(copies)
    ]
    v = "" if own is None else f"/V{b.text(own)}"
    listed = " ".join(f"{k} 0 R" for k in kids)
    b.doc.update_object(
        parent,
        f"<</FT/{ft}/Ff {ff}/T{b.text(name)}/DA(/Helv 10 Tf 0 g){v}{extra}"
        f"{b.scripts(scripts)}/Kids[{listed}]>>",
    )
    b.fields.append(parent)
    if scripts and "C" in scripts:
        b.order.append(parent)


def _saved_values(doc: PdfDocument, tmp_path, name: str) -> list[str]:
    doc.save(tmp_path / "saved.pdf")
    with PdfDocument.open(tmp_path / "saved.pdf") as saved:
        page = saved._doc[0]
        boxes = _named(saved, name)
        shown = [page.get_text("text", clip=f.bbox).strip() for f in boxes]
        assert shown == [f.value for f in boxes]
        return shown


@pytest.mark.parametrize("copies", [("old", "old"), ("old", None), (None, "old")])
@pytest.mark.parametrize("own", [None, "old"])
@pytest.mark.parametrize("which", [0, 1])
def test_every_box_of_a_field_shows_what_was_typed(tmp_path, own, copies, which):
    with _make(tmp_path, lambda b: _copies(b, "p", own, copies)) as doc:
        result = doc.fill_field(0, _named(doc, "p")[which].xref, "new")
        assert (result.changed, result.value) == (True, "new")
        assert _saved_values(doc, tmp_path, "p") == ["new", "new"]


def test_a_drop_down_whose_boxes_hold_the_value(tmp_path):
    def build(b):
        opts = f"/Opt[{b.text('x')}{b.text('y')}]"
        _copies(b, "p", None, ("x", "x"), extra=opts, ft="Ch", ff=fb.COMBO)

    with _make(tmp_path, build) as doc:
        assert _fill(doc, "p", 1).value == "y"
        assert _saved_values(doc, tmp_path, "p") == ["y", "y"]


def test_a_refused_entry_puts_the_copies_back(tmp_path):
    with _make(tmp_path, lambda b: _copies(b, "p", None, ("1", "1"), scripts=fb.NUMBER)) as doc:
        with pytest.raises(forms.EntryRefused):
            _fill(doc, "p", "12 boxes")
        assert [f.value for f in _named(doc, "p")] == ["1", "1"]


@pytest.mark.parametrize("own", [None, "1"])
def test_every_box_of_a_total_shows_the_new_figure(tmp_path, own):
    def build(b):
        b.field(0, A, "a", scripts=fb.NUMBER)
        _copies(b, "t", own, ("1", "1"), scripts=SUM_A)

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", "7")
        assert _saved_values(doc, tmp_path, "t") == ["7", "7"]


@pytest.mark.parametrize("own", [None, "old"])
def test_every_box_a_script_writes_to_shows_it(tmp_path, own):
    script = 'this.getField("p").value = this.getField("a").value;'

    def build(b):
        b.field(0, A, "a", scripts=fb.NUMBER)
        b.field(0, B, "helper", scripts={"C": script})
        _copies(b, "p", own, ("old", "old"))

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", "7")
        assert _saved_values(doc, tmp_path, "p") == ["7", "7"]


def test_filling_one_field_leaves_the_copies_of_another(tmp_path):
    def build(b):
        b.field(0, A, "a")
        _copies(b, "p", None, ("old", "old"))

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", "7")
        assert _saved_values(doc, tmp_path, "p") == ["old", "old"]


# --- decimal commas --------------------------------------------------------------
@pytest.mark.parametrize(
    ("stored", "typed"),
    [("1.5", "1,5"), ("-0.25", "-0,25"), ("1.234,56", "1.234,56"), ("N.A.", "N.A.")],
)
def test_only_a_plain_number_is_shown_with_a_decimal_comma(tmp_path, stored, typed):
    with _make(tmp_path, lambda b: b.field(0, A, "a", value=stored, scripts=COMMA)) as doc:
        assert _named(doc, "a")[0].typed_value == typed


def test_fifteen_hundred_typed_over_one_and_a_half_is_stored(tmp_path):
    def build(b):
        b.field(0, A, "a", scripts=COMMA)
        b.field(0, B, "t", scripts=SUM_A)

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", "1,500")
        assert _value(doc, "a") == "1.500"
        assert _fill(doc, "a", "1.500").changed
        assert (_value(doc, "a"), _value(doc, "t")) == ("1500", "1500")


# --- dates, times and accounting figures -------------------------------------------
@pytest.mark.parametrize(
    ("fmt", "typed", "shown"),
    [
        ("yy", "26", "26"),
        ("yy", "05", "05"),
        ("mm", "12", "12"),
        ("m", "3", "3"),
        ("dd", "31", "31"),
        ("d", "5", "5"),
        ("mmmm", "December", "December"),
        ("mmm", "feb", "Feb"),
        ("HH:MM", "14:30", "14:30"),
        ("yyyy", "2026", "2026"),
    ],
)
def test_a_box_for_one_part_of_a_date_takes_it(tmp_path, fmt, typed, shown):
    def build(b):
        b.field(0, A, "a", scripts=fb.date_scripts(fmt))

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", typed)
        doc.save(tmp_path / "saved.pdf")
        with PdfDocument.open(tmp_path / "saved.pdf") as saved:
            assert saved._doc[0].get_text("text", clip=A).strip() == shown


@pytest.mark.parametrize(
    ("fmt", "typed"),
    [("mm", "13"), ("dd", "32"), ("dd", "0"), ("mmmm", "Smarch"), ("HH:MM", "25:00"), ("yy", "x")],
)
def test_nonsense_for_one_part_of_a_date_is_refused(tmp_path, fmt, typed):
    def build(b):
        b.field(0, A, "a", scripts=fb.date_scripts(fmt))

    with _make(tmp_path, build) as doc:
        with pytest.raises(forms.EntryRefused):
            _fill(doc, "a", typed)
        assert _value(doc, "a") == ""


@pytest.mark.parametrize("typed", ["2:30p", "2:30 p", "2:30 pm", "2:30PM"])
def test_a_p_after_a_time_means_the_afternoon(tmp_path, typed):
    scripts = {"K": "AFTime_Keystroke(0);", "F": "AFTime_Format(0);"}
    with _make(tmp_path, lambda b: b.field(0, A, "a", scripts=scripts)) as doc:
        _fill(doc, "a", typed)
        doc.save(tmp_path / "saved.pdf")
        with PdfDocument.open(tmp_path / "saved.pdf") as saved:
            assert saved._doc[0].get_text("text", clip=A).strip() == "14:30"


@pytest.mark.parametrize(
    ("typed", "total"),
    [
        ("(1,234.50)", "-1134.5"),
        ("($1,234.50)", "-1134.5"),
        ("1,234-", "-1134"),
        ("(500)", "-400"),
        ("500-", "-400"),
        ("1,234", "1334"),
        ("Ref (1,234)", "1334"),
    ],
)
def test_figures_written_as_an_accountant_writes_a_minus(tmp_path, typed, total):
    def build(b):
        b.field(0, A, "a")
        b.field(0, B, "b", value="100")
        b.field(0, C, "t", scripts={"C": 'AFSimple_Calculate("SUM", "a,b");'})

    with _make(tmp_path, build) as doc:
        _fill(doc, "a", typed)
        assert _value(doc, "t") == total


# --- boxes that are hard to see ------------------------------------------------------
def test_a_form_box_with_no_size_blocks_nothing(tmp_path):
    def build(b):
        b.field(0, (80, 128, 80, 128), "sig", ft="Sig")
        b.field(0, B, "a")

    with _make(tmp_path, build) as doc:
        assert [tuple(map(round, r)) for r in forms.box_rects(doc._doc, 0)] == [B]


def test_the_word_sign_printed_in_a_signature_box_is_kept(tmp_path):
    def build(b):
        b.field(0, (72, 200, 300, 240), "sig", ft="Sig")
        b.field(0, (72, 300, 300, 340), "sig2", ft="Sig")
        b.doc[0].insert_text((80, 225), "SIGN HERE please", fontsize=9)

    with _make(tmp_path, build) as doc:
        words = [w.text for w in textsource.page_words(doc._doc, 0)]
        assert words == ["PAGE-BODY-0", "SIGN", "HERE", "please"]
        assert len(doc.search("sign here")) == 1


def test_reading_the_words_leaves_the_boxes_as_they_were(tmp_path):
    with _make(tmp_path, lambda b: b.field(0, (72, 200, 300, 240), "sig", ft="Sig")) as doc:
        before = doc._doc[0].get_pixmap().samples
        flags = doc._doc.xref_get_key(_named(doc, "sig")[0].xref, "F")
        textsource.page_words(doc._doc, 0)
        assert doc._doc.xref_get_key(_named(doc, "sig")[0].xref, "F") == flags
        assert doc._doc[0].get_pixmap().samples == before
