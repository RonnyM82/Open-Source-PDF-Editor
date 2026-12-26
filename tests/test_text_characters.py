"""No character is ever swapped for a dot when text is written in a standard font.

PyMuPDF writes U+00B7 for every character above U+00FF in a base-14 font, so
editing a line that held a dash, a curly quote or a macron silently damaged it
(found by the hands-on script, 2026-12-26; present since the first release).
"""

from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest

from pdfcore.document import PdfDocument
from pdfcore.textedit import StyledRun, TextStyle, _style_text_width

TYPOGRAPHY = "A–B — “q” ‘r’ • € … ™ Š ž"
MACRONS = "Māori whānau Āotearoa ē ī ō ū"
OTHERS = "Łódź Ж Ω ≤ →"
CODES = ["helv", "hebo", "heit", "hebi", "tiro", "tibo", "tiit", "tibi", "cour", "cobo"]


@pytest.fixture
def blank(tmp_path):
    raw = pymupdf.open()
    raw.new_page()
    raw.save(tmp_path / "blank.pdf")
    raw.close()
    with PdfDocument.open(tmp_path / "blank.pdf") as doc:
        yield doc


def _lines(doc: PdfDocument, tmp_path, n: int = 0) -> list[str]:
    # A copy, because an open document must be reopened after it is saved.
    with pymupdf.open(stream=doc.snapshot(), filetype="pdf") as copy:
        copy.save(tmp_path / "out.pdf", garbage=4, deflate=True)
    with pymupdf.open(tmp_path / "out.pdf") as saved:
        return [
            "".join(s["text"] for s in line["spans"]).replace("\xa0", " ").strip()
            for block in saved[n].get_text("dict")["blocks"]
            for line in block.get("lines", [])
        ]


@pytest.mark.parametrize("code", CODES)
@pytest.mark.parametrize("text", [TYPOGRAPHY, MACRONS, OTHERS])
def test_inserted_text_keeps_every_character(blank, tmp_path, code, text):
    blank.insert_text(0, (72, 100), text, style=TextStyle(code=code))
    assert _lines(blank, tmp_path) == [text]


def test_typographic_characters_embed_nothing(blank):
    blank.insert_text(0, (72, 100), TYPOGRAPHY)
    assert [f[1] for f in blank._doc.get_page_fonts(0)] == ["n/a"]


@pytest.mark.parametrize("text", [TYPOGRAPHY, MACRONS])
def test_width_matches_what_is_drawn(blank, text):
    blank.insert_text(0, (72, 100), text + "|")
    chars = [
        c
        for b in blank._doc[0].get_text("rawdict")["blocks"]
        for line in b["lines"]
        for s in line["spans"]
        for c in s["chars"]
    ]
    assert chars[-1]["c"] == "|"
    if text == TYPOGRAPHY:
        assert _style_text_width(TextStyle(), text) == pytest.approx(
            chars[-1]["origin"][0] - 72, abs=0.05
        )
    # Every character starts where the one before it ended: no gaps, no overlaps.
    for one, two in zip(chars, chars[1:], strict=False):
        assert two["origin"][0] == pytest.approx(one["bbox"][2], abs=0.6)


@pytest.mark.parametrize("text", [TYPOGRAPHY, MACRONS])
def test_editing_and_moving_a_paragraph_keeps_its_characters(blank, tmp_path, text):
    blank.insert_text(0, (72, 100), text)
    para = blank.paragraph_at(0, 80, 97)
    blank.replace_paragraph(0, para, text + " more – ōkay", width=440)
    assert _lines(blank, tmp_path) == [text + " more – ōkay"]
    para = blank.paragraph_at(0, 80, 97)
    blank.replace_paragraph(0, para, text, offset=(10, 40))
    assert _lines(blank, tmp_path) == [text]


def test_editing_one_line_keeps_its_characters(blank, tmp_path):
    blank.insert_text(0, (72, 100), "plain")
    blank.replace_text(0, blank.text_spans(0)[0], TYPOGRAPHY)
    assert _lines(blank, tmp_path) == [TYPOGRAPHY]


@pytest.mark.parametrize("rotate", [0, 90])
def test_a_neighbour_that_has_to_be_put_back_keeps_its_characters(blank, tmp_path, rotate):
    """Deleting a line clips the one it overlaps, which is then rewritten."""
    page = blank._doc[0]
    dashes = "A\x96B \x93q\x94 \x80"  # already on the page, in Windows' own codes
    step = (0, 3) if rotate == 0 else (3, 0)
    page.insert_text((200, 300), "delete me now", rotate=rotate)
    page.insert_text((200 + step[0], 300 + step[1]), dashes, rotate=rotate)
    target = next(s for s in blank.text_spans(0) if "delete" in s.text)
    blank.replace_text(0, target, "")
    assert _lines(blank, tmp_path) == ["A–B “q” €"]


