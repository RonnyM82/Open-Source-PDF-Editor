"""Older faults the hands-on script found before 0.12.4 went out (2026-12-26)."""

from __future__ import annotations

import pymupdf
import pytest

from pdfcore.document import PdfDocument
from pdfcore.textedit import (
    ListBlock,
    StyledRun,
    TextStyle,
    paragraph_blocks,
)

TERMS = ["Heading of the terms", "First term is here", "Second term is here", "Third and last term"]


def _open(tmp_path, raw) -> PdfDocument:
    raw.save(tmp_path / "in.pdf")
    raw.close()
    return PdfDocument.open(tmp_path / "in.pdf")


@pytest.fixture
def terms(tmp_path):
    raw = pymupdf.open()
    page = raw.new_page()
    for i, line in enumerate(TERMS):
        page.insert_text((72, 100 + 11 * i), line, fontsize=9)
    with _open(tmp_path, raw) as doc:
        yield doc


def test_a_comment_over_some_lines_does_not_split_them_off(terms):
    """The lines under a comment were left out of the block, and the ones on
    either side joined into one: deleting it removed text nobody had clicked."""
    before = terms.paragraphs(0)
    terms.add_comment(0, (74, 103, 150, 124), "a note", "Me")
    after = terms.paragraphs(0)
    assert [p.text for p in after] == [p.text for p in before]
    assert terms.paragraph_at(0, 80, 119).text == "\n".join(TERMS)
    assert [s.text for s in terms.text_spans(0)] == TERMS


def test_a_comments_own_words_are_still_not_editable(terms):
    terms.add_comment(0, (300, 300, 400, 320), "only a note", "Me")
    assert "only a note" not in "\n".join(p.text for p in terms.paragraphs(0))
    assert terms.paragraph_at(0, 310, 306) is None


@pytest.fixture
def tight_list(tmp_path):
    """Bullets set tight against their text, with a line of text right below."""
    raw = pymupdf.open()
    page = raw.new_page()
    long = "Payments by credit card incur a 2.5% surcharge on"
    for i, line in enumerate((f"• {long}", "• Quotation is valid for 30 days", "• Prices")):
        page.insert_text((72, 100 + 11 * i), line.replace("•", "\x95"), fontsize=9)
    page.insert_text((72, 100 + 11 * 3 + 2), "Something else directly underneath", fontsize=9)
    with _open(tmp_path, raw) as doc:
        yield doc


def _rebuild(doc: PdfDocument, para, texts: list[str]):
    blocks = [ListBlock("bullet", 0, "•") for _ in texts]
    runs = [StyledRun("\n".join(texts), TextStyle(size=9))]
    return doc.replace_paragraph_runs(0, para, runs, blocks=blocks)


def test_a_tightly_set_list_can_be_edited(tight_list):
    para = tight_list.paragraph_at(0, 90, 98)
    specs = paragraph_blocks(para)
    assert [s.kind for s in specs] == ["bullet"] * 3
    texts = ["Payments by credit card incur a 2.5% surcharge", "Quotation is valid", "Prices"]
    _rebuild(tight_list, para, texts)
    text = tight_list._doc[0].get_text()
    assert "Something else directly underneath" in text
    assert text.count("•") == 3


def test_committing_a_list_again_does_not_widen_it(tight_list):
    texts = ["Payments by credit card incur a 2.5% surcharge on", "Quotation is valid", "Prices"]
    widths = []
    for _ in range(4):
        para = tight_list.paragraph_at(0, 110, 98)
        _rebuild(tight_list, para, texts)
        widths.append(tight_list.paragraph_at(0, 110, 98).bbox[2])
    assert max(widths) - min(widths) < 0.6


def test_emptying_a_list_leaves_no_bullet_behind(tight_list):
    para = tight_list.paragraph_at(0, 90, 98)
    tight_list.replace_paragraph_runs(
        0, para, [StyledRun("", TextStyle(size=9))], blocks=[ListBlock("bullet", 0, "•")]
    )
    assert "•" not in tight_list._doc[0].get_text()
