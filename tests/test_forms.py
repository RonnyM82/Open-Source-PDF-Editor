"""The form engine (F4, docs/form-filling-plan.md): fill, clear, save, reopen."""

from __future__ import annotations

import datetime
import random
import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pymupdf
import pytest

import form_builder as fb
from pdfcore import forms, protect, signing
from pdfcore.document import PdfDocument

SAMPLES = Path(__file__).resolve().parents[1] / "samples"
LOAN = SAMPLES / "Home Loan Top Up Application Form (2).pdf"
TAX = SAMPLES / "IR330.pdf"

FREQUENCY = [("Choose...", "Choose..."), ("Weekly", "4.333333"), ("Monthly", "1")]


def _build(tmp_path, **save) -> Path:
    b = fb.FormBuilder(2)
    b.field(0, (72, 60, 250, 80), "name", ff=fb.REQUIRED)
    b.field(0, (72, 90, 250, 110), "code", ff=fb.COMB, extra="/MaxLen 6/MK<</BC[0]>>")
    b.field(0, (72, 120, 250, 170), "notes", ff=fb.MULTILINE)
    b.field(0, (72, 180, 250, 200), "locked", ff=fb.READ_ONLY, value="fixed")
    b.field(0, (72, 210, 250, 230), "screen only", flags=0)
    b.checkbox(0, (72, 240, 86, 254), "agree")
    b.radios("size", [(0, (72, 260, 86, 274), "S"), (0, (92, 260, 106, 274), "L")])
    b.choice(0, (72, 280, 250, 300), "often", FREQUENCY, value="Choose...")
    b.field(0, (72, 310, 150, 330), "amount", scripts=fb.NUMBER)
    b.field(0, (160, 310, 250, 330), "extra", scripts=fb.NUMBER)
    b.field(0, (72, 340, 250, 360), "date", scripts=fb.date_scripts("dd/mm/yyyy"))
    b.choice(0, (300, 60, 400, 120), "one", ["Red", "Green", "Blue"], ff=0)
    b.choice(0, (300, 130, 400, 190), "many", ["Red", "Green", "Blue"], ff=fb.MULTI)
    b.choice(0, (300, 200, 400, 220), "typed", ["Red", "Green"], ff=fb.COMBO | fb.EDIT)
    b.field(1, (72, 60, 250, 80), "monthly", scripts=fb.calc("PRD", "amount", "often"))
    b.field(1, (72, 90, 250, 110), "sum", scripts=fb.calc("SUM", "monthly", "extra"))
    return b.save(tmp_path / "form.pdf", **save)


@pytest.fixture
def form(tmp_path):
    with PdfDocument.open(_build(tmp_path)) as doc:
        yield doc


def _field(doc: PdfDocument, name: str, nth: int = 0) -> forms.FormField:
    found = [f for n in range(doc.page_count) for f in doc.form_fields(n) if f.name == name]
    return found[nth]


def _fill(doc: PdfDocument, name: str, value, nth: int = 0) -> forms.FillResult:
    target = _field(doc, name, nth)
    return doc.fill_field(target.page_index, target.xref, value)


def _value(doc: PdfDocument, name: str) -> str:
    return _field(doc, name).value


def _shown(doc: PdfDocument, name: str, nth: int = 0) -> str:
    """The text drawn inside the field's box."""
    f = _field(doc, name, nth)
    return doc._doc[f.page_index].get_text("text", clip=pymupdf.Rect(f.bbox)).strip()


def _reopen(doc: PdfDocument, tmp_path, name="saved.pdf") -> PdfDocument:
    doc.save(tmp_path / name)
    return PdfDocument.open(tmp_path / name)


def _state(doc: PdfDocument) -> list[str]:
    raw = doc._doc
    unused = set()
    for x in range(1, raw.xref_length()):
        try:
            raw.xref_object(x, compressed=True)
        except RuntimeError:  # a hole in the file's object table
            unused.add(x)
    # Sorted, because putting a value back can change the order of its keys.
    return [
        sorted(re.split(r"(?=/)|>>", raw.xref_object(x, compressed=True)))
        for x in range(1, raw.xref_length())
        if x not in unused
    ]


