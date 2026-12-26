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
import re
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


def _run(first: int, start: str, count: int) -> dict[int, str]:
    return {first + i: chr(ord(start) + i) for i in range(count)}


# The symbol fonts Word uses for bullets and tick boxes, by character code, with
# the everyday Unicode character that looks the same. Checked by drawing each
# pair side by side.
WINGDINGS = {
    **{0x21: "✏", 0x22: "✂", 0x23: "✁", 0x28: "☎", 0x29: "✆", 0x2A: "✉", 0x36: "⌛"},
    **{0x3E: "✇", 0x3F: "✍", 0x41: "✌", 0x45: "☜", 0x46: "☞", 0x47: "☝", 0x48: "☟"},
    **{0x4A: "☺", 0x4C: "☹", 0x4E: "☠", 0x51: "✈", 0x52: "☼", 0x54: "❄", 0x6C: "●"},
    **{0x6D: "❍", 0x6E: "■", 0x6F: "☐", 0x71: "❑", 0x72: "❒", 0x73: "◆", 0x74: "◆"},
    **{0x75: "◆", 0x76: "❖", 0x77: "◆", 0x78: "⌧", 0x80: "⓪", 0x8B: "⓿"},
    **_run(0x81, "①", 10),
    **_run(0x8C, "❶", 10),
    **{0x9E: "·", 0x9F: "•", 0xA0: "·", 0xA1: "○", 0xA2: "○", 0xA4: "◉", 0xA5: "◎"},
    **{0xA6: "○", 0xA7: "▪", 0xA8: "◻", 0xAA: "✦", 0xAB: "★", 0xAC: "✶", 0xD8: "➢"},
    **{0xDC: "➲", 0xDF: "←", 0xE0: "→", 0xE1: "↑", 0xE2: "↓", 0xE3: "↖", 0xE4: "↗"},
    **{0xE5: "↙", 0xE6: "↘", 0xE8: "➔", 0xEF: "⇦", 0xF0: "⇨", 0xF1: "⇧", 0xF2: "⇩"},
    **{0xFB: "✗", 0xFC: "✓", 0xFD: "☒", 0xFE: "☑"},
}
_WINGDINGS_2 = {
    **{0x4F: "✗", 0x50: "✓", 0x51: "☒", 0x52: "☑", 0x53: "☒", 0x54: "☒", 0x96: "•"},
    **{0x97: "●", 0x98: "●", 0x9E: "⊙", 0xA2: "■", 0xA3: "☐", 0xAE: "◆"},
}
_WEBDINGS = {
    **{0x33: "◄", 0x34: "►", 0x35: "▲", 0x36: "▼", 0x3D: "●", 0x61: "✓", 0x63: "☐"},
    **{0x67: "■", 0x6E: "●", 0x72: "✗"},
}
_WIDER = ("segoeui.ttf", "seguisym.ttf", "malgun.ttf", "msyh.ttc")


def is_text_font(code: str) -> bool:
    return code.lower() in _TWINS


def _symbol_table(font_name: str) -> dict[int, str] | None:
    name = font_name.lower().replace(" ", "")
    if "wingdings2" in name:
        return _WINGDINGS_2
    if "wingdings3" in name:
        return {}
    if "wingdings" in name:
        return WINGDINGS
    return _WEBDINGS if "webdings" in name else None


def readable(ch: str, font_name: str) -> str:
    """The character a reader sees where a symbol font drew ``ch``.

    A Wingdings square bullet reads back as U+F0A7, or as "§" when the file does
    not say what its codes mean. Either way it is a "▪" to anyone looking at the
    page, and only that can be found, recognised as a bullet and written again.
    A symbol with no everyday equivalent becomes its private code.
    """
    code = ord(ch)
    private = 0xF020 <= code <= 0xF0FF
    if not private and (code <= 0x20 or code > 0xFF):
        return ch
    table = _symbol_table(font_name)
    if table is None:
        return "•" if code == 0xF0B7 and "symbol" in font_name.lower() else ch
    return table.get(code & 0xFF) or chr(0xF000 | code & 0xFF)


