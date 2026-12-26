"""Apply redactions without MuPDF 2.x's content-filter faults.

``Page.apply_redactions`` re-writes the WHOLE page through MuPDF's content
filter. In PyMuPDF 2.0-2.3 that filter gets three things wrong, each verified
through this app's own delete path (docs/form-filling-plan.md, "What F3 did"):

1. ``TD`` sets the leading, but the filter forgets it when the next line is
   shown with ``'`` or ``"``. Every such line lands on top of the one before,
   and a deleted line is missed by its band, so it STAYS in the file.
2. Line width, caps, joins and dashes used only by stroked TEXT are dropped
   (upstream #5228). Word writes synthetic bold as thin-stroked text, so
   deleting anything made every such run on the page about 3x heavier.
3. When only part of a shown string is removed, the rest slides back by the
   first removed character's width (upstream #5201). That doubled embedded
   text beside an edit, because the bystander repair no longer recognised it.

:func:`apply` first restates those operators in an equivalent form the filter
handles, and only on a page that uses them. The rewrite must leave the page
drawing exactly the same; if it does not, it is thrown away. EVERY redaction in
pdfcore goes through here. Drop a rewrite once upstream fixes its fault (the
tests in tests/test_redaction.py say which is which).

A page that cannot be read, or whose rewrite is thrown away, is redacted
without the workaround. So every text removal is also CHECKED:
:class:`RemovalCheck` compares the page's own text before and after, and raises
:class:`TextNotRemoved` when any removed text is still there.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence

import pymupdf
from pymupdf import mupdf

from pdfcore import glyphs

_Operations = list[tuple[list[bytes], bytes]]

_WS = b"\x00\t\n\x0c\r "
_TOKEN = re.compile(
    rb"%[^\r\n]*"  # comment
    rb"|<<|>>|[\[\]{}]"
    rb"|<[0-9A-Fa-f\x00\t\n\x0c\r ]*>"  # hex string
    rb"|/[^\x00\t\n\x0c\r ()<>\[\]{}/%]*"  # name
    rb"|[^\x00\t\n\x0c\r ()<>\[\]{}/%]+"  # number or operator
)
# A run of plain drawing operations, passed on as it stands. Drawings can hold
# hundreds of thousands, and none of them needs a rewrite.
_DRAWING_RUN = re.compile(
    rb"(?:(?:[-+0-9.]++[\x00\t\n\x0c\r ]++)*+"
    rb"(?:re|cm|rg|RG|[mlcvyhnFSsgGkKi]|[fBbW]\*?)(?=[\x00\t\n\x0c\r ])"
    rb"[\x00\t\n\x0c\r ]*+)++"
)
_NUMBER = re.compile(rb"[+-]*[0-9.][0-9.+-]*\Z")
_INLINE_IMAGE_END = re.compile(rb"[\x00\t\n\x0c\r ]EI(?=[\x00\t\n\x0c\r ]|\Z)")
_ESCAPES = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}
_ESCAPE = re.compile(rb"\\([0-7]{1,3}|\r\n|[\s\S])|\r\n?")

# Stroke-state operator -> its ExtGState key. MuPDF's filter keeps ``gs``.
_STROKE_STATE = {b"w": "LW", b"J": "LC", b"j": "LJ", b"M": "ML", b"d": "D"}
_STROKING_MODES = (b"1", b"2", b"5", b"6")
_GS_PREFIX = "PEdStroke"


def apply(page: pymupdf.Page, *, images: int, graphics: int, text: int) -> None:
    """``page.apply_redactions`` with the filter faults worked around."""
    _restate_content(page, split_strings=text != pymupdf.PDF_REDACT_TEXT_NONE)
    page.apply_redactions(images=images, graphics=graphics, text=text)


# --- is it really gone? ------------------------------------------------------

# How far a glyph may shift in a rewrite and still be the same glyph (points).
_SAME_PLACE = 0.5
# Like the app's own text extraction, but keeping text that is off the page:
# a leftover pushed out of view is still in the file.
_CHECK_FLAGS = pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_MEDIABOX_CLIP


class TextNotRemoved(ValueError):
    """Removed text is still on the page. The page HAS been altered by then:
    the caller must restore it (the app's undo command does)."""

    def __init__(self) -> None:
        super().__init__(
            "This text couldn't be fully removed from the page without leaving some "
            "of it behind or disturbing the text around it, so nothing was changed."
        )


def _content_spans(page: pymupdf.Page) -> list[dict]:
    """Spans drawn by the page's own content; comments and form fields are not
    part of it, and no redaction can remove text from them."""
    # Unbounded, or the extraction leaves out what is off the page.
    text_page = mupdf.FzStextPage(mupdf.FzRect(mupdf.FzRect.Fixed_INFINITE))
    options = mupdf.FzStextOptions()
    options.flags = _CHECK_FLAGS
    device = mupdf.fz_new_stext_device(text_page, options)
    native = page.this
    if not isinstance(native, mupdf.FzPage):
        native = native.super()
    mupdf.fz_run_page_contents(native, device, mupdf.FzMatrix(), mupdf.FzCookie())
    mupdf.fz_close_device(device)
    raw = glyphs.with_readable_symbols(pymupdf.TextPage(text_page).extractRAWDICT())
    return [s for block in raw["blocks"] for line in block.get("lines", ()) for s in line["spans"]]


def _places(spans: Iterable[dict]) -> dict[str, list[tuple[float, float]]]:
    """Where each visible character is drawn."""
    places: dict[str, list[tuple[float, float]]] = {}
    for span in spans:
        for char in span["chars"]:
            if char["c"].strip():
                places.setdefault(char["c"], []).append(tuple(char["origin"]))
    return places


class RemovalCheck:
    """Counts the page's characters around ONE text redaction.

    Create it before the redaction, and call :meth:`verify` right after, before
    anything is put back. Every character may then be there at most as often as
    before, less the removed ones and less the bystanders the redaction took
    with them. Counting is what allows for the same words elsewhere, and it
    also finds text that stayed in the file but moved.
    """

    def __init__(
        self,
        page: pymupdf.Page,
        removed: Sequence[tuple[str, tuple[float, float, float, float]]],
        bystanders: Iterable[tuple[str, tuple[float, float]]],
    ) -> None:
        """``removed``: (text, bbox) of each removed span. ``bystanders``:
        (character, origin) of other glyphs the redaction may take."""
        spans = _content_spans(page)
        self._before = _places(spans)
        self._bystanders = list(bystanders)
        found = Counter(
            char["c"]
            for span in spans
            if any(
                all(abs(a - b) <= 0.6 for a, b in zip(span["bbox"], bbox, strict=True))
                for _, bbox in removed
            )
            for char in span["chars"]
        )
        # The larger of the two: text drawn twice in one place is found twice,
        # and a form field's value is not found at all.
        self._removed = found | Counter("".join(text for text, _ in removed))

    def verify(self, page: pymupdf.Page) -> None:
        """Raise :class:`TextNotRemoved` if any removed text is still there."""
        after = _places(_content_spans(page))

        def is_at(places: dict, char: str, origin: tuple[float, float]) -> bool:
            return any(
                abs(x - origin[0]) <= _SAME_PLACE and abs(y - origin[1]) <= _SAME_PLACE
                for x, y in places.get(char, ())
            )

        # A comment's or form field's letters were never in the content.
        taken = Counter(
            char
            for char, origin in self._bystanders
            if is_at(self._before, char, origin) and not is_at(after, char, origin)
        )
        for char in after.keys() | {c for c in self._removed if c.strip()}:
            allowed = len(self._before.get(char, ())) - self._removed[char] - taken[char]
            if len(after.get(char, ())) > allowed:
                raise TextNotRemoved


# --- content stream tokens ---------------------------------------------------


def _string_end(data: bytes, start: int) -> int:
    """Index just past the literal string opening at ``start``."""
    depth, i = 0, start
    while i < len(data):
        c = data[i]
        if c == 0x5C:  # backslash: the next byte is escaped
            i += 2
            continue
        if c == 0x28:
            depth += 1
        elif c == 0x29:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError("unterminated string")


def _operations(data: bytes) -> Iterator[tuple[list[bytes], bytes]]:
    """Yield ``(operands, operator)``; arrays and dictionaries come as their
    separate tokens. An inline image is one operation with its bytes verbatim."""
    pos, operands = 0, []
    while pos < len(data):
        if data[pos] in _WS:
            pos += 1
            continue
        if data[pos] == 0x28:
            end = _string_end(data, pos)
            operands.append(data[pos:end])
            pos = end
            continue
        if not operands and (run := _DRAWING_RUN.match(data, pos)):
            yield [], run.group()
            pos = run.end()
            continue
        match = _TOKEN.match(data, pos)
        if match is None:
            raise ValueError("unreadable content stream")
        token, pos = match.group(), match.end()
        if token.startswith(b"%"):
            continue
        if token == b"BI":
            end = _INLINE_IMAGE_END.search(data, pos)
            if end is None:
                raise ValueError("unterminated inline image")
            yield operands, b"BI" + data[pos : end.end()]
            operands, pos = [], end.end()
        elif (
            token[:1] in b"/<>[]{}" or _NUMBER.match(token) or token in (b"true", b"false", b"null")
        ):
            operands.append(token)
        else:
            yield operands, token
            operands = []
    if operands:
        raise ValueError("operands without an operator")


def _string_bytes(token: bytes) -> bytes:
    if token.startswith(b"<"):
        digits = bytes(c for c in token[1:-1] if c not in _WS)
        return bytes.fromhex((digits + b"0" * (len(digits) % 2)).decode("ascii"))

    def unescape(match: re.Match[bytes]) -> bytes:
        body = match.group(1)
        if body is None:
            return b"\n"
        if body[:1].isdigit() and body[:1] < b"8":
            return bytes([int(body, 8) & 255])
        if body in (b"\r\n", b"\r", b"\n"):
            return b""
        return _ESCAPES.get(body, body)

    return _ESCAPE.sub(unescape, token[1:-1])


# --- the rewrite -------------------------------------------------------------


def _pdf_document(doc: pymupdf.Document) -> mupdf.PdfDocument:
    native = doc.this
    if isinstance(native, mupdf.PdfDocument):
        return native
    return mupdf.pdf_document_from_fz_document(native)


def _pdf_page(page: pymupdf.Page) -> mupdf.PdfPage:
    native = page.this
    return native if isinstance(native, mupdf.PdfPage) else mupdf.pdf_page_from_fz_page(native)


class _Resources:
    """The resource dictionary a content stream looks its names up in.

    Edited IN PLACE through MuPDF. ``doc.xref_set_key`` on a page swaps its
    object for a copy, which leaves the open Page's links out of step (the
    link guard then failed with an IndexError on a real form).
    """

    def __init__(self, doc: pymupdf.Document, obj: mupdf.PdfObj):
        self._doc = doc
        self._obj = obj
        self._code_width: dict[bytes, int | None] = {}

    def _font_name(self, font: str, key: str) -> str:
        entry = self._obj.pdf_dict_gets("Font").pdf_dict_gets(font).pdf_dict_gets(key)
        return entry.pdf_to_name() if entry.pdf_is_name() else ""

    def code_width(self, font: bytes) -> int | None:
        """Bytes per character code, or None when it is not certain."""
        if font not in self._code_width:
            name = font.decode("latin-1")
            subtype = self._font_name(name, "Subtype")
            if subtype == "Type0":
                encoding = self._font_name(name, "Encoding")
                width = 2 if encoding in ("Identity-H", "Identity-V") else None
            else:
                width = 1 if subtype in ("Type1", "TrueType", "MMType1", "Type3") else None
            self._code_width[font] = width
        return self._code_width[font]

    def stroke_state(self, key: str, value: bytes) -> bytes:
        """Name of an ExtGState that sets just ``key``; reused by value."""
        text = b" ".join(value.split()).decode("latin-1")
        slug = re.sub(r"[^0-9A-Za-z]", lambda m: f"_{ord(m.group()):x}", text)
        name = f"{_GS_PREFIX}{key}{slug}"
        states = self._obj.pdf_dict_gets("ExtGState")
        if not states.pdf_is_dict():
            states = self._obj.pdf_dict_puts_dict("ExtGState", 1)
        if not states.pdf_dict_gets(name).m_internal:
            xref = self._doc.get_new_xref()
            self._doc.update_object(xref, f"<</{key} {text}>>")
            states.pdf_dict_puts(name, mupdf.pdf_new_indirect(_pdf_document(self._doc), xref, 0))
        return b"/" + name.encode("ascii")


def _split_string(token: bytes, width: int) -> bytes:
    raw = _string_bytes(token)
    return b"".join(
        b"<" + raw[i : i + width].hex().encode() + b">" for i in range(0, len(raw), width)
    )


def _rewrite(
    operations: _Operations, resources: _Resources, *, split: bool, strokes: bool
) -> bytes:
    out: list[bytes] = []
    font: bytes | None = None
    saved: list[bytes | None] = []

    def shown(operands: list[bytes]) -> bytes:
        """``operands`` (one string, or a TJ array) as a show operation."""
        width = resources.code_width(font) if split and font is not None else None
        if width is None:
            if operands[0] == b"[":
                return b" ".join(operands) + b" TJ"
            return operands[-1] + b" Tj"
        parts = [
            _split_string(t, width) if t[:1] in (b"(", b"<") else t
            for t in operands
            if t not in (b"[", b"]")
        ]
        return b"[" + b" ".join(parts) + b"] TJ"

    for operands, op in operations:
        if op == b"q":
            saved.append(font)
        elif op == b"Q" and saved:
            font = saved.pop()
        elif op == b"Tf" and len(operands) == 2:
            font = operands[0][1:]
        if op in (b"Tj", b"TJ") and operands:
            out.append(shown(operands))
        elif op == b"'" and len(operands) == 1:
            out.append(b"T* " + shown(operands))
        elif op == b'"' and len(operands) == 3:
            spacing = operands[0] + b" Tw " + operands[1] + b" Tc T* "
            out.append(spacing + shown(operands[2:]))
        elif strokes and op in _STROKE_STATE and operands:
            value = b" ".join(operands)
            state = resources.stroke_state(
                _STROKE_STATE[op], b"[" + value + b"]" if op == b"d" else value
            )
            out.append(value + b" " + op + b" " + state + b" gs")
        elif op == b"gs" and out and out[-1].endswith(b" ".join(operands) + b" gs"):
            continue  # ours already, from an earlier pass
        else:
            out.append(b" ".join([*operands, op]))
    return b"\n".join(out)


def _needs(operations: _Operations) -> tuple[bool, bool]:
    """(uses ' or ", strokes text) for one content stream."""
    quotes = strokes = False
    for operands, op in operations:
        quotes = quotes or op in (b"'", b'"')
        strokes = strokes or (op == b"Tr" and operands[-1:] and operands[-1] in _STROKING_MODES)
    return quotes, bool(strokes)


def _drawn(page: pymupdf.Page) -> tuple:
    """Everything the page draws, in order: the rewrite must not change it."""

    def rounded(values) -> tuple:
        return tuple(round(v, 2) for v in values)

    glyphs = [
        (
            span["type"],
            span["font"],
            span["color"],
            span["opacity"],
            round(span["linewidth"] or 0.0, 3),
            [(c[0], c[1], rounded(c[2])) for c in span["chars"]],
        )
        for span in page.get_texttrace()
    ]
    # Runs may be cut differently, so compare glyph by glyph.
    flat = sorted((*head, *char) for *head, chars in glyphs for char in chars)
    marks = [(kind, rounded(box)) for kind, box in page.get_bboxlog() if "text" not in kind]
    return flat, marks


def _restate_content(page: pymupdf.Page, *, split_strings: bool) -> None:
    doc = page.parent
    pdf = _pdf_document(doc)
    page_obj = _pdf_page(page).obj()
    page_resources = page_obj.pdf_dict_get_inheritable(mupdf.pdf_new_name("Resources"))
    if not page_resources.pdf_is_dict():
        return
    # Key 0 is the page itself, the rest are the form XObjects it draws.
    streams = {0: page.read_contents()}
    for row in page.get_xobjects():
        streams[row[0]] = doc.xref_stream(row[0]) or b""
    try:
        parsed = {xref: list(_operations(data)) for xref, data in streams.items()}
        needs = [_needs(operations) for operations in parsed.values()]
        quotes, strokes = any(q for q, _ in needs), any(s for _, s in needs)
        if not (quotes or strokes or split_strings):
            return
        before = _drawn(page)
        rewritten = {}
        for xref, operations in parsed.items():
            own = mupdf.pdf_load_object(pdf, xref).pdf_dict_gets("Resources") if xref else None
            resources = _Resources(doc, own if own and own.pdf_is_dict() else page_resources)
            rewritten[xref] = _rewrite(operations, resources, split=split_strings, strokes=strokes)
    except ValueError:
        return  # not cleanly readable: leave the page to MuPDF as it is

    contents_key = mupdf.pdf_new_name("Contents")
    contents = page_obj.pdf_dict_get(contents_key)
    # A new stream object, because pages can share theirs.
    page_xref = doc.get_new_xref()
    doc.update_object(page_xref, "<<>>")
    for xref, data in rewritten.items():
        # Uncompressed: the filter is about to write it all again.
        doc.update_stream(xref or page_xref, data, compress=0)
    page_obj.pdf_dict_put(contents_key, mupdf.pdf_new_indirect(pdf, page_xref, 0))
    if _drawn(page) != before:
        for xref, data in streams.items():
            if xref:
                doc.update_stream(xref, data)
        page_obj.pdf_dict_put(contents_key, contents)