# --- every field type fills, clears, saves and reopens -----------------------
@pytest.mark.parametrize(
    ("name", "entry", "stored", "shown"),
    [
        ("name", "Jane Example", "Jane Example", "Jane Example"),
        ("name", "Māori Whānau", "Māori Whānau", "Māori Whānau"),
        ("code", "AB12", "AB12", None),
        ("notes", "one\ntwo", "one\ntwo", "one\ntwo"),
        ("often", 1, "4.333333", "Weekly"),
        ("often", "Weekly", "4.333333", "Weekly"),
        ("typed", "Green", "Green", "Green"),
        ("typed", "Purple", "Purple", "Purple"),
        ("amount", "1234.5", "1234.5", "1,234.50"),
        ("amount", "$1,234.50", "1234.50", "1,234.50"),
        ("amount", "-5", "-5", "-5.00"),
        ("date", "26/12/2026", "26/12/2026", "26/12/2026"),
        ("date", "3/4/26", "3/4/26", "03/04/2026"),
        ("one", [1], "Green", None),
        ("many", [0, 2], "Red\nBlue", None),
    ],
)
def test_fill_clear_save_reopen(form, tmp_path, name, entry, stored, shown):
    before = _value(form, name)
    result = _fill(form, name, entry)
    assert result.changed and 0 in result.pages
    assert result.value == stored
    with _reopen(form, tmp_path) as saved:
        assert _value(saved, name) == stored
        if shown is not None:
            assert _shown(saved, name) == shown
    empty = [] if name in ("one", "many") else ""
    if name == "often":
        assert _fill(form, name, 0).changed
        assert _value(form, name) == before
        return
    assert _fill(form, name, empty).changed
    with _reopen(form, tmp_path, "cleared.pdf") as saved:
        assert _value(saved, name) == ""
        if name not in ("one", "many"):
            assert _shown(saved, name) == ""


def test_same_value_changes_nothing(form):
    _fill(form, "name", "Same")
    before = _state(form)
    assert not _fill(form, "name", "Same").changed
    assert not _fill(form, "agree", False).changed
    assert not _fill(form, "many", []).changed
    assert _state(form) == before


def test_checkbox(form, tmp_path):
    assert _fill(form, "agree", True).value == "Yes"
    with _reopen(form, tmp_path) as saved:
        assert _field(saved, "agree").checked
        assert _fill(saved, "agree", False).changed
        assert not _field(saved, "agree").checked


def test_checkbox_keeps_the_forms_own_tick(form):
    """Filling a text box afterwards must not redraw the tick in MuPDF's style."""
    _fill(form, "agree", True)
    f = _field(form, "agree")
    look = form._doc[0].get_pixmap(clip=pymupdf.Rect(f.bbox), dpi=200).samples
    _fill(form, "name", "After")
    assert form._doc[0].get_pixmap(clip=pymupdf.Rect(f.bbox), dpi=200).samples == look


def test_radio_group(form, tmp_path):
    _fill(form, "size", True, nth=0)
    _fill(form, "size", True, nth=1)
    assert [_field(form, "size", i).checked for i in (0, 1)] == [False, True]
    # The group must keep a choice, so clicking the chosen one does nothing.
    assert not _fill(form, "size", False, nth=1).changed
    with _reopen(form, tmp_path) as saved:
        assert [_field(saved, "size", i).checked for i in (0, 1)] == [False, True]
        assert _value(saved, "size") == "L"


@pytest.mark.parametrize(("unison", "expected"), [(True, [True, True]), (False, [True, False])])
def test_radio_buttons_that_switch_together(tmp_path, unison, expected):
    b = fb.FormBuilder(2)
    flags = fb.RADIO | fb.NO_TOGGLE_OFF | (fb.UNISON if unison else 0)
    b.radios(
        "pick",
        [
            (0, (72, 60, 86, 74), "A"),
            (1, (72, 60, 86, 74), "A"),
            (1, (92, 60, 106, 74), "B"),
        ],
        ff=flags,
    )
    with PdfDocument.open(b.save(tmp_path / "r.pdf")) as doc:
        result = _fill(doc, "pick", True, nth=0)
        assert result.pages == ((0, 1) if unison else (0,))
        with _reopen(doc, tmp_path) as saved:
            assert [_field(saved, "pick", i).checked for i in (0, 1)] == expected
            _fill(saved, "pick", True, nth=2)
            assert [_field(saved, "pick", i).checked for i in range(3)] == [False, False, True]


def test_radio_that_may_be_switched_off(tmp_path):
    b = fb.FormBuilder(1)
    b.radios("pick", [(0, (72, 60, 86, 74), "A")], ff=fb.RADIO)
    with PdfDocument.open(b.save(tmp_path / "r.pdf")) as doc:
        _fill(doc, "pick", True)
        assert _fill(doc, "pick", False).changed
        assert not _field(doc, "pick").checked


# --- lists -------------------------------------------------------------------
def test_list_box_shows_what_is_chosen(form):
    f = _field(form, "many")
    page = form._doc[0]
    clip = pymupdf.Rect(f.bbox)
    _fill(form, "many", [1])
    data = page.get_pixmap(clip=clip, dpi=72)
    row = (10 * 1.116) or 0
    colours = [data.pixel(80, int(5 + i * row)) for i in range(3)]
    assert colours[1] != (255, 255, 255)
    assert colours[0] == colours[2] == (255, 255, 255)


def test_single_choice_list_refuses_two(form):
    before = _state(form)
    with pytest.raises(forms.EntryRefused, match="Only one"):
        _fill(form, "one", [0, 1])
    assert _state(form) == before


def test_list_scrolls_to_the_choice(tmp_path):
    b = fb.FormBuilder(1)
    b.choice(0, (72, 60, 200, 100), "long", [f"Row {i}" for i in range(30)], ff=0)
    with PdfDocument.open(b.save(tmp_path / "l.pdf")) as doc:
        _fill(doc, "long", [20])
        assert "Row 20" in _shown(doc, "long")


