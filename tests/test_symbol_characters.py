"""Lines holding a Wingdings or Symbol character, as Word writes them.

Word's bullets and tick boxes read back as private codes (U+F0A7) that only mean
something in the font they came from. An edit of such a line was refused with
"no font on this computer has it".
"""

from __future__ import annotations

from dataclasses import replace

import pymupdf
import pytest

from pdfcore import glyphs
from pdfcore.document import PdfDocument
from pdfcore.textedit import paragraph_blocks, paragraph_runs_blocks


def _symbol_pdf(path, code=0xA7, font="Wingdings-Regular", mapped=True, lines=()):
    """A tick-box line whose symbol reads back as U+F000 + ``code``, or
    ``lines`` as a bulleted list. ``mapped`` False leaves its meaning out."""
    raw = pymupdf.open()
    page = raw.new_page()
    page.insert_text((72, 60), "x", fontname="helv")
    page.clean_contents()  # gives the page its own resources

    def new(body: str, stream: bytes | None = None) -> int:
        xref = raw.get_new_xref()
        raw.update_object(xref, body)
        if stream is not None:
            raw.update_stream(xref, stream)
        return xref

    unicode_map = new(
        "<<>>",
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /X def "
        b"1 begincodespacerange <00><FF> endcodespacerange "
        b"1 beginbfchar <%02X><F0%02X> endbfchar endcmap end end" % (code, code),
    )
    describe = new(
        f"<</Type/FontDescriptor/FontName/{font}/Flags 4/FontBBox[0 -211 1359 899]"
        "/ItalicAngle 0/Ascent 899/Descent -211/CapHeight 899/StemV 80>>"
    )
    symbols = new(
        f"<</Type/Font/Subtype/TrueType/BaseFont/{font}/FirstChar {code}/LastChar {code}"
        f"/Widths[458]/FontDescriptor {describe} 0 R"
        + (f"/ToUnicode {unicode_map} 0 R>>" if mapped else ">>")
    )
    raw.xref_set_key(page.xref, "Resources/Font/WD", f"{symbols} 0 R")
    draw = (
        b"BT /helv 11 Tf 72 600 Td (Tick box: ) Tj /WD 11 Tf <%02X> Tj "
        b"/helv 11 Tf ( agreed terms) Tj ET" % code
    )
    if lines:
        draw = b"".join(
            b"BT /WD 11 Tf 90 %d Td <%02X> Tj ET BT /helv 11 Tf 108 %d Td (%s) Tj ET "
            % (600 - 15 * i, code, 600 - 15 * i, line.encode())
            for i, line in enumerate(lines)
        )
    raw.update_stream(page.get_contents()[0], draw)
    raw.save(path, garbage=4)
    raw.close()
    return path


@pytest.mark.parametrize("offset", [(0.0, 0.0), (50.0, 100.0)], ids=["edit", "move"])
@pytest.mark.parametrize(
    ("code", "font", "shown"),
    [
        (0xA7, "Wingdings-Regular", "▪"),
        (0xFE, "Wingdings-Regular", "☑"),
        (0xB7, "SymbolMT", "•"),
        (0x3B, "Wingdings-Regular", "•"),  # no everyday equivalent: a plain bullet
    ],
)
def test_a_line_with_a_symbol_can_be_edited_and_moved(tmp_path, code, font, shown, offset):
    source = _symbol_pdf(tmp_path / "symbol.pdf", code, font)
    with PdfDocument.open(source) as doc:
        para = next(p for p in doc.paragraphs(0) if "agreed" in p.text)
        plain = doc._doc[0].get_text()
        assert chr(0xF000 + code) in plain, "the file must read back a private code"
        doc.replace_paragraph(0, para, para.text.replace("terms", "rules"), offset=offset)
        doc.save(tmp_path / "out.pdf")
    with PdfDocument.open(tmp_path / "out.pdf") as doc:
        text = "".join(s.text for s in doc.text_spans(0)).replace("\xa0", " ")
    assert "agreed rules" in text
    assert shown in text


@pytest.mark.parametrize("mapped", [True, False], ids=["private code", "reads as §"])
def test_words_square_bullets_stay_square_and_in_place(tmp_path, mapped):
    """Word writes ▪ as code A7 of Wingdings. Without a map of its meaning it
    reads back as "§", and that is what an edit then printed."""
    source = tmp_path / "bullets.pdf"
    _symbol_pdf(source, mapped=mapped, lines=["first item here", "second item here"])
    with PdfDocument.open(source) as doc:
        para = next(p for p in doc.paragraphs(0) if "first" in p.text)
        assert [(b.kind, b.marker) for b in paragraph_blocks(para)] == [("bullet", "▪")] * 2
        runs, blocks = paragraph_runs_blocks(para)
        runs = [replace(r, text=r.text.replace("here", "now")) for r in runs]
        doc.replace_paragraph_runs(0, para, runs, blocks=blocks)
        after = next(p for p in doc.paragraphs(0) if "first" in p.text)
        assert [b.marker for b in paragraph_blocks(after)] == ["▪", "▪"]
        assert "second item now" in after.text.replace("\xa0", " ")
        assert after.bbox[0] == pytest.approx(para.bbox[0], abs=1.0)
        assert "§" not in doc._doc[0].get_text()


def test_every_symbol_has_a_font_that_draws_it():
    """A twin no Windows font holds would bring the refusal straight back."""
    for code, twin in glyphs.WINGDINGS.items():
        assert glyphs.split_by_font(chr(0xF000 + code), "helv")[0][0] == twin


def test_a_character_nothing_can_draw_is_still_refused():
    with pytest.raises(ValueError, match="can't be written"):
        glyphs.split_by_font("\U000f1234", "helv")