def with_readable_symbols(raw: dict) -> dict:
    """Give a symbol font's characters the meaning they have on the page.
    ``raw`` is a "rawdict" extraction, changed in place and returned."""
    for block in raw["blocks"]:
        for line in block.get("lines", ()):
            for span in line["spans"]:
                for char in span["chars"]:
                    char["c"] = readable(char["c"], span["font"])
    return raw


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


@lru_cache(maxsize=16)
def _first_meanings(path: str) -> dict[int, int]:
    """Glyph number to the lowest character it stands for."""
    face, meanings = font(path), {}
    for code in sorted(face.valid_codepoints()):
        glyph = face.has_glyph(code)
        if glyph and code >= 0x20:
            meanings.setdefault(glyph, code)
    return meanings


_READABLE = b"% readable"


def keep_readable(page: pymupdf.Page, fontname: str, fontfile: str) -> None:
    """Make text just written in an embedded font read back as it was typed.

    One glyph often stands for several characters. MuPDF writes down the last of
    them, so "-" came back as a soft hyphen, a space as a no-break space and ";"
    as the Greek question mark, and no search in any program found "C-Thru". This
    rewrites the font's table with the first of them.
    """
    doc = page.parent
    for row in page.get_fonts():
        if row[4] != fontname or row[2] != "Type0":
            continue
        kind, value = doc.xref_get_key(row[0], "ToUnicode")
        if kind != "xref":
            return
        xref = int(value.split()[0])
        table = doc.xref_stream(xref)
        if table.endswith(_READABLE):
            return
        meanings: dict[int, bytes] = {}
        for section, body in re.findall(rb"beginbf(range|char)(.*?)endbf", table, re.DOTALL):
            for line in body.split(b"\n"):
                codes = re.findall(rb"<([0-9a-fA-F]+)>", line)
                if section == b"range" and len(codes) == 3:
                    first, last, start = (int(c, 16) for c in codes)
                    for i in range(last - first + 1):
                        meanings[first + i] = b"%04x" % (start + i)
                elif section == b"char" and len(codes) == 2:
                    meanings[int(codes[0], 16)] = codes[1]
        for glyph, code in _first_meanings(fontfile).items():
            if glyph in meanings and code <= 0xFFFF:
                meanings[glyph] = b"%04x" % code
        rows = [b"<%04x> <%s>" % item for item in sorted(meanings.items())]
        head = table[: re.search(rb"\d+ beginbf", table).start()]
        blocks = [
            b"%d beginbfchar\n%s\nendbfchar\n" % (len(part), b"\n".join(part))
            for part in (rows[i : i + 100] for i in range(0, len(rows), 100))
        ]
        tail = table[table.rindex(b"endcmap") :]
        doc.update_stream(xref, head + b"".join(blocks) + tail.rstrip() + b"\n" + _READABLE)
        return


def _everyday(ch: str) -> str:
    if not "\uf020" <= ch <= "\uf0ff":
        return ch
    return WINGDINGS.get(ord(ch) & 0xFF, "•")


def _low_byte(ch: str) -> str:
    return chr(ord(ch) & 0xFF) if "\uf020" <= ch <= "\uf0ff" else ch


def split_by_font(text: str, code: str) -> list[tuple[str, str | None]]:
    """``(piece, font file)`` pairs that together write ``text``. A file of None
    means the standard font ``code`` itself.

    Text with even one non-standard character goes WHOLE into the twin font, so
    a line stays one piece for later edits. A symbol font's private code becomes
    the character it stands for, or a plain bullet. Raises ValueError for a
    character that no font here can draw.
    """
    if any("\uf020" <= ch <= "\uf0ff" for ch in text):
        plain = _everyday if is_text_font(code) else _low_byte  # Symbol has its own codes
        text = "".join(plain(ch) for ch in text)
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