# --- totals ------------------------------------------------------------------
def test_total_on_another_page(form, tmp_path):
    _fill(form, "amount", "100")
    result = _fill(form, "often", 1)
    assert result.pages == (0, 1)
    assert _value(form, "monthly") == "433.3333"
    _fill(form, "extra", "1,000.10")
    with _reopen(form, tmp_path) as saved:
        assert _shown(saved, "monthly") == "433.33"
        assert _shown(saved, "sum") == "1,433.43"


def test_unchosen_drop_down_counts_as_zero(form):
    _fill(form, "amount", "100")
    assert _value(form, "monthly") == "0"
    assert _shown(form, "monthly") == "0.00"


def test_totals_have_no_binary_dust(tmp_path):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 200, 80), "a", scripts=fb.NUMBER)
    b.field(0, (72, 90, 200, 110), "b", scripts=fb.NUMBER)
    b.field(0, (72, 120, 200, 140), "t", scripts=fb.calc("PRD", "a", "b"))
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        _fill(doc, "a", "19.95")
        _fill(doc, "b", "3")
        assert _value(doc, "t") == "59.85"
        _fill(doc, "b", "0.1")  # exactly half a cent: 1.995
        assert _shown(doc, "t") == "2.00"


@pytest.mark.parametrize(
    ("op", "expected"), [("SUM", "9"), ("PRD", "0"), ("AVG", "3"), ("MIN", "0"), ("MAX", "7")]
)
def test_every_kind_of_sum_with_a_blank(tmp_path, op, expected):
    b = fb.FormBuilder(1)
    for i, name in enumerate("abc"):
        b.field(0, (72, 60 + 30 * i, 200, 80 + 30 * i), name, scripts=fb.NUMBER)
    b.field(0, (72, 200, 200, 220), "t", scripts=fb.calc(op, "a", "b", "c"))
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        _fill(doc, "a", "2")
        _fill(doc, "c", "7")
        assert _value(doc, "t") == expected


def test_sum_of_a_named_group(tmp_path):
    b = fb.FormBuilder(1)
    members = [
        b.field(0, (72, 60 + 30 * i, 200, 80 + 30 * i), f"n{i}", scripts=fb.NUMBER)
        for i in range(3)
    ]
    b.group("costs", members)
    b.field(0, (72, 200, 200, 220), "t", scripts=fb.calc("SUM", "costs"))
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        for i, amount in enumerate(("1", "2", "4")):
            _fill(doc, f"costs.n{i}", amount)
        assert _value(doc, "t") == "7"


@pytest.mark.parametrize(
    "script",
    [
        'event.value = getField("a").value / getField("b").value;',
        'event.value = Number("x");',
        "event.value = undefined;",
        "event.value = 1 / 0;",
    ],
)
def test_nan_is_never_saved(tmp_path, script):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 200, 80), "a", scripts=fb.NUMBER)
    b.field(0, (72, 90, 200, 110), "b", scripts=fb.NUMBER)
    b.field(0, (72, 120, 200, 140), "ratio", scripts={"C": script})
    b.field(0, (72, 150, 200, 170), "after", scripts=fb.calc("SUM", "ratio", "a"))
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        _fill(doc, "a", "0")
        with _reopen(doc, tmp_path) as saved:
            assert _value(saved, "ratio") == ""
            assert _value(saved, "after") == "0"
            assert (
                b"nan"
                not in b"".join(
                    saved._doc.xref_stream(x) or b"" for x in range(1, saved._doc.xref_length())
                ).lower()
            )


def test_a_name_that_reads_nan_is_kept(form):
    _fill(form, "name", "Nan")
    assert _value(form, "name") == "Nan"


def test_a_file_already_holding_nan_is_repaired(tmp_path):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 200, 80), "a", scripts=fb.NUMBER)
    b.field(0, (72, 90, 200, 110), "t", value="NaN", scripts=fb.calc("SUM", "a"))
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        _fill(doc, "a", "3")
        assert _value(doc, "t") == "3"


def test_read_only_total_still_updates(tmp_path):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 200, 80), "a", scripts=fb.NUMBER)
    b.field(0, (72, 90, 200, 110), "t", ff=fb.READ_ONLY, scripts=fb.calc("SUM", "a"))
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        _fill(doc, "a", "3")
        assert _value(doc, "t") == "3"
        with pytest.raises(forms.FieldLocked, match="read-only"):
            _fill(doc, "t", "9")