def test_a_chosen_font_that_lacks_a_character_borrows_it(blank, tmp_path):
    font = r"C:\Windows\Fonts\impact.ttf"
    if not pymupdf.os.path.exists(font):
        pytest.skip("Impact is not installed")
    text = "Ab Ж → ok"
    blank.insert_runs(0, (72, 100), [StyledRun(text, TextStyle(fontfile=font))])
    assert _lines(blank, tmp_path) == [text]


def test_a_character_no_font_has_is_refused_before_anything_changes(blank):
    before = blank.snapshot()
    with pytest.raises(ValueError, match="can't be written"):
        blank.insert_text(0, (72, 100), "odd \U0001fbff here \U000f1234")
    assert blank._doc[0].get_text() == ""
    assert len(blank.snapshot()) == pytest.approx(len(before), abs=50)


def test_search_finds_macrons_after_saving(blank, tmp_path):
    blank.insert_text(0, (72, 100), "Whānau – trust")
    blank.save(tmp_path / "s.pdf")
    with PdfDocument.open(tmp_path / "s.pdf") as saved:
        assert "Whānau – trust" in saved.page_text(0).text.replace("\xa0", " ")


@pytest.mark.parametrize("font", ["arial", "times", "cour", "calibri", "segoeui"])
def test_an_embedded_font_reads_back_as_typed(blank, tmp_path, font):
    """A hyphen came back as a soft hyphen, so nothing could search for "C-Thru"."""
    path = Path(rf"C:\Windows\Fonts\{font}.ttf")
    if not path.exists():
        pytest.skip(f"{path} is not on this computer")
    text = "C-Thru (8 ft); 3·4 Tāmaki – “ok” µ Ω €5"
    blank.insert_text(0, (72, 100), text, style=TextStyle(fontfile=str(path)))
    blank.insert_text(0, (72, 130), "Second-line", style=TextStyle(fontfile=str(path)))
    blank.save(tmp_path / "out.pdf")
    with pymupdf.open(tmp_path / "out.pdf") as doc:
        assert doc[0].get_text().splitlines() == [text, "Second-line"]
        assert doc[0].search_for("C-Thru") and doc[0].search_for("Second-line")


def test_search_finds_a_hyphen_an_older_version_wrote(blank):
    page = blank._doc[0]
    page.insert_text((72, 100), "C-Thru box", fontname="F", fontfile=r"C:\Windows\Fonts\arial.ttf")
    assert "\xad" in page.get_text()
    assert len(blank.search("c-thru box")) == 1


def test_typing_after_making_a_signed_copy_is_not_garbled(blank, tmp_path):
    """Writing the copy renumbered the OPEN document, so text typed afterwards
    was written with another font's codes and images were lost track of."""
    from pdfcore import signing

    blank.insert_text(0, (72, 60), "typed first, then removed", style=TextStyle(code="cour"))
    blank.replace_text(0, blank.text_spans(0)[0], "")  # leaves unused objects to clear out
    blank.insert_text(0, (72, 100), "Māori")
    blank.insert_text(0, (72, 130), "plain – text")
    before = blank._doc.get_page_fonts(0)
    p12 = signing.generate_self_signed_p12(tmp_path / "c.p12", "Test", "pw")
    blank.save_signed(tmp_path / "signed.pdf", signing.load_pkcs12_signer(p12, "pw"))
    assert blank._doc.get_page_fonts(0) == before
    blank.insert_text(0, (72, 160), "Ōtaki")
    blank.insert_text(0, (72, 190), "after – signing")
    assert _lines(blank, tmp_path) == ["Māori", "plain – text", "Ōtaki", "after – signing"]


@pytest.mark.parametrize("text", [TYPOGRAPHY, MACRONS])
def test_editing_again_after_each_save(blank, tmp_path, text):
    blank.insert_text(0, (72, 100), text)
    for i in range(3):
        blank.save_in_place()
        para = blank.paragraph_at(0, 80, 97 + 20 * i)
        assert para.text.replace("\xa0", " ") == text
        blank.replace_paragraph(0, para, para.text, offset=(0, 20))
        assert _lines(blank, tmp_path) == [text]
