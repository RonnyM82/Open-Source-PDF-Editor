"""Which characters a standard (base-14) font can write, and what to use for the rest.

A base-14 font is written with Windows' own character set (cp1252), one byte per
character. It holds dashes, curly quotes, the bullet, the euro sign and so on,
but PyMuPDF only ever sends it characters below U+0100 and swaps every other one
for U+00B7 without a word: "A–B" became "A·B". So:

- a character that cp1252 has is sent as its cp1252 byte (:func:`win_ansi`) and
  the font stays non-embedded, which is what keeps edited text looking like the
  text around it;
- anything else (macrons, Greek, arrows) needs a real font file, embedded. The
  Windows twin of the standard font comes first (Arial for Helvetica), as that is
  what Windows shows for the standard font anyway.
"""

from __future__ import annotations

import os
import unicodedata
from functools import lru_cache

import pymupdf

# Standard fonts that hold text. Symbol and ZapfDingbats have their own codes.
_TWINS = {
    "helv": "arial.ttf",
    "hebo": "arialbd.ttf",
    "heit": "ariali.ttf",
    "hebi": "arialbi.ttf",
    "tiro": "times.ttf",
    "tibo": "timesbd.ttf",
    "tiit": "timesi.ttf",
    "tibi": "timesbi.ttf",
    "cour": "cour.ttf",
    "cobo": "courbd.ttf",
    "coit": "couri.ttf",
    "cobi": "courbi.ttf",
}
_WIDER = ("segoeui.ttf", "seguisym.ttf", "malgun.ttf", "msyh.ttc")


def is_text_font(code: str) -> bool:
    return code.lower() in _TWINS


def _byte(ch: str) -> int | None:
    if ord(ch) < 256:
        return ord(ch)
    try:
        return ch.encode("cp1252")[0]
    except UnicodeEncodeError:
        return None


def is_standard(text: str) -> bool:
    """Whether a standard font can write all of ``text``. Line breaks count as
    writable: the layout takes them out before anything is drawn."""
    return all(_byte(ch) is not None or ch in "\u2028\u2029" for ch in text)


def win_ansi(text: str) -> str:
    """``text`` as the codes a standard font expects. Only for standard text."""
    return "".join(chr(_byte(ch) or 0xB7) for ch in text)


def tidy(text: str) -> str:
    """Drop what has no shape of its own: exotic spaces become plain ones and
    invisible marks (zero-width spaces, direction marks) go."""
    out = []
    for ch in text:
        if _byte(ch) is None:
            kind = unicodedata.category(ch)
            if kind == "Zs":
                ch = " "
            elif kind == "Cf":
                continue
        out.append(ch)
    return "".join(out)


@lru_cache(maxsize=64)
def font(path: str) -> pymupdf.Font:
    return pymupdf.Font(fontfile=path)


@lru_cache(maxsize=16)
def _standard_font(code: str) -> pymupdf.Font:
    return pymupdf.Font(code)


def width(code: str, text: str, size: float) -> float:
    """Advance width of ``text`` in a base-14 font, at the widths a reader uses."""
    if not is_text_font(code) or all(ord(ch) < 256 for ch in text):
        return pymupdf.get_text_length(text, fontname=code, fontsize=size)
    plain = "".join(ch for ch in text if ord(ch) < 256)
    rest = [ch for ch in text if ord(ch) >= 256]
    total = pymupdf.get_text_length(plain, fontname=code, fontsize=size)
    return total + sum(_standard_font(code.lower()).glyph_advance(ord(c)) for c in rest) * size


def _candidates(code: str) -> list[str]:
    folder = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts")
    names = (_TWINS.get(code.lower(), "arial.ttf"), *_WIDER)
    return [path for name in names if os.path.exists(path := os.path.join(folder, name))]


def has_glyph(path: str, ch: str) -> bool:
    return ch.isspace() or bool(font(path).has_glyph(ord(ch)))


def split_by_font(text: str, code: str) -> list[tuple[str, str | None]]:
    """``(piece, font file)`` pairs that together write ``text``. A file of None
    means the standard font ``code`` itself.

    Text with even one non-standard character goes WHOLE into the twin font, so
    a line stays one piece for later edits. Raises ValueError for a character
    that no font here can draw.
    """
    if not is_text_font(code) or is_standard(text):
        return [(text, None)]
    files = _candidates(code)
    pieces: list[tuple[str, str]] = []
    for ch in text:
        previous = pieces[-1][1] if pieces else None
        path = previous if ch.isspace() and previous else None
        path = path or next((f for f in files if has_glyph(f, ch)), None)
        if path is None:
            raise ValueError(
                f"The character “{ch}” can't be written: no font on this computer has it."
            )
        if path == previous:
            pieces[-1] = (pieces[-1][0] + ch, path)
        else:
            pieces.append((ch, path))
    return pieces