# --- refusals leave the document alone ---------------------------------------
@pytest.mark.parametrize(
    ("name", "entry", "message"),
    [
        ("amount", "abc", "numbers only"),
        ("amount", "NaN", "numbers only"),
        ("amount", "1,2", "numbers only"),
        ("date", "31/02/2026", "written like 26/12/2026"),
        ("date", "12/26/2026", "written like 26/12/2026"),
        ("code", "ABCDEFG", "6 characters at most"),
        ("locked", "new", "read-only"),
        ("often", "Yearly", "isn't one of the choices"),
        ("often", 9, "isn't one of the choices"),
    ],
)
def test_refused_entry_changes_nothing(form, name, entry, message):
    _fill(form, "amount", "5")
    before = _state(form)
    with pytest.raises(forms.FormError, match=message):
        _fill(form, name, entry)
    assert _state(form) == before
    # And the form still works afterwards.
    _fill(form, "extra", "7")
    assert _value(form, "sum") == "7"


def test_refusal_undoes_what_the_forms_script_did(tmp_path):
    b = fb.FormBuilder(1)
    meddler = 'getField("other").value = "changed"; getField("other").display = display.hidden;'
    b.field(
        0,
        (72, 60, 200, 80),
        "a",
        scripts={
            "V": meddler + 'if (event.value == "bad") { event.rc = false; app.alert("Use tea."); }'
        },
    )
    b.field(0, (72, 90, 200, 110), "other", value="kept")
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        before = _state(doc)
        with pytest.raises(forms.EntryRefused, match="Use tea."):
            _fill(doc, "a", "bad")
        assert _state(doc) == before
        _fill(doc, "a", "good")
        assert _value(doc, "other") == "changed"


def test_range_message(tmp_path):
    b = fb.FormBuilder(1)
    scripts = {**fb.NUMBER, "V": "AFRange_Validate(true, 1, true, 10);"}
    b.field(0, (72, 60, 200, 80), "a", scripts=scripts)
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        with pytest.raises(forms.EntryRefused, match="from 1 to 10"):
            _fill(doc, "a", "11")
        _fill(doc, "a", "10")
        assert _fill(doc, "a", "").changed


@pytest.mark.parametrize(
    ("scripts", "good", "bad", "message"),
    [
        ({"K": "AFSpecial_Keystroke(0);", "F": "AFSpecial_Format(0);"}, "12345", "12", "ZIP"),
        ({"K": 'AFSpecial_KeystrokeEx("99-999");'}, "12-345", "x", "99-999"),
        ({"K": "AFTime_Keystroke(0);", "F": "AFTime_Format(0);"}, "14:30", "x", "time"),
        ({"K": 'AFDate_KeystrokeEx("mm/dd/yyyy");'}, "12/26/2026", "26/12/2026", "12/26/2026"),
        (
            {"K": "AFPercent_Keystroke(2, 0);", "F": "AFPercent_Format(2, 0);"},
            "0.5",
            "x",
            "numbers",
        ),
    ],
)
def test_other_formats_fill_refuse_and_clear(tmp_path, scripts, good, bad, message):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 200, 80), "a", scripts=scripts)
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        assert _fill(doc, "a", good).changed
        with pytest.raises(forms.EntryRefused, match=message):
            _fill(doc, "a", bad)
        assert _value(doc, "a") == good
        _fill(doc, "a", "")
        assert _value(doc, "a") == "" == _shown(doc, "a")


def test_percent_sign_is_understood(tmp_path):
    b = fb.FormBuilder(1)
    b.field(
        0,
        (72, 60, 200, 80),
        "a",
        scripts={"K": "AFPercent_Keystroke(1, 0);", "F": "AFPercent_Format(1, 0);"},
    )
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        _fill(doc, "a", "7.5%")
        assert (_value(doc, "a"), _shown(doc, "a")) == ("0.075", "7.5%")


# --- whole-form locks --------------------------------------------------------
def _protected(tmp_path, changes) -> PdfDocument:
    mask = protect.permissions_mask(changes=changes, allow_print=True, allow_copy=True)
    path = _build(
        tmp_path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="own", permissions=mask
    )
    return PdfDocument.open(path)


def test_filling_allowed_without_editing(tmp_path):
    with _protected(tmp_path, protect.ChangesAllowed.FORM_FILL) as doc:
        assert not doc.permissions.can_modify
        _fill(doc, "name", "Māori")
        doc.save_in_place()
        assert _value(doc, "name") == "Māori"
        assert not doc.permissions.can_modify


@pytest.mark.parametrize("changes", [protect.ChangesAllowed.NONE, protect.ChangesAllowed.PAGES])
def test_filling_not_allowed(tmp_path, changes):
    with _protected(tmp_path, changes) as doc:
        assert doc.form_lock_reason() == forms.PERMISSION_REASON
        before = _state(doc)
        with pytest.raises(forms.FieldLocked, match="permissions"):
            _fill(doc, "name", "x")
        with pytest.raises(forms.FieldLocked):
            doc.reset_form()
        assert _state(doc) == before
        doc.unlock("own")
        assert _fill(doc, "name", "x").changed


def test_signed_form_is_locked(tmp_path, form):
    p12 = signing.generate_self_signed_p12(tmp_path / "c.p12", "Test", "pw")
    form.save_signed(tmp_path / "signed.pdf", signing.load_pkcs12_signer(p12, "pw"))
    with PdfDocument.open(tmp_path / "signed.pdf") as doc:
        assert doc.form_lock_reason() == forms.SIGNED_REASON
        for name, value in (("name", "x"), ("agree", True), ("many", [1])):
            with pytest.raises(forms.FieldLocked, match="signed"):
                _fill(doc, name, value)


def test_empty_signature_box_does_not_lock(tmp_path):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 200, 80), "a")
    b.field(0, (72, 90, 200, 130), "sign here", ft="Sig")
    with PdfDocument.open(b.save(tmp_path / "s.pdf")) as doc:
        assert doc.form_lock_reason() is None
        assert _fill(doc, "a", "x").changed
        box = _field(doc, "sign here")
        assert box.kind == "signature" and not box.signed
        with pytest.raises(forms.FieldLocked, match="signature box"):
            _fill(doc, "sign here", "x")


def test_xfa_form_is_locked(tmp_path):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 200, 80), "a")
    with PdfDocument.open(b.save(tmp_path / "x.pdf", form_extra="/XFA[(a)(b)]")) as doc:
        assert "Acrobat" in doc.form_lock_reason()


# --- scripts -----------------------------------------------------------------
def test_scripts_are_off_until_a_field_is_filled(form):
    pdf = forms._pdf(form._doc)
    form.form_fields(0)
    form.render_page(0)
    assert not pymupdf.mupdf.pdf_js_supported(pdf)
    _fill(form, "name", "x")
    assert pymupdf.mupdf.pdf_js_supported(pdf)


def test_filling_still_works_after_undo_and_save(form):
    _fill(form, "often", 1)
    shot = form.snapshot()
    _fill(form, "amount", "100")
    form.restore(shot)
    _fill(form, "amount", "200")
    assert _value(form, "monthly") == "866.6666"
    form.save_in_place()
    _fill(form, "amount", "300")
    assert _value(form, "monthly") == "1299.9999"


def test_startup_script_helps_but_does_not_answer(tmp_path):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 200, 80), "a", scripts={"V": "event.value = shout(event.value);"})
    b.field(0, (72, 90, 200, 110), "b", value="mine")
    script = 'function shout(s) { return s.toUpperCase(); } getField("b").value = "theirs";'
    with PdfDocument.open(b.save(tmp_path / "t.pdf", script=script)) as doc:
        _fill(doc, "a", "hi")
        assert (_value(doc, "a"), _value(doc, "b")) == ("HI", "mine")


def test_endless_script_is_stopped(tmp_path):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 200, 80), "a", scripts={"V": "while (true) {}"})
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        started = datetime.datetime.now()
        try:
            _fill(doc, "a", "hi")
        except forms.FormError:
            pass
        assert (datetime.datetime.now() - started).total_seconds() < 10


def test_text_colour_of_a_number_is_kept(tmp_path):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 200, 80), "a", scripts=fb.NUMBER, da="/Helv 10 Tf 0 0 1 rg")
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        _fill(doc, "a", "5")
        span = doc._doc[0].get_text("dict", clip=pymupdf.Rect(_field(doc, "a").bbox))
        assert span["blocks"][0]["lines"][0]["spans"][0]["color"] == 0x0000FF


# --- drawing -----------------------------------------------------------------
def _ink(doc: PdfDocument, name: str) -> pymupdf.Rect:
    """The dark area inside a field's box, in points from its corner."""
    f = _field(doc, name)
    pix = doc._doc[f.page_index].get_pixmap(clip=pymupdf.Rect(f.bbox) + (2, 2, -2, -2), dpi=288)
    dark = [
        (x, y) for y in range(pix.height) for x in range(pix.width) if sum(pix.pixel(x, y)) < 300
    ]
    xs, ys = [p[0] for p in dark], [p[1] for p in dark]
    return pymupdf.Rect(min(xs), min(ys), max(xs), max(ys)) / 4


def test_macrons_are_drawn_whole(form):
    _fill(form, "name", "Whānau")
    ink = _ink(form, "name")
    assert ink.y0 > 0.5 and ink.y1 < 15


def test_comb_spacing_with_a_macron(form):
    _fill(form, "code", "ABCD")
    plain = _ink(form, "code")
    _fill(form, "code", "ĀBCD")
    macron = _ink(form, "code")
    assert abs(macron.x1 - plain.x1) < 2  # not bunched up at the left


@pytest.mark.parametrize("text", ["Wellington", "Te Whanganui-a-Tara, Āotearoa"])
def test_automatic_size_fits_the_box(tmp_path, text):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 172, 84), "a", da="/Helv 0 Tf 0 g")
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        result = _fill(doc, "a", text)
        assert not result.overflow
        assert _shown(doc, "a") == text
        assert _ink(doc, "a").x1 < 96
        # The field keeps its automatic size for other programs.
        assert "/Helv 0 Tf" in doc._doc.xref_get_key(_field(doc, "a").xref, "DA")[1]


def test_automatic_size_of_several_lines(tmp_path):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 272, 100), "a", ff=fb.MULTILINE, da="/Helv 0 Tf 0 g")
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        assert not _fill(doc, "a", "\n".join("abcd")).overflow
        assert _ink(doc, "a").y1 < 36
        assert _fill(doc, "a", "\n".join("abcdefghijklmnop")).overflow


@pytest.mark.parametrize("align", [0, 1, 2])
@pytest.mark.parametrize("da", ["/Helv 10 Tf 0 g", "/TiRo 10 Tf 0 g", "/Helv 0 Tf 0 g"])
def test_macrons_stay_on_one_line_where_plain_letters_would(tmp_path, da, align):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 232, 84), "a", da=da, extra=f"/Q {align}")
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        _fill(doc, "a", "Te Whanganui-a-Tara Aotearoa")
        plain = _ink(doc, "a")
        assert not _fill(doc, "a", "Te Whanganui-a-Tara Āotearoa").overflow
        assert _shown(doc, "a") == "Te Whanganui-a-Tara Āotearoa"
        macron = _ink(doc, "a")
        # The serif font with macrons is about 9% wider, so only the edge the
        # text is aligned to must match there.
        slack = 14 if "TiRo" in da else 6
        assert abs(macron.x0 - plain.x0) < (3 if align == 0 else slack)
        assert abs(macron.x1 - plain.x1) < (3 if align == 2 else slack)
        assert abs(macron.y1 - plain.y1) < 2
        too_long = "Te Whanganui-a-Tara Āotearoa " * 3
        assert _fill(doc, "a", too_long).overflow


def test_macrons_stay_on_one_line_at_any_width(tmp_path):
    """MuPDF writes the same layout slightly differently at some sizes."""
    b = fb.FormBuilder(1)
    for i, width in enumerate(range(150, 270, 3)):
        b.field(0, (72, 70 + 17 * i, 72 + width, 86 + 17 * i), f"w{i}")
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        for i in range(40):
            _fill(doc, f"w{i}", "Te Whanganui-a-Tara Āotearoa")
            assert _shown(doc, f"w{i}") == "Te Whanganui-a-Tara Āotearoa", i


def test_greek_and_cyrillic_are_drawn_at_the_right_size(form):
    _fill(form, "name", "Hxx")
    plain = _ink(form, "name")
    for text in ("Нхх", "Ηχχ"):
        _fill(form, "name", text)
        assert abs(_ink(form, "name").height - plain.height) < 3


def test_overflow_is_reported(form):
    assert not _fill(form, "name", "short").overflow
    assert _fill(form, "name", "a much longer entry than this box can possibly show").overflow


def test_old_formatted_text_does_not_hide_the_entry(tmp_path):
    b = fb.FormBuilder(1)
    rich = "/RV(<?xml version='1.0'?><body><p>OLD</p></body>)"
    b.field(0, (72, 60, 250, 80), "a", ff=1 << 25, value="OLD", extra=rich)
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        _fill(doc, "a", "NEW")
        assert _shown(doc, "a") == "NEW"


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_boxes_on_a_rotated_page(tmp_path, rotation):
    path = _build(tmp_path)
    raw = pymupdf.open(path)
    raw[0].set_rotation(rotation)
    raw.save(tmp_path / "rotated.pdf")
    raw.close()
    with PdfDocument.open(tmp_path / "rotated.pdf") as doc:
        assert _field(doc, "name").bbox == pytest.approx((72, 60, 250, 80), abs=0.01)
        _fill(doc, "name", "Turned")
        assert _shown(doc, "name") == "Turned"


# --- the same field in two places --------------------------------------------
def test_field_shown_on_two_pages(tmp_path):
    b = fb.FormBuilder(2)
    parent = b.new()
    kids = [b.box(n, (72, 60, 200, 80), f"/Parent {parent} 0 R") for n in (0, 1)]
    b.doc.update_object(
        parent, f"<</FT/Tx/T(both)/DA(/Helv 10 Tf 0 g)/Kids[{kids[0]} 0 R {kids[1]} 0 R]>>"
    )
    b.fields.append(parent)
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        assert _fill(doc, "both", "twice", nth=1).pages == (0, 1)
        with _reopen(doc, tmp_path) as saved:
            assert [_shown(saved, "both", i) for i in (0, 1)] == ["twice", "twice"]


# --- tab order ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("tabs", "expected"),
    [(None, "cadb"), ("W", "cadb"), ("S", "cadb"), ("R", "abcd"), ("C", "acbd")],
)
def test_tab_order(tmp_path, tabs, expected):
    b = fb.FormBuilder(1)
    spots = {"a": (72, 60), "b": (300, 62), "c": (72, 100), "d": (300, 100)}
    for name in "cadb":
        x, y = spots[name]
        b.field(0, (x, y, x + 100, y + 20), name)
    if tabs:
        b.doc.xref_set_key(b.doc[0].xref, "Tabs", f"/{tabs}")
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        assert "".join(f.name for f in doc.form_fields(0)) == expected


# --- reset -------------------------------------------------------------------
def _with_button(tmp_path, action: str) -> PdfDocument:
    b = fb.FormBuilder(2)
    b.field(0, (72, 60, 250, 80), "a", value="now", extra="/DV(was)")
    b.field(0, (72, 90, 250, 110), "b", scripts=fb.NUMBER)
    b.checkbox(0, (72, 120, 86, 134), "tick")
    b.choice(0, (72, 140, 250, 160), "often", FREQUENCY, extra="/DV(4.333333)")
    b.field(1, (72, 90, 250, 110), "t", scripts=fb.calc("SUM", "b"))
    b.field(0, (300, 60, 350, 80), "button", ft="Btn", ff=fb.PUSH, extra=action)
    doc = PdfDocument.open(b.save(tmp_path / "b.pdf"))
    _fill(doc, "a", "typed")
    _fill(doc, "b", "7")
    _fill(doc, "tick", True)
    _fill(doc, "often", 2)
    return doc


@pytest.mark.parametrize(
    "action",
    [
        "/A<</S/ResetForm/Fields[]/Flags 1>>",  # how the tax form stores it
        "/A<</S/ResetForm>>",
        "/A<</S/JavaScript/JS(this.resetForm\\(\\);)>>",
        "/AA<</U<</S/ResetForm>>>>",
    ],
)
def test_reset_button_resets_everything(tmp_path, action):
    with _with_button(tmp_path, action) as doc:
        button = _field(doc, "button")
        found = doc.form_button_action(0, button.xref)
        assert found.kind == "reset"
        result = doc.reset_form(found.names, exclude=found.exclude)
        assert result.pages == (0, 1)
        with _reopen(doc, tmp_path) as saved:
            assert [_value(saved, n) for n in ("a", "b", "often")] == ["was", "", "4.333333"]
            assert _shown(saved, "often") == "Weekly"
            assert not _field(saved, "tick").checked
            assert _value(saved, "t") == "0"


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("/A<</S/ResetForm/Fields[(a)]>>", ["was", "7"]),
        ("/A<</S/ResetForm/Fields[(a)]/Flags 1>>", ["typed", ""]),
        ('/A<</S/JavaScript/JS(this.resetForm\\(["b"]\\);)>>', ["typed", ""]),
    ],
)
def test_reset_button_for_some_fields(tmp_path, action, expected):
    with _with_button(tmp_path, action) as doc:
        found = doc.form_button_action(0, _field(doc, "button").xref)
        doc.reset_form(found.names, exclude=found.exclude)
        assert [_value(doc, n) for n in ("a", "b")] == expected


@pytest.mark.parametrize(
    ("action", "words"),
    [
        ("/A<</S/SubmitForm/F(http://example.com)>>", "sends the form"),
        ("/A<</S/URI/URI(http://example.com)>>", "web page"),
        ("/A<</S/Launch/F(x.exe)>>", "another program"),
        ("/A<</S/JavaScript/JS(app.beep\\(\\);)>>", "script"),
    ],
)
def test_other_buttons_are_explained(tmp_path, action, words):
    with _with_button(tmp_path, action) as doc:
        found = doc.form_button_action(0, _field(doc, "button").xref)
        assert found.kind == "unsupported" and words in found.message


def test_reset_of_a_form_already_reset_changes_nothing(form):
    form.reset_form()  # the first one works out the totals, which start blank
    before = _state(form)
    assert not form.reset_form().changed
    assert _state(form) == before


# --- printing ----------------------------------------------------------------
def test_do_not_print_fields_are_hidden_only_while_printing(form):
    _fill(form, "screen only", "SECRET")
    before = _state(form)
    assert "SECRET" in form._doc[0].get_text()
    changed = form.prepare_form_for_print()
    dark = min(form._doc[0].get_pixmap(clip=(72, 210, 250, 230)).samples)
    form.restore_form_after_print(changed)
    assert dark > 200
    assert _state(form) == before
    assert min(form._doc[0].get_pixmap(clip=(72, 210, 250, 230)).samples) < 100


def test_the_sign_here_tag_is_shown_but_never_printed(tmp_path):
    """MuPDF draws an orange SIGN tag in an empty signature box. It is not part
    of the file, and no other program shows it."""
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 250, 100), "signature", ft="Sig")
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:

        def colours() -> int:
            pix = doc._doc[0].get_pixmap(clip=(74, 62, 248, 98))
            return len({pix.pixel(x, y) for x in range(pix.width) for y in range(pix.height)})

        assert colours() > 1, "nothing to hide: this test proves nothing"
        before = _state(doc)
        changed = doc.prepare_form_for_print()
        assert colours() == 1
        doc.restore_form_after_print(changed)
        assert _state(doc) == before and colours() > 1
        assert "SIGN" not in doc.page_text(0).text


# --- Reader usage rights -----------------------------------------------------
def test_usage_rights_seal_is_removed_when_filled(tmp_path):
    b = fb.FormBuilder(1)
    b.field(0, (72, 60, 250, 80), "a")
    b.doc.xref_set_key(b.doc.pdf_catalog(), "Perms", "<</UR3<</Type/Sig>>>>")
    with PdfDocument.open(b.save(tmp_path / "t.pdf")) as doc:
        _fill(doc, "a", "x")
        assert "UR3" not in doc._doc.xref_object(doc._doc.pdf_catalog())


# --- the real forms (never committed; skipped when missing) ------------------
def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), ROUND_HALF_UP)


@pytest.mark.skipif(not LOAN.exists(), reason="sample form not present")
@pytest.mark.parametrize("choose", [True, False], ids=["chosen", "left on Choose..."])
def test_loan_form_totals(tmp_path, choose):
    """All 21 totals, against sums worked out here from the form's own scripts."""
    rng = random.Random(4)
    with PdfDocument.open(LOAN) as doc:
        everything = {f.name: f for n in range(7) for f in doc.form_fields(n)}
        raw = doc._doc
        order = [forms._full_name(o) for o in forms._items(forms._get(forms._acroform(raw), "CO"))]
        assert len(order) == 21
        sources = {}
        for name in order:
            script = forms._action_script(forms._raw_object(raw, everything[name]), "C")
            op = script.split('"')[1]
            sources[name] = (op, script.split('"')[3::2])
        numbers: dict[str, Decimal] = {}
        for _, names in sources.values():
            for name in names:
                f = everything[name]
                if name in numbers or name in sources:
                    continue
                if f.kind == "combo":
                    pick = rng.randrange(1, len(f.choices)) if choose else 0
                    if pick:
                        _fill(doc, name, pick)
                    numbers[name] = Decimal(f.choices[pick].value) if pick else Decimal(0)
                else:
                    amount = Decimal(rng.randrange(1, 999999)) / 100
                    _fill(doc, name, f"{amount:,.2f}")
                    numbers[name] = amount
        expected = {}
        for name in order:
            op, names = sources[name]
            total = Decimal(0) if op == "SUM" else Decimal(1)
            for part in names:
                value = numbers.get(part, expected.get(part))
                total = total + value if op == "SUM" else total * value
            expected[name] = total
        with _reopen(doc, tmp_path) as saved:
            for name in order:
                shown = _shown(saved, name).replace(",", "")
                assert "nan" not in shown.lower()
                assert Decimal(shown or "0") == _cents(expected[name]), name


@pytest.mark.skipif(not LOAN.exists(), reason="sample form not present")
def test_loan_form_dates_print_once_filled(tmp_path):
    with PdfDocument.open(LOAN) as doc:
        assert not _field(doc, "4 4").prints
        _fill(doc, "4 4", "26122026")
        assert _field(doc, "4 4").prints
        before = _state(doc)
        with pytest.raises(forms.EntryRefused, match="Use numbers only"):
            _fill(doc, "4 4", "26 Dec")
        assert _state(doc) == before
        _fill(doc, "4 4", "")
        assert not _field(doc, "4 4").prints


@pytest.mark.skipif(not LOAN.exists(), reason="sample form not present")
def test_every_loan_form_field_fills_and_clears(tmp_path):
    with PdfDocument.open(LOAN) as doc:
        wanted = {}
        for n in range(7):
            for f in doc.form_fields(n):
                if not f.fillable or f.name in wanted:
                    continue
                if f.kind in ("checkbox", "radio"):
                    entry = True
                elif f.kind == "combo":
                    entry = 1
                elif f.entry == "number":
                    entry = "12.5"
                elif f.max_length:
                    entry = "1" * f.max_length
                else:
                    entry = "Tē āe"
                doc.fill_field(n, f.xref, entry)
                wanted[f.name] = entry
        with _reopen(doc, tmp_path) as saved:
            totals = {
                forms._full_name(o)
                for o in forms._items(forms._get(forms._acroform(saved._doc), "CO"))
            }
            for n in range(7):
                for f in saved.form_fields(n):
                    entry = wanted.get(f.name)
                    if isinstance(entry, str) and f.name not in totals:
                        assert f.value == entry
            saved.reset_form()
            for n in range(7):
                for f in saved.form_fields(n):
                    assert not f.checked
                    assert f.value in ("", "Choose...", "0", "Off"), f


@pytest.mark.skipif(not TAX.exists(), reason="sample form not present")
def test_tax_form_fill_and_reset(tmp_path):
    with PdfDocument.open(TAX) as doc:
        fields = doc.form_fields(0)
        for f in fields:
            if f.fillable:
                doc.fill_field(0, f.xref, "M" if f.max_length else "Whānau")
        with _reopen(doc, tmp_path) as saved:
            assert _shown(saved, "First Name") == "Whānau"
            button = _field(saved, "RESET FORM")
            action = saved.form_button_action(0, button.xref)
            assert action.kind == "reset"
            saved.reset_form(action.names, exclude=action.exclude)
            assert all(not f.value for f in saved.form_fields(0))
