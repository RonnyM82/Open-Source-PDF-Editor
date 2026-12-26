"""Text-span extraction and base-14 font mapping (Phase 2).

Pure PyMuPDF; no Qt. All coordinates are UNROTATED page points (top-left
origin, y down): ``get_text``, ``add_redact_annot`` and ``insert_text`` all
speak this space, so page rotation never crosses the engine boundary — the UI's
coordinate seam (pdfapp/page_coords.py) owns rotation.

Font rule (see CLAUDE.md): spans whose font is a standard non-embedded family
map to a PyMuPDF base-14 code so replacement text can be reinserted
NON-EMBEDDED — every viewer then substitutes old and new text identically.
Embedded fonts are never reproduced; they are flagged (``embedded=True``,
``base14=None``) for the UI's best-effort branch.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import pymupdf

from pdfcore import glyphs, redaction
from pdfcore.lists import (
    ListMarker,
    is_bullet_only,
    leading_marker,
    marker_fontfile,
    marker_text,
    ordinal_at_level,
    split_leading_marker,
)

# get_text("dict") span flag bits. Verified empirically (flags-probe test and
# the real quote sample: Helvetica-Bold spans report flags=16).
FLAG_SUPERSCRIPT = 1
FLAG_ITALIC = 2
FLAG_SERIFED = 4
FLAG_MONOSPACED = 8
FLAG_BOLD = 16

# Subset-tagged fonts look like "ABCDEF+RealName". The tag only ever appears on
# embedded subset fonts — but only in get_page_fonts basefont entries; span
# font names from get_text("dict") come back ALREADY STRIPPED in 1.28.0, so
# per-span stripping is defensive only and the embedded lookup must resolve
# same-name collisions conservatively (see _embedded_font_map).
_SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")

# family -> (regular, bold, italic, bold-italic) base-14 codes.
_BASE14_CODES = {
    "helv": ("helv", "hebo", "heit", "hebi"),
    "tiro": ("tiro", "tibo", "tiit", "tibi"),
    "cour": ("cour", "cobo", "coit", "cobi"),
}


@dataclass(frozen=True)
class TextSpan:
    """One extracted text span, in unrotated page coordinates.

    - ``bbox``: ``(x0, y0, x1, y1)`` in PDF points.
    - ``origin``: baseline origin of the first glyph (the ``insert_text`` point).
    - ``font``: reported font name with any subset prefix stripped.
    - ``base14``: mapped base-14 code (``"helv"``/``"hebo"``/...), or ``None``
      when the font is embedded or has no standard-family match.
    - ``color``: sRGB int (0xRRGGBB) exactly as reported by ``get_text``.
    """

    page_index: int
    text: str
    bbox: tuple[float, float, float, float]
    origin: tuple[float, float]
    font: str
    base14: str | None
    size: float
    color: int
    flags: int
    embedded: bool
    # Quarter-turn text rotation from the line's ``dir`` (CAD dimension
    # labels run bottom-up = 90). None = an arbitrary angle we refuse to
    # edit (redact band + reinsertion only support quarter turns).
    rotation: int | None = 0
    # Drawn text rules detected from the page's line-art (underline below the
    # baseline, strikethrough across it — PDF has no font bit for either).
    # Detected geometrically at extraction so re-editing ruled text shows and
    # keeps the rule; see _stroke_on_span / _span_rule_segments. ``underline``/
    # ``strike`` are the coarse "any part ruled" summary; ``rule_segments`` is
    # the PER-RUN breakdown — ``((text, underline, strike), ...)`` covering the
    # whole span in order — so a line ruled on only some words re-opens with
    # exactly those words ruled (a single tuple when uniform).
    underline: bool = False
    strike: bool = False
    rule_segments: tuple[tuple[str, bool, bool], ...] = ()


# Super/subscript have no font variants in PDF: rendered as a size scale plus
# a baseline shift, the way PDF producers themselves do it.
SCRIPT_NORMAL = 0
SCRIPT_SUPER = 1
SCRIPT_SUB = 2
_SCRIPT_SCALE = 0.58
_SUPER_RISE = 0.35  # of the base size, upward
_SUB_DROP = 0.15  # of the base size, downward

# Strikethrough, like underline, has no font variant in PDF: it is a drawn
# vector line ACROSS the text, sitting this fraction of the size ABOVE the
# baseline (roughly the middle of the x-height). Shared by the layout
# (_insert_line) and the stroke-cleanup pass (_remove_member_rules) so the
# rule we draw and the rule we later remove agree.
_STRIKE_RATIO = 0.30


@dataclass(frozen=True)
class TextStyle:
    """An EXPLICIT style for inserted or replacement text (the style toolbar).

    ``fontfile`` set means a deliberate system-font choice — embedded as a
    subset (unlike automatic matching of existing text, which never embeds;
    an explicit choice can only be honoured by embedding). ``code`` is the
    base-14 fallback used when ``fontfile`` is None. ``underline`` draws a
    vector line under each inserted line, ``strike`` one across it (PDF has
    no underline/strikethrough fonts — both are drawn rules).

    ``embed_name`` is an INTENT to reuse the DOCUMENT's own embedded font (by
    its subset-stripped basefont name, e.g. ``"Aptos,Bold"``) so a Word/browser
    export edits with pixel-faithful metrics instead of a helv substitute
    (which measures wider and manufactured spurious wrap lines — the E9.4
    "grows into occupied space" refusal on unchanged text). Resolved and
    coverage-checked by the layout ops (:func:`_resolve_embed_runs`): a
    character the subset lacks falls back to ``code``. ``embed_name`` never
    survives that resolution — the ops rewrite each run to a concrete
    ``fontfile``/``code`` before layout, so nothing downstream reads it.
    """

    code: str = "helv"
    fontfile: str | None = None
    size: float = 11.0
    color: int = 0x000000
    underline: bool = False
    strike: bool = False
    script: int = SCRIPT_NORMAL
    embed_name: str | None = None


def _effective_size(style: TextStyle) -> float:
    return style.size * _SCRIPT_SCALE if style.script != SCRIPT_NORMAL else style.size


def _baseline_shift(style: TextStyle) -> float:
    if style.script == SCRIPT_SUPER:
        return -style.size * _SUPER_RISE
    if style.script == SCRIPT_SUB:
        return style.size * _SUB_DROP
    return 0.0


def _font_kwargs(style: TextStyle) -> dict:
    """insert_text/insert_textbox font arguments for a style.

    The alias embeds a hash of the file PATH: same-stem files from different
    directories must not collide (a colliding alias silently reuses the
    first-registered font on the page — review finding).
    """
    if style.fontfile is None:
        return {"fontname": style.code}
    stem = re.sub(r"[^A-Za-z0-9]", "", Path(style.fontfile).stem) or "font"
    digest = hashlib.md5(str(Path(style.fontfile).resolve()).encode()).hexdigest()[:6]
    return {"fontname": f"sty{stem[:12]}{digest}", "fontfile": style.fontfile}


def _style_label(style: TextStyle) -> str:
    return Path(style.fontfile).stem if style.fontfile else style.code


def _style_text_width(style: TextStyle, text: str) -> float:
    size = _effective_size(style)
    if style.fontfile is None:
        return glyphs.width(style.code, text, size)
    return pymupdf.Font(fontfile=style.fontfile).text_length(text, fontsize=size)


@dataclass(frozen=True)
class StyledRun:
    """A stretch of text in ONE style (E9 — selection-level styling).

    Rich text = a sequence of runs; ``\\n`` inside a run's text is a hard
    line break. The engine lays runs out itself (word wrap, per-run baseline
    shift/underline/strike) — widths measured with the same font resolution the
    inserts use, and baselines placed explicitly, so none of the
    ``insert_textbox`` page-state metric problems apply.
    """

    text: str
    style: TextStyle


@dataclass(frozen=True)
class _Fragment:
    """One laid-out piece of a visual line: text at an x-offset."""

    text: str
    style: TextStyle
    x: float
    width: float


_TOKEN_RE = re.compile(r"\S+|[^\S\n]+")

# Everything that means "start a new line" in run text. U+2028 LINE SEPARATOR
# and U+2029 PARAGRAPH SEPARATOR are what a Qt editor's Shift+Enter — and some
# pastes — produce; untranslated they stay INSIDE a token, so the whole logical
# line lays out as one overlong run that runs off the box (caught in review:
# a two-line list item came out as one 283 pt line).
_LINE_SEPARATORS = ("\r\n", "\r", " ", " ")


def _layout_runs(runs: list[StyledRun], wrap_width: float | None) -> list[list[_Fragment]]:
    """Break runs into visual lines of fragments (greedy word wrap).

    ``wrap_width`` None = hard ``\\n`` breaks only. A single word wider than
    the wrap width is placed anyway (overflows honestly — never force-broken
    mid-word). Trailing spaces are dropped from each visual line; adjacent
    same-style fragments are merged (continuous underlines, fewer inserts).
    """
    # Logical lines: sequences of (token, is_space, style) split on hard \n.
    logical: list[list[tuple[str, bool, TextStyle]]] = [[]]
    for run in runs:
        text = run.text
        for separator in _LINE_SEPARATORS:
            text = text.replace(separator, "\n")
        parts = text.split("\n")
        for i, part in enumerate(parts):
            if i > 0:
                logical.append([])
            for match in _TOKEN_RE.finditer(part):
                token = match.group(0)
                logical[-1].append((token, token.isspace(), run.style))

    lines: list[list[_Fragment]] = []
    for tokens in logical:
        current: list[_Fragment] = []
        x = 0.0
        for token, is_space, style in tokens:
            width = _style_text_width(style, token)
            if wrap_width is not None and not is_space and current and x + width > wrap_width:
                lines.append(_finish_line(current))
                current, x = [], 0.0
            if is_space and not current:
                continue  # drop leading spaces on a wrapped line
            current.append(_Fragment(token, style, x, width))
            x += width
        lines.append(_finish_line(current))
    return lines


@dataclass(frozen=True)
class ListBlock:
    """Per-block list formatting for the runs ops (list v2).

    The runs of an op are split into logical BLOCKS on hard ``"\\n"`` breaks
    (U+2028/U+2029 stay line breaks WITHIN a block — Qt's Shift+Enter). A
    ``blocks`` sequence runs parallel to those splits: entry N formats block
    N. ``None`` in a slot (or ``kind=None``) means a plain block.

    - ``kind``: ``"bullet"`` | ``"number"`` | ``None``.
    - ``level``: 0-based indent level; each level steps the whole block
      right by ``LIST_INDENT_STEP``.
    - ``marker``: the literal marker text ("•", "3.", "b."). The CALLER
      computes it (the editor's live numbering owns ordinals); empty with a
      list ``kind`` means "generate from kind/level" with ordinal 1.
    - ``marker_style``: the marker's font/size/colour. ``None`` derives from
      the block's first styled run, with bullets upgraded to the resolved
      marker font (``lists.marker_fontfile``) so a real • lands on the page
      instead of helv's middot.
    """

    kind: str | None
    level: int = 0
    marker: str = ""
    marker_style: TextStyle | None = None


# The gap kept between a marker wider than the hang gutter and its body text.
_MARKER_GAP = 4.0


def _split_block_runs(runs: list[StyledRun]) -> list[list[StyledRun]]:
    """Split runs into per-block run lists on hard ``"\\n"`` breaks ONLY.

    ``\\r\\n``/``\\r`` normalise to ``\\n``; U+2028/U+2029 pass through so
    they stay line breaks WITHIN a block for :func:`_layout_runs`.
    """
    blocks: list[list[StyledRun]] = [[]]
    for run in runs:
        text = run.text.replace("\r\n", "\n").replace("\r", "\n")
        parts = text.split("\n")
        for i, part in enumerate(parts):
            if i:
                blocks.append([])
            if part:
                blocks[-1].append(StyledRun(part, run.style))
    return blocks


def _block_marker_style(spec: ListBlock, group: list[StyledRun]) -> TextStyle:
    """The style a block's marker is drawn with (see :class:`ListBlock`).

    EVERY marker uses the resolved marker font (Arial), not just bullets.
    Bullets need it for the glyphs (helv draws U+2022 as a middot and has no
    ◦/▪ at all). Numbers need it for DETECTION: a helv "1." marker merges
    with a helv body into ONE extracted span, and a merged single item reads
    as prose — so clearing or re-formatting it would then do nothing, which
    is the exact "zero effect" failure this redesign kills. A different-font
    marker stays its own span, the separate-marker geometry always detects,
    and Arial digits next to helv body text are metrically near-identical
    anyway. Never the BODY's embedded font: a Word subset may lack digits.
    """
    if spec.marker_style is not None:
        return spec.marker_style
    base = next((r.style for r in group if r.text.strip()), TextStyle())
    fontfile = marker_fontfile()
    if fontfile is not None:
        if any(not glyphs.has_glyph(fontfile, ch) for ch in spec.marker):  # ➢ and ❖
            fontfile = glyphs.split_by_font(spec.marker, "helv")[0][1]
        return TextStyle(fontfile=fontfile, size=base.size, color=base.color)
    return TextStyle(code=base.code, size=base.size, color=base.color)


def _marker_gutter(style: TextStyle, kind: str, level: int, marker: str) -> float:
    """A list block's left gutter: its level indent plus the hanging indent
    its marker needs (the layout's own rule, shared so the width logic and
    the layout agree)."""
    text = (marker or marker_text(kind, level, 1)) + " "
    hang = max(_LIST_HANG, _style_text_width(style, text) + _MARKER_GAP)
    return level * LIST_INDENT_STEP + hang


def _blocks_gutter(runs: list[StyledRun], blocks: Sequence[ListBlock | None]) -> float:
    """The deepest gutter the given blocks will lay out with."""
    gutter = 0.0
    for spec, group in zip(blocks, _split_block_runs(runs), strict=False):
        if spec is None or spec.kind is None:
            continue
        style = _block_marker_style(spec, group)
        gutter = max(gutter, _marker_gutter(style, spec.kind, spec.level, spec.marker))
    return gutter


def _specs_gutter(specs: Sequence[BlockSpec]) -> float:
    """The deepest gutter a paragraph's EXISTING list blocks occupy — the
    old half of the widen-by-the-difference rule. Measured from where the text
    really starts: assuming our own hang made every tightly set list (a bullet
    and one space) look wide enough already, so its longest line wrapped and
    the edit was refused (2026-12-26)."""
    gutter = 0.0
    for spec in specs:
        if spec.kind is None:
            continue
        first = [s for s in spec.lines[0] if s.text.strip()]
        if spec.marker_span is not None:
            left = spec.marker_span.bbox[0]
            starts = [s.bbox[0] for s in first if s.bbox[0] > left + 0.1]
            hang = min(starts) - left if starts else 0.0
        else:
            span = first[0]
            lead, body = span.text[: spec.marker_chars], span.text[spec.marker_chars :]
            hang = span.bbox[2] - span.bbox[0]
            if body.strip():
                style = TextStyle(size=span.size)
                whole = _style_text_width(style, lead + body)
                hang *= _style_text_width(style, lead) / whole if whole else 0.0
        gutter = max(gutter, spec.level * LIST_INDENT_STEP + hang)
    return gutter


def _list_offset(para: Paragraph, specs: Sequence[BlockSpec]) -> float:
    """What to add to ``level × LIST_INDENT_STEP`` so that the paragraph's list
    stays where it is. The level of a "▪" says third level, but its x may be the
    box's own left edge: adding the indent to that moved the list right on
    every edit."""
    starts = [
        (next(s for s in spec.lines[0] if s.text.strip()).bbox[0], spec.level)
        for spec in specs
        if spec.kind is not None
    ]
    if not starts:
        return 0.0
    x, level = min(starts)
    return x - para.bbox[0] - level * LIST_INDENT_STEP


def _layout_block_runs(
    runs: list[StyledRun],
    blocks: Sequence[ListBlock | None],
    wrap: float,
    slack: float = 0.0,
    list_offset: float = 0.0,
) -> list[list[_Fragment]]:
    """Lay runs out block by block with per-block list formatting.

    Returns visual lines whose fragment x-offsets are PRE-BAKED with each
    block's indent and hanging indent, so every downstream consumer
    (insertion, collision pre-flight, bbox) works unchanged with a plain
    ``origin_x``. A list block's first line is the marker fragment at
    ``level × LIST_INDENT_STEP`` followed by the body at ``+ hang``;
    continuation lines wrap under the body's left edge. ``slack`` is the
    re-wrap grace factor (see ``_GROW_WIDTH_FACTOR``). ``list_offset`` moves
    the list blocks sideways (see :func:`_list_offset`).
    """
    groups = _split_block_runs(runs)
    if len(blocks) != len(groups):
        raise ValueError(
            f"blocks ({len(blocks)}) must match the runs' hard-break blocks ({len(groups)})"
        )

    def graced(width: float) -> float:
        return width * (1.0 + slack) + 2.0 if slack else width

    lines: list[list[_Fragment]] = []
    for spec, group in zip(blocks, groups, strict=True):
        if spec is None or spec.kind is None:
            indent = 0.0 if spec is None else spec.level * LIST_INDENT_STEP
            body_wrap = wrap - indent
            if body_wrap < 20.0:
                raise ValueError("There is no room for text at this indent level.")
            for line in _layout_runs(group, graced(body_wrap)):
                lines.append([replace(f, x=f.x + indent) for f in line] if indent else line)
            continue
        indent = spec.level * LIST_INDENT_STEP + list_offset
        style = _block_marker_style(spec, group)
        marker_src = spec.marker or marker_text(spec.kind, spec.level, 1)
        if spec.kind == "bullet" and style.fontfile is None:
            # Base-14 fallback (no marker font resolved): helv draws • as a
            # middot and has NO ◦/▪ glyphs at all, so every level degrades
            # to the plain bullet rather than emitting .notdef.
            marker_src = "•"
        # The trailing space is deliberate: extraction concatenates adjacent
        # same-style glyphs with no synthetic space, so a spaceless "1."
        # marker would re-extract as "1.body" and stop reading as a marker.
        marker = marker_src + " "
        marker_width = _style_text_width(style, marker)
        hang = max(_LIST_HANG, marker_width + _MARKER_GAP)
        body_wrap = wrap - indent - hang
        if body_wrap < 20.0:
            raise ValueError(
                "There is no room for a list item at this indent level — "
                "widen the box or decrease the indent."
            )
        body_lines = _layout_runs(group, graced(body_wrap))
        while body_lines and not body_lines[-1]:
            body_lines.pop()
        first = body_lines[0] if body_lines else []
        marker_frag = _Fragment(marker, style, indent, marker_width)
        lines.append([marker_frag, *(replace(f, x=f.x + indent + hang) for f in first)])
        for line in body_lines[1:]:
            lines.append([replace(f, x=f.x + indent + hang) for f in line])
    return lines


def _visual_line_texts(lines: list[list[_Fragment]]) -> tuple[str, ...]:
    """The text of each laid-out VISUAL line (post-wrap), for the box content
    fingerprint. These are exactly what re-extraction produces per line, so
    whole-line fingerprint matching has no substring false-positives."""
    return tuple("".join(frag.text for frag in line) for line in lines if line)


def _finish_line(fragments: list[_Fragment]) -> list[_Fragment]:
    """Drop trailing spaces, then merge adjacent same-style fragments."""
    while fragments and fragments[-1].text.isspace():
        fragments.pop()
    merged: list[_Fragment] = []
    for frag in fragments:
        if merged and merged[-1].style == frag.style:
            last = merged[-1]
            merged[-1] = _Fragment(
                last.text + frag.text, last.style, last.x, last.width + frag.width
            )
        else:
            merged.append(frag)
    return merged


# Unit vectors per quarter-turn rotation (page space, y down): the direction
# the baseline advances, and the direction descenders extend (+shift moves
# text that way; underlines sit that side of the baseline).
_BASELINE_DIR = {0: (1.0, 0.0), 90: (0.0, -1.0), 180: (-1.0, 0.0), 270: (0.0, 1.0)}
_DESCENDER_DIR = {0: (0.0, 1.0), 90: (1.0, 0.0), 180: (0.0, -1.0), 270: (-1.0, 0.0)}


def _place_text(
    page: pymupdf.Page,
    origin: tuple[float, float],
    text: str,
    style: TextStyle,
    rotation: int = 0,
) -> None:
    """Write ``text`` at a baseline point. The ONE caller of ``insert_text``:
    called directly, that swaps characters such as a dash or a macron for a dot
    (see :mod:`pdfcore.glyphs`)."""
    bx, by = _BASELINE_DIR[rotation]
    x, y = origin
    for piece, piece_style in _font_pieces(text, style):
        plain = piece_style.fontfile is None and glyphs.is_text_font(piece_style.code)
        # A list, because a bare string is split at U+0085, the code for "…".
        rc = page.insert_text(
            (x, y),
            [glyphs.win_ansi(piece)] if plain else piece,
            fontsize=piece_style.size,
            color=srgb_to_rgb(piece_style.color),
            rotate=rotation,
            **_font_kwargs(piece_style),
        )
        if rc < 1:
            raise ValueError(f"could not place text fragment {piece!r}")
        if piece_style.fontfile is not None:
            glyphs.keep_readable(page, **_font_kwargs(piece_style))
        advance = _style_text_width(piece_style, piece)
        x, y = x + advance * bx, y + advance * by


def _font_pieces(text: str, style: TextStyle) -> list[tuple[str, TextStyle]]:
    """``text`` split into pieces that each have one font able to write them."""
    if style.fontfile is not None:
        return [(text, style)]
    return [
        (piece, replace(style, fontfile=path) if path else style)
        for piece, path in glyphs.split_by_font(text, style.code)
    ]


def _insert_line(
    page: pymupdf.Page,
    origin_x: float,
    baseline_y: float,
    fragments: list[_Fragment],
    rotation: int = 0,
) -> None:
    bx, by = _BASELINE_DIR[rotation]
    dx, dy = _DESCENDER_DIR[rotation]
    for frag in fragments:
        if not frag.text:
            continue
        shift = _baseline_shift(frag.style)
        _place_text(
            page,
            (origin_x + frag.x * bx + shift * dx, baseline_y + frag.x * by + shift * dy),
            frag.text,
            replace(frag.style, size=_effective_size(frag.style), script=SCRIPT_NORMAL),
            rotation,
        )
        if frag.text.strip():
            start = frag.x
            end = frag.x + frag.width
            eff = _effective_size(frag.style)
            # Underline sits below the (script-shifted) baseline; strikethrough
            # crosses the text above it. Both are drawn along the run's own axis.
            for enabled, off in (
                (frag.style.underline, shift + max(0.6, eff * 0.08)),
                (frag.style.strike, shift - eff * _STRIKE_RATIO),
            ):
                if not enabled:
                    continue
                _draw_rule(
                    page,
                    (origin_x + start * bx + off * dx, baseline_y + start * by + off * dy),
                    (origin_x + end * bx + off * dx, baseline_y + end * by + off * dy),
                    eff,
                    frag.style.color,
                )


def _runs_have_text(runs: list[StyledRun]) -> bool:
    return any(run.text.strip() for run in runs)


def _dominant_label(runs: list[StyledRun]) -> str:
    if not runs:
        return "helv"
    best = max(runs, key=lambda r: len(r.text))
    return _style_label(best.style)


def _split_marker_runs(
    runs: list[StyledRun],
) -> tuple[list[StyledRun] | None, list[StyledRun]]:
    """Split a leading list marker off rich runs (list L1 hanging indent).

    Returns ``(marker_runs, body_runs)`` when the runs begin with a list marker
    (``"• "``, ``"1. "``), else ``(None, runs)``. The marker (with its trailing
    gutter whitespace) keeps its own style so a bullet re-inserts in its own
    font; the body is everything after it, laid out at the hanging indent."""
    for idx, run in enumerate(runs):
        if "\n" in run.text:  # a marker never spans a hard line break
            return None, runs
        if not run.text.strip():
            continue  # skip a purely-whitespace leading run
        split = split_leading_marker(run.text)
        if split is None:
            return None, runs
        marker_text, body_text = split
        marker_runs = [*runs[:idx], StyledRun(marker_text, run.style)]
        body_runs = ([StyledRun(body_text, run.style)] if body_text else []) + list(runs[idx + 1 :])
        return marker_runs, body_runs
    return None, runs


@dataclass(frozen=True)
class Paragraph:
    """A user-editable multi-line unit: a uniform-pitch run of lines.

    NOT a MuPDF dict block — those over-group (a table header can share a
    block with the body under it). A paragraph is the maximal run of lines
    around a seed line, within ONE dict block, whose baseline pitch matches
    the block's dominant pitch. ``spans`` carries every member span (for the
    per-span redaction bands); style fields are the dominant style by text
    length. ``pitch`` is the baseline distance between lines (fallback
    ``1.2 × size`` for single-line paragraphs).
    """

    page_index: int
    text: str  # lines joined with "\n"
    bbox: tuple[float, float, float, float]
    first_origin: tuple[float, float]
    pitch: float
    spans: tuple[TextSpan, ...]
    font: str
    base14: str | None
    size: float
    color: int
    flags: int
    embedded: bool
    uniform_style: bool
    # Member spans grouped by visual line (E9): lets callers rebuild rich
    # runs that PRESERVE per-word styling through edits and moves.
    lines: tuple[tuple[TextSpan, ...], ...] = ()
    # Detected justification from the original line geometry (E9.6):
    # "left" | "right" | "center". Reproduced on re-insert; "left" when
    # ambiguous (single line, or edges too irregular to call).
    align: str = "left"
    # Hanging indent (pt): a bulleted list item folds its marker onto the front
    # of the body (list L1), and this is the gap from the marker's indent to the
    # body's — the marker draws at the box left, the body (first line after the
    # marker AND every wrapped line) at box-left + hang_indent. 0 = not a
    # hanging-indent item. See replace_paragraph_runs' hang layout.
    hang_indent: float = 0.0


# Line edges within this many points of each other count as "aligned".
_ALIGN_TOL = 1.5

# The justifications the text ops accept. "left" is the do-no-harm default
# everywhere: a single line, an ambiguous block, and an unspecified insert
# all lay out from their own left edge.
ALIGNMENTS = ("left", "center", "right")


def _check_align(align: str) -> str:
    """Validate a caller-supplied justification (typo -> ValueError, never a
    silent left-align of text the user asked to centre)."""
    if align not in ALIGNMENTS:
        raise ValueError(f"alignment must be one of {ALIGNMENTS}, not {align!r}")
    return align


def _align_shift(align: str, box_width: float, line_width: float) -> float:
    """The x-shift that justifies a laid-out line within a box of
    ``box_width``. A line WIDER than the box (the wrap grace, or an
    unbreakable word) overflows in the alignment's natural direction."""
    if align == "left":
        return 0.0
    slack = box_width - line_width
    return slack if align == "right" else slack / 2.0


def _detect_alignment(line_tuples: tuple[tuple[TextSpan, ...], ...]) -> str:
    """Infer a paragraph's justification from its lines' x-extents.

    Right-aligned blocks (a quote's totals labels/values) have equal RIGHT
    edges and ragged left ones; centred blocks share midpoints. Checked in
    left → right → center order so a block whose lines happen to be equal
    width stays "left" (indistinguishable, and left is the do-no-harm
    default). Single-line paragraphs are ambiguous → "left".
    """
    if len(line_tuples) < 2:
        return "left"
    x0s = [min(s.bbox[0] for s in line) for line in line_tuples]
    x1s = [max(s.bbox[2] for s in line) for line in line_tuples]
    if max(x0s) - min(x0s) <= _ALIGN_TOL:
        return "left"
    if max(x1s) - min(x1s) <= _ALIGN_TOL:
        return "right"
    mids = [(a + b) / 2 for a, b in zip(x0s, x1s, strict=True)]
    if max(mids) - min(mids) <= _ALIGN_TOL:
        return "center"
    return "left"


def _hang_indent(line_tuples: tuple[tuple[TextSpan, ...], ...]) -> float:
    """The hanging indent of a FOLDED bullet list item (list L1): the gap from
    the marker's left to the body text's left. 0 for any non-list paragraph.

    Only a folded bullet gets a hang — the first line's first span is a lone
    bullet and the body sits at a deeper x. The body left is the leftmost NON-
    blank span past the marker (the bullet's own trailing-space span is skipped
    — it can be a separate Arial space span) and, when the item wraps, the
    continuation indent (the definitive hanging indent). Inline numbered markers
    share the body span, so no gap is read here (intentional; L1 reproduces the
    bullet hanging indent only)."""
    if not line_tuples:
        return 0.0
    first = line_tuples[0]
    if not first or not is_bullet_only(first[0].text):
        return 0.0
    marker_x = first[0].bbox[0]
    # The body text's left = the leftmost non-blank span on the FIRST line past
    # the marker (reliable — the marker was folded ONTO the body line; a stray
    # short continuation that wrapped back to the marker indent must not count).
    body_xs = [s.bbox[0] for s in first[1:] if s.text.strip() and s.bbox[0] > marker_x + 2.0]
    if not body_xs:
        return 0.0
    hang = min(body_xs) - marker_x
    return hang if hang > 1.0 else 0.0


# A visual line ending within this many ems of the paragraph's widest right
# edge is treated as FULL — the break after it is a soft WRAP, joined on reflow.
# A line ending further short is an INTENTIONAL break (a heading, a hard
# newline) and is preserved.
_WRAP_FULL_SLACK_EM = 3.0
# Reflow only genuinely WIDE text columns (flowing prose). Narrow blocks — a
# totals column, an address, a tight table cell — are structured lines whose
# breaks are intentional even though each line "fills" its own narrow width, so
# they are never reflowed (merging them would run separate values together).
# Real prose columns run 400+ pt; totals/cells run under ~150 pt.
_MIN_REFLOW_WIDTH = 200.0


def logical_line_groups(
    para: Paragraph,
) -> list[list[tuple[TextSpan, ...]]]:
    """Group a paragraph's visual lines into LOGICAL (reflowable) lines.

    Consecutive visual lines are joined where the break between them is a soft
    WRAP (the earlier line fills the paragraph box) and split where it is an
    intentional break (a clearly short line). The paragraph editor prefills one
    logical line per group, so a font/size change re-wraps the group within the
    box instead of overflowing the frozen original wrap positions — the "grows
    into occupied space" refusal on a mere font change (root cause: the editor
    used to bake a hard break between every wrapped line).

    A NARROW paragraph (a totals column, an address, a tight cell) is never
    reflowed — each visual line stays its own logical line — because its lines
    are structured, not wrapped, even though each fills its own narrow width.

    Returns a list of groups; each group is a list of visual lines (each a tuple
    of member spans) in order.
    """
    lines = [ln for ln in para.lines if ln]
    if not lines:
        return []
    right = max(max(s.bbox[2] for s in ln) for ln in lines)
    left = min(min(s.bbox[0] for s in ln) for ln in lines)
    if right - left < _MIN_REFLOW_WIDTH:
        return [[ln] for ln in lines]  # narrow structured block — preserve lines
    groups: list[list[tuple[TextSpan, ...]]] = [[lines[0]]]
    for prev, cur in zip(lines, lines[1:], strict=False):
        prev_right = max(s.bbox[2] for s in prev)
        size = max((s.size for s in prev), default=11.0)
        if prev_right >= right - _WRAP_FULL_SLACK_EM * size:
            groups[-1].append(cur)  # wrap -> same logical line
        else:
            groups.append([cur])  # intentional short-line break -> new line
    return groups


@dataclass(frozen=True)
class ParagraphReplaceResult:
    """Outcome of :func:`replace_paragraph_text` (fit is pre-checked: text
    that cannot fit even after growth raises BEFORE any mutation).

    ``resized``: the box had to grow downward to fit the new text (the UI
    mentions it — growth may overlay whatever sits below the paragraph).
    """

    inserted: bool
    used_font: str
    exact_font: bool
    uniform_style: bool
    resized: bool = False
    # True when the text reused the document's own embedded font but some
    # character was not in that font's subset and fell back to a base-14
    # substitute (the UI says so — distinct from exact_font).
    font_fallback: bool = False
    # The re-laid-out box extent (unrotated page pts): x spans the wrap box,
    # y the first line's ascent to the last line's descent. None when nothing
    # was inserted (empty replacement). Lets the UI keep an inserted box's
    # registry rect in step with moves AND grow/shrink edits (E10).
    new_bbox: tuple[float, float, float, float] | None = None
    # The VISUAL lines actually laid out (post-wrap), for the box content
    # fingerprint — whole-line matching (task 5) needs the wrapped lines, not
    # the logical text, so an edited/wrapped box owns its own lines exactly.
    visual_lines: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplaceResult:
    """Outcome of :func:`replace_span_text`.

    - ``inserted``: False when ``new_text`` was empty (pure delete).
    - ``overflow``: new text is wider than the old bbox. Nothing moves, shrinks
      or wraps (no reflow — CLAUDE.md out-of-scope); the text overruns to the
      right and the UI warns.
    - ``used_font``: the base-14 code actually inserted with.
    - ``exact_font``: False ⇒ the UI shows "font can't be matched exactly".
    """

    inserted: bool
    overflow: bool
    used_font: str
    exact_font: bool
    # See ParagraphReplaceResult.font_fallback.
    font_fallback: bool = False


# MuPDF removes every character whose box INTERSECTS the redact rect, and
# char boxes span the line's full ascender..descender height — so the redact
# rect must be TIGHTER than the span bbox in both axes:
#
# - Horizontally: a small inset spares abutting same-line neighbours.
# - Vertically: a thin BAND around the baseline, NOT the bbox. Real documents
#   set lines tighter than their font metrics — in the sample quote the
#   description cell's line bboxes overlap by 2.39 pt, so a bbox-based rect
#   eats the line above (found in the manual pass). Any band strictly inside
#   the target's line box still intersects every target character.
_REDACT_INSET = 0.25  # horizontal, pt
_BAND_ABOVE_BASELINE = 0.60  # band top: origin_y - 0.60 x fontsize
_BAND_CLEAR_BASELINE = 0.10  # band bottom: origin_y - 0.10 x fontsize


def strip_subset_prefix(font_name: str) -> str:
    """Drop a leading ``ABCDEF+`` subset tag (exactly six uppercase letters)."""
    return _SUBSET_PREFIX.sub("", font_name)


def map_font_to_base14(font_name: str, flags: int = 0) -> str | None:
    """Map a reported font name (+ span flags) to a base-14 code, or ``None``.

    Name substrings are the primary bold/italic signal; span flag bits
    (bold=16, italic=2) are OR'd in as a fallback for fonts whose style is not
    in the name.
    """
    name = strip_subset_prefix(font_name).lower()
    bold = "bold" in name or bool(flags & FLAG_BOLD)
    italic = "italic" in name or "oblique" in name or bool(flags & FLAG_ITALIC)
    if "helvetica" in name or "arial" in name:
        family = "helv"
    elif "times" in name:
        family = "tiro"
    elif "courier" in name:
        family = "cour"
    elif "symbol" in name:
        return "symb"
    elif "zapf" in name or "dingbat" in name:
        return "zadb"
    else:
        return None
    regular, bold_code, italic_code, bold_italic = _BASE14_CODES[family]
    if bold and italic:
        return bold_italic
    if bold:
        return bold_code
    if italic:
        return italic_code
    return regular


def srgb_to_rgb(color: int) -> tuple[float, float, float]:
    """Convert a span's sRGB int (0xRRGGBB) to ``(r, g, b)`` floats in 0..1."""
    return ((color >> 16 & 255) / 255.0, (color >> 8 & 255) / 255.0, (color & 255) / 255.0)


# line "dir" -> quarter-turn rotation (probe-verified against insert_text's
# rotate= on 1.28.0: rotate=90 produces dir (0,-1) and origins round-trip).
def _rotation_from_dir(direction: tuple[float, float]) -> int | None:
    dx, dy = direction
    for rotation, (ex, ey) in ((0, (1, 0)), (90, (0, -1)), (180, (-1, 0)), (270, (0, 1))):
        if abs(dx - ex) <= 1e-3 and abs(dy - ey) <= 1e-3:
            return rotation
    return None  # arbitrary angle — extraction keeps it, editing refuses


def _line_rotation(line: dict) -> int | None:
    return _rotation_from_dir(line.get("dir", (1.0, 0.0)))


def _span_from_raw(
    page_index: int,
    raw: dict,
    embedded_by_font: dict[str, bool],
    rotation: int | None = 0,
    strokes: Sequence[tuple[pymupdf.Point, pymupdf.Point]] = (),
) -> TextSpan:
    font = strip_subset_prefix(raw["font"])
    # Unmatched names default to embedded=True: the conservative branch (flag
    # to the user) rather than a wrong exact-match.
    embedded = embedded_by_font.get(font, True)
    base14 = None if embedded else map_font_to_base14(raw["font"], raw["flags"])
    bbox = tuple(raw["bbox"])
    origin = tuple(raw["origin"])
    size = float(raw["size"])
    segments = _span_rule_segments(raw, bbox, origin, size, rotation, strokes)
    return TextSpan(
        page_index=page_index,
        text=_raw_text(raw),
        bbox=bbox,
        origin=origin,
        font=font,
        base14=base14,
        size=size,
        color=int(raw["color"]),
        flags=int(raw["flags"]),
        embedded=embedded,
        rotation=rotation,
        underline=any(u for _t, u, _s in segments),
        strike=any(s for _t, _u, s in segments),
        rule_segments=segments,
    )


def extract_spans(doc: pymupdf.Document, page_index: int) -> list[TextSpan]:
    """All text spans of one page, with mapped fonts and embedded detection.

    A comment is markup, never editable page content, so the text is read
    WITHOUT annotations. The page's own text under a comment stays: leaving it
    out by position made a paragraph lose the lines a comment covered, and
    deleting it then removed its neighbours instead (2026-12-26).
    """
    from pdfcore import comments as comments_module

    page = doc[page_index]
    embedded_by_font = _embedded_font_map(doc, page_index)
    strokes = _page_line_strokes(page)

    return [
        _span_from_raw(page_index, raw, embedded_by_font, _line_rotation(line), strokes)
        for block in comments_module.rawdict_without_annotations(page)["blocks"]
        for line in block.get("lines", ())
        for raw in line["spans"]
    ]


def replace_span_text(
    doc: pymupdf.Document,
    page_index: int,
    span: TextSpan,
    new_text: str,
    *,
    fill: tuple[float, float, float] | bool = False,
    style: TextStyle | None = None,
) -> ReplaceResult:
    """Replace one span's text: tight redact, then reinsert non-embedded.

    The redact rect is a thin baseline band inside the span bbox (see the
    band constants above — a full-bbox rect eats vertically overlapping
    neighbour lines) and redactions are applied with images and line-art
    PRESERVED (``IMAGE_NONE`` / ``LINE_ART_NONE`` — the 1.28 defaults would
    eat covered gridlines and blank overlapped image parts). ``fill``
    defaults to ``False`` (NO fill): removing the text reveals the page
    background, so a white quote stays white, while a fill rect would paint
    over any table border or shaded cell UNDER the band (a moved box whose
    band crossed a gridline was cutting it — E9.10). Reinsertion uses the
    span's mapped base-14 code at the original baseline origin, size and
    colour — ``helv`` as best effort when unmapped/embedded.

    Destructive at the PDF level (apply_redactions cannot be reversed); undo
    restores document STATE via snapshots, it never un-redacts. ``span`` is a
    value snapshot — after ANY mutation of the page, re-extract before editing
    again (a stale bbox redacts whatever sits there now).

    Single-line only: the UI edits one span in place, so ``new_text`` must not
    contain newlines (insert_text would start laying out extra lines below).
    """
    if "\n" in new_text or "\r" in new_text:
        raise ValueError("replacement text must be a single line")
    if style is None:  # automatic matching of the original
        # Reuse the DOCUMENT's own embedded font ONLY when the family name maps
        # to NO base-14 family (Aptos, Calibri, ...). A mapped embedded font
        # (Arial->helv, Times->tiro) already substitutes with metric-compatible
        # base-14 metrics, so it never triggered the wide-substitute growth bug
        # and keeps its full glyph coverage — no reason to swap in a tiny
        # subset. NB extraction forces base14=None for EVERY embedded span (the
        # conservative flag rule), so the name map — not span.base14 — is what
        # tells an embedded Arial from an embedded Aptos here. The base-14 code
        # is the fallback for a character the reused subset lacks; weight-correct
        # so that fallback matches a bold/italic original.
        reuse = span.embedded and map_font_to_base14(span.font, span.flags) is None
        codes = _BASE14_CODES["helv"]
        idx = (1 if span.flags & FLAG_BOLD else 0) + (2 if span.flags & FLAG_ITALIC else 0)
        style = TextStyle(
            code=span.base14 or codes[idx],
            size=span.size,
            color=span.color,
            embed_name=span.font if reuse else None,
        )
        # Exact when we can reproduce the font: a mapped base-14 (non-embedded)
        # OR the document's own reused embedded font (glyph-coverage misses
        # surface as font_fallback on the result, not here). An embedded
        # base-14-mapped font stays flagged (helv for an embedded Arial diverges
        # on non-Windows viewers — the standing CLAUDE.md rule).
        exact_font = (span.base14 is not None and not span.embedded) or reuse
    else:  # explicit user style — honoured as chosen
        exact_font = True
    runs = [StyledRun(new_text, style)] if new_text else []
    return replace_span_runs(doc, page_index, span, runs, fill=fill, exact_font=exact_font)


def replace_span_runs(
    doc: pymupdf.Document,
    page_index: int,
    span: TextSpan,
    runs: list[StyledRun],
    *,
    fill: tuple[float, float, float] | bool = False,
    exact_font: bool = True,
) -> ReplaceResult:
    """Replace one span with RICH runs on a single line (E9).

    Same redaction as :func:`replace_span_text`; the runs are laid out left
    to right from the span's baseline origin, each with its own style
    (baseline-shifted scripts, per-run underline). Single-line: no run may
    contain a newline. ``exact_font`` is reporting-only.
    """
    for run in runs:
        if "\n" in run.text or "\r" in run.text:
            raise ValueError("replacement text must be a single line")
    rotation = span.rotation
    if rotation is None:  # BEFORE any mutation — the band would be wrong
        raise ValueError("this text is rotated at an unsupported angle")
    runs, font_fallback = _resolve_embed_runs(doc, page_index, runs)
    from pdfcore import comments as comments_module
    from pdfcore import links as links_module

    page = doc[page_index]
    band = _redact_band(span)
    foreign = _capture_foreign_spans(doc, page_index, [band], [span.bbox])
    comment_guard = comments_module.guard(doc, page_index)
    link_guard = links_module.guard(doc, page_index)
    check = _removal_check(page, [span], foreign)
    page.add_redact_annot(band, fill=fill)
    _apply_text_only_redactions(page)
    check.verify(page)
    _repair_foreign_spans(doc, page_index, foreign, [span.bbox])
    _remove_member_rules(page, [span])
    comment_guard.restore()
    link_guard.restore()

    lines = _layout_runs(runs, None)
    fragments = lines[0] if lines else []
    inserted = False
    overflow = False
    if any(frag.text.strip() for frag in fragments):
        _insert_line(page, span.origin[0], span.origin[1], fragments, rotation=rotation)
        inserted = True
        total_width = fragments[-1].x + fragments[-1].width
        # The old run's extent along ITS baseline axis (bbox height for
        # vertical text).
        span_extent = (
            (span.bbox[2] - span.bbox[0]) if rotation in (0, 180) else (span.bbox[3] - span.bbox[1])
        )
        overflow = total_width > span_extent + 0.5
    return ReplaceResult(
        inserted=inserted,
        overflow=overflow,
        used_font=_dominant_label(runs),
        exact_font=exact_font,
        font_fallback=font_fallback,
    )


def _band_interval(edge0: float, edge1: float, near: float, far: float) -> tuple[float, float]:
    """Clamp the [near, far] band to the bbox edges, mid-bbox fallback."""
    lo, hi = max(edge0, min(near, far)), min(edge1, max(near, far))
    if hi - lo < 0.5:  # degenerate metrics — mid-bbox fallback
        centre = (edge0 + edge1) / 2
        lo, hi = centre - 0.25, centre + 0.25
    return lo, hi


def _redact_band(span: TextSpan) -> pymupdf.Rect:
    """The tight redact rect for one span (see the band constants above).

    The band runs 0.10–0.60 × size from the baseline toward the ASCENDERS —
    for rotated text that axis turns with the glyphs (90° bottom-up text has
    its ascenders toward -x, per the CAD sample and the rotate-insert probe),
    while the full bbox extent (inset 0.25pt) follows the baseline axis.
    """
    x0, y0, x1, y1 = span.bbox
    ox, oy = span.origin
    near = _BAND_CLEAR_BASELINE * span.size
    far = _BAND_ABOVE_BASELINE * span.size
    rotation = span.rotation or 0
    if rotation in (90, 270):
        inset_y = min(_REDACT_INSET, (y1 - y0) / 4)
        sign = -1.0 if rotation == 90 else 1.0  # ascender axis: 90 -> -x, 270 -> +x
        left, right = _band_interval(x0, x1, ox + sign * near, ox + sign * far)
        return pymupdf.Rect(left, y0 + inset_y, right, y1 - inset_y)
    inset_x = min(_REDACT_INSET, (x1 - x0) / 4)
    sign = -1.0 if rotation == 0 else 1.0  # ascender axis: 0 -> -y (up), 180 -> +y
    top, bottom = _band_interval(y0, y1, oy + sign * near, oy + sign * far)
    return pymupdf.Rect(x0 + inset_x, top, x1 - inset_x, bottom)


def _draw_rule(
    page: pymupdf.Page,
    start: tuple[float, float],
    end: tuple[float, float],
    size: float,
    color: int,
) -> None:
    """Draw a text rule (underline or strikethrough) between two PRE-COMPUTED
    points (the caller places them along the run's baseline axis — the offset
    from the baseline decides under vs across; rotation-safe)."""
    page.draw_line(
        pymupdf.Point(*start),
        pymupdf.Point(*end),
        color=srgb_to_rgb(color),
        width=max(0.4, size * 0.05),
    )


def _apply_text_only_redactions(page: pymupdf.Page) -> None:
    """Apply pending redactions removing ONLY text — images/line-art preserved."""
    redaction.apply(
        page,
        images=pymupdf.PDF_REDACT_IMAGE_NONE,
        graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
        text=pymupdf.PDF_REDACT_TEXT_REMOVE,
    )


def _removal_check(
    page: pymupdf.Page, spans: Sequence[TextSpan], foreign: Sequence[_ForeignSpan]
) -> redaction.RemovalCheck:
    """Made BEFORE the redaction; its ``verify`` belongs straight after it,
    ahead of the bystander repair and the re-insertion."""
    return redaction.RemovalCheck(
        page,
        [(span.text, span.bbox) for span in spans],
        [(g.char, g.origin) for fs in foreign for g in fs.glyphs],
    )


# The zone below a baseline where _insert_line places underlines (offset
# max(0.6, 0.08 × size) along the descender axis), with slack either side.
_UNDERLINE_ZONE_NEAR = 0.3
_UNDERLINE_ZONE_SLACK = 1.5
# Strikethroughs sit _STRIKE_RATIO × size ABOVE the baseline (negative along
# the descender axis); the same slack tolerates the drawing-vs-detection gap.
_STRIKE_ZONE_SLACK = 1.5


def _stroke_on_span(
    bbox: tuple[float, float, float, float],
    origin: tuple[float, float],
    size: float,
    rotation: int | None,
    p1: pymupdf.Point,
    p2: pymupdf.Point,
) -> tuple[bool, bool]:
    """Classify a single-segment stroke ``p1``→``p2`` against a span's geometry.

    Returns ``(in_underline_zone, in_strike_zone)``: the stroke is parallel to
    the span's baseline, sits within the span's width (+1 pt — a wider table
    gridline is excluded), and lies in the underline zone (below the baseline)
    and/or the strike zone (≈``_STRIKE_RATIO``×size above it). ``(False,
    False)`` otherwise. The single source of truth shared by rule DETECTION
    (extraction) and rule REMOVAL (edit/delete cleanup), so what we draw, spot
    and erase always agree.
    """
    rot = rotation if rotation in _BASELINE_DIR else 0
    bx, by = _BASELINE_DIR[rot]
    dx, dy = _DESCENDER_DIR[rot]
    base_d = origin[0] * dx + origin[1] * dy
    d1 = p1.x * dx + p1.y * dy - base_d
    d2 = p2.x * dx + p2.y * dy - base_d
    if abs(d1 - d2) > 0.3:  # not parallel to the baseline
        return False, False
    corners = ((bbox[0], bbox[1]), (bbox[2], bbox[3]))
    b_lo = min(cx * bx + cy * by for cx, cy in corners) - 1.0
    b_hi = max(cx * bx + cy * by for cx, cy in corners) + 1.0
    b1 = p1.x * bx + p1.y * by
    b2 = p2.x * bx + p2.y * by
    if min(b1, b2) < b_lo or max(b1, b2) > b_hi:
        return False, False  # wider than the member: a gridline, not our rule
    mid = (d1 + d2) / 2
    far = max(0.6, size * 0.08) + _UNDERLINE_ZONE_SLACK
    in_underline = _UNDERLINE_ZONE_NEAR <= mid <= far
    in_strike = abs(mid + size * _STRIKE_RATIO) <= _STRIKE_ZONE_SLACK
    return in_underline, in_strike


def _page_line_strokes(page: pymupdf.Page) -> list[tuple[pymupdf.Point, pymupdf.Point]]:
    """The page's single-segment line paths — the candidate underline/strike
    rules (the shape :func:`_draw_rule` makes)."""
    strokes: list[tuple[pymupdf.Point, pymupdf.Point]] = []
    for path in page.get_drawings():
        items = path.get("items", ())
        if len(items) == 1 and items[0][0] == "l":
            strokes.append((items[0][1], items[0][2]))
    return strokes


def _raw_text(raw: dict) -> str:
    """A span dict's text: reconstructed from ``chars`` (rawdict) or the
    ``text`` key (plain dict)."""
    chars = raw.get("chars")
    if chars is not None:
        return "".join(ch["c"] for ch in chars)
    return raw.get("text", "")


def _char_ruled(
    char_bbox: tuple[float, float, float, float],
    rotation: int,
    strokes: Sequence[tuple[pymupdf.Point, pymupdf.Point]],
) -> bool:
    """True when a char's baseline-axis CENTRE lies within any of the given
    strokes' extent. The strokes are already SPAN-qualified (a rule on this
    span, gridlines filtered by width), so no zone re-check is needed — this
    only asks *which* characters a rule covers, letting a line ruled on some
    words re-open with exactly those words ruled."""
    bx, by = _BASELINE_DIR[rotation]
    cb = (char_bbox[0] + char_bbox[2]) / 2 * bx + (char_bbox[1] + char_bbox[3]) / 2 * by
    for p1, p2 in strokes:
        s1 = p1.x * bx + p1.y * by
        s2 = p2.x * bx + p2.y * by
        if min(s1, s2) - 0.5 <= cb <= max(s1, s2) + 0.5:
            return True
    return False


def _span_rule_segments(
    raw: dict,
    bbox: tuple[float, float, float, float],
    origin: tuple[float, float],
    size: float,
    rotation: int | None,
    strokes: Sequence[tuple[pymupdf.Point, pymupdf.Point]],
) -> tuple[tuple[str, bool, bool], ...]:
    """Split one span's text into per-run ``(text, underline, strike)`` tuples.

    Strokes are first qualified against the WHOLE span (``_stroke_on_span`` —
    a wider gridline is rejected), then each character is tested for coverage
    (``_char_ruled``). Runs of characters with the same rule state merge, so a
    uniform span is one tuple and a partly-ruled one is several. Without
    per-char data (plain dict) it falls back to a single whole-span tuple.
    """
    text = _raw_text(raw)
    rot = rotation if rotation in _BASELINE_DIR else 0
    ul_strokes: list[tuple[pymupdf.Point, pymupdf.Point]] = []
    st_strokes: list[tuple[pymupdf.Point, pymupdf.Point]] = []
    for p1, p2 in strokes:
        u, s = _stroke_on_span(bbox, origin, size, rotation, p1, p2)
        if u:
            ul_strokes.append((p1, p2))
        if s:
            st_strokes.append((p1, p2))
    if not (ul_strokes or st_strokes):
        return ((text, False, False),)
    chars = raw.get("chars")
    if not chars:  # plain dict: no per-char boxes — treat the span uniformly
        return ((text, bool(ul_strokes), bool(st_strokes)),)
    segments: list[list] = []
    for ch in chars:
        u = _char_ruled(ch["bbox"], rot, ul_strokes)
        s = _char_ruled(ch["bbox"], rot, st_strokes)
        if segments and segments[-1][1] == u and segments[-1][2] == s:
            segments[-1][0] += ch["c"]
        else:
            segments.append([ch["c"], u, s])
    return tuple((t, u, s) for t, u, s in segments)


def _remove_member_rules(page: pymupdf.Page, spans: Sequence[TextSpan]) -> None:
    """Remove underline/strikethrough strokes previously drawn on the given spans.

    Both are vector line-art WE draw (``_draw_rule``), and the text
    redaction deliberately PRESERVES line art (table borders) — so
    editing or deleting ruled text left its lines behind (user
    report, 2026-07-18: an emptied text box kept its underlines). A
    candidate stroke is a single-segment line path parallel to a member's
    baseline, sitting in that member's underline OR strike zone, and NO
    WIDER than the member (+1 pt): a table gridline runs wider, so it is
    never a candidate — and removal uses ``LINE_ART_REMOVE_IF_COVERED``
    with a rect hugging each stroke, so nothing longer than the rect can
    die. Text and images are untouched (``TEXT_NONE`` / ``IMAGE_NONE``);
    re-insertion happens AFTER this pass, so fresh rules survive.
    """
    candidates: list[pymupdf.Rect] = []
    for path in page.get_drawings():
        items = path.get("items", ())
        if len(items) != 1 or items[0][0] != "l":
            continue
        p1, p2 = items[0][1], items[0][2]
        for span in spans:
            u, s = _stroke_on_span(span.bbox, span.origin, span.size, span.rotation, p1, p2)
            if not (u or s):
                continue
            margin = 0.3 + (path.get("width") or 1.0) / 2
            candidates.append(
                pymupdf.Rect(
                    min(p1.x, p2.x) - margin,
                    min(p1.y, p2.y) - margin,
                    max(p1.x, p2.x) + margin,
                    max(p1.y, p2.y) + margin,
                )
            )
            break
    if not candidates:
        return
    for rect in candidates:
        page.add_redact_annot(rect)
    redaction.apply(
        page,
        images=pymupdf.PDF_REDACT_IMAGE_NONE,
        graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
        text=pymupdf.PDF_REDACT_TEXT_NONE,
    )


@dataclass(frozen=True)
class _ProtectedGlyph:
    """A foreign glyph captured before a redaction so it can be re-drawn.

    ``rotation`` is the parent line's quarter-turn (0/90/180/270; None =
    arbitrary angle) — the restore must pass it to ``insert_text`` or a
    rotated bystander's glyphs come back drawn horizontally (probe-caught).
    """

    char: str
    origin: tuple[float, float]
    code: str
    size: float
    color: int
    rotation: int | None = 0


def _bbox_matches(a: tuple, b: tuple, tol: float = 0.6) -> bool:
    return all(abs(u - v) <= tol for u, v in zip(a, b, strict=True))


@dataclass(frozen=True)
class _ForeignSpan:
    """A whole bystander span whose glyphs a redaction band touches.

    Captured span-wise (E10.3): re-drawing individual missing glyphs kept the
    page VISUALLY exact but fragmented the span into glyph confetti in the
    extraction — the next edit of that text then grouped and re-flowed
    fragments ("the existing textbox gets broken up"). Repair therefore
    rebuilds affected spans WHOLE (one insert_text each) whenever their font
    maps to base-14 (identical metrics → identical glyph positions).
    """

    text: str
    origin: tuple[float, float]
    bbox: tuple[float, float, float, float]
    code: str | None
    size: float
    color: int
    rotation: int | None
    embedded: bool
    glyphs: tuple[_ProtectedGlyph, ...]  # non-space glyphs, for presence checks


def _covered_by(inner: tuple, outer: tuple, tol: float = 1.0) -> bool:
    return (
        inner[0] >= outer[0] - tol
        and inner[1] >= outer[1] - tol
        and inner[2] <= outer[2] + tol
        and inner[3] <= outer[3] + tol
    )


def _capture_foreign_spans(
    doc: pymupdf.Document,
    page_index: int,
    bands: list[pymupdf.Rect],
    member_bboxes: list[tuple[float, float, float, float]],
    covered_bboxes: list[tuple[float, float, float, float]] = (),
) -> list[_ForeignSpan]:
    """Whole spans that are NOT part of the edited span(s) but have at least
    one glyph inside a redaction band — the innocent bystanders
    ``apply_redactions`` would clip (it removes EVERY glyph intersecting the
    rect, not just ours).

    Captured BEFORE the redaction so ``_repair_foreign_spans`` can put them
    back afterwards. Membership is matched at SPAN level by bbox (rawdict and
    dict share the same extraction geometry), so overlapping foreign text is
    still told apart from ours. Comment text is never captured: the comment
    guard re-creates the comment itself.
    """
    from pdfcore import comments as comments_module

    page = doc[page_index]
    embedded_by_font = _embedded_font_map(doc, page_index)
    captured: list[_ForeignSpan] = []
    for block in comments_module.rawdict_without_annotations(page).get("blocks", []):
        for line in block.get("lines", []):
            rotation = _line_rotation(line)
            for span in line.get("spans", []):
                if any(_bbox_matches(span["bbox"], mb) for mb in member_bboxes):
                    continue  # our own text — re-inserted as the edit itself
                if any(_covered_by(span["bbox"], cb) for cb in covered_bboxes):
                    # A remnant of a span being REBUILT whole: pass-1 clipping
                    # re-extracts it with a smaller bbox, so equality matching
                    # misses it — protecting it would resurrect the remnant
                    # under the whole re-insert (found in the repair probe).
                    continue
                chars = span.get("chars", [])
                hit = False
                glyphs: list[_ProtectedGlyph] = []
                font = strip_subset_prefix(span["font"])
                code = map_font_to_base14(font, span.get("flags", 0))
                for ch in chars:
                    if not ch["c"].strip():
                        continue
                    cb = pymupdf.Rect(ch["bbox"])
                    glyphs.append(
                        _ProtectedGlyph(
                            char=ch["c"],
                            origin=(ch["origin"][0], ch["origin"][1]),
                            code=code or "helv",
                            size=span["size"],
                            color=span["color"],
                            rotation=rotation,
                        )
                    )
                    if not cb.is_empty and any(cb.intersects(b) for b in bands):
                        hit = True
                if hit and glyphs:
                    captured.append(
                        _ForeignSpan(
                            text="".join(ch["c"] for ch in chars),
                            origin=(chars[0]["origin"][0], chars[0]["origin"][1]),
                            bbox=tuple(span["bbox"]),
                            code=code,
                            size=span["size"],
                            color=span["color"],
                            rotation=rotation,
                            embedded=embedded_by_font.get(font, False),
                            glyphs=tuple(glyphs),
                        )
                    )
    return captured


def _surviving_glyph_keys(page: pymupdf.Page) -> set[tuple[str, float, float]]:
    """(char, origin) keys of every glyph currently on the page (rawdict).

    Survivors re-extract with bit-identical origins (their content ops were
    untouched), so 0.1-pt rounding gives stable keys.
    """
    from pdfcore import comments as comments_module

    keys: set[tuple[str, float, float]] = set()
    for block in comments_module.rawdict_without_annotations(page).get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                for ch in span.get("chars", []):
                    keys.add((ch["c"], round(ch["origin"][0], 1), round(ch["origin"][1], 1)))
    return keys


def _glyph_key(g: _ProtectedGlyph) -> tuple[str, float, float]:
    return (g.char, round(g.origin[0], 1), round(g.origin[1], 1))


def _span_stub(fs: _ForeignSpan) -> TextSpan:
    """A TextSpan carrying just the geometry ``_redact_band`` reads."""
    return TextSpan(
        page_index=0,
        text=fs.text,
        bbox=fs.bbox,
        origin=fs.origin,
        font="",
        base14=fs.code,
        size=fs.size,
        color=fs.color,
        flags=0,
        embedded=fs.embedded,
        rotation=fs.rotation,
    )


def _whole_span_reinsertable(fs: _ForeignSpan) -> bool:
    """Whole re-insertion reproduces the span EXACTLY for QUARTER-TURN
    base-14-mapped non-embedded text — standard metrics give identical glyph
    positions, and ``insert_text(rotate=)`` round-trips origin and direction
    (probe-verified, same primitive as rotated editing). Arbitrary angles
    (rotation None) and embedded/unmapped fonts fall back to per-glyph."""
    return fs.rotation in (0, 90, 180, 270) and fs.code is not None and not fs.embedded


def _repair_foreign_spans(
    doc: pymupdf.Document,
    page_index: int,
    foreign: list[_ForeignSpan],
    exclude_bboxes: list[tuple[float, float, float, float]],
) -> None:
    """Put captured bystander spans back after ``apply_redactions`` (E10.3).

    MuPDF's removal predicate is stricter than bbox intersection, so a
    captured span can come out untouched, partially clipped, or fully gone —
    each is repaired differently:

    - untouched → nothing (re-drawing would double glyphs — the "EXISSTING"
      bug).
    - fully gone → re-insert the WHOLE span as one text run.
    - partially clipped → remove the surviving remnant with the span's own
      thin baseline band (the proven neighbour-sparing primitive) and
      re-insert the whole span — glyph confetti from per-glyph restore
      fragmented the span in extraction and broke later edits of that text.
      The removal pass protects ITS bystanders per-glyph (no recursion).
    - rotated/embedded/unmapped fonts → per-glyph restore of the missing
      glyphs only (whole re-insertion could not reproduce them exactly).
    """
    if not foreign:
        return
    page = doc[page_index]
    survivors = _surviving_glyph_keys(page)
    per_glyph: list[_ProtectedGlyph] = []
    reinsert_whole: list[_ForeignSpan] = []
    rebuild: list[_ForeignSpan] = []
    for fs in foreign:
        missing = [g for g in fs.glyphs if _glyph_key(g) not in survivors]
        if not missing:
            continue  # the redaction spared it entirely
        if not _whole_span_reinsertable(fs):
            per_glyph.extend(missing)
        elif len(missing) == len(fs.glyphs):
            reinsert_whole.append(fs)
        else:
            rebuild.append(fs)

    if rebuild:
        bands = [_redact_band(_span_stub(fs)) for fs in rebuild]
        collateral = _capture_foreign_spans(
            doc,
            page_index,
            bands,
            list(exclude_bboxes),
            covered_bboxes=[fs.bbox for fs in rebuild],
        )
        for band in bands:
            page.add_redact_annot(band, fill=False)
        _apply_text_only_redactions(page)
        survivors_after = _surviving_glyph_keys(page)
        for fs in collateral:  # thin bands rarely clip anything; restore if so
            per_glyph.extend(g for g in fs.glyphs if _glyph_key(g) not in survivors_after)

    for fs in reinsert_whole + rebuild:
        try:
            _place_text(
                page,
                fs.origin,
                fs.text,
                TextStyle(code=fs.code or "helv", size=fs.size, color=fs.color),
                fs.rotation or 0,
            )
        except Exception:
            per_glyph.extend(fs.glyphs)  # degrade to glyph restore, lose nothing

    seen: set[tuple[str, float, float]] = set()
    for g in per_glyph:
        key = _glyph_key(g)
        if key in seen:
            continue
        seen.add(key)
        _place_text(
            page,
            g.origin,
            g.char,
            TextStyle(code=g.code, size=g.size, color=g.color),
            g.rotation if g.rotation in (90, 180, 270) else 0,
        )


# Lines whose baseline delta differs from the block's dominant pitch by more
# than this are NOT part of the same paragraph (splits table headers from the
# body lines MuPDF groups into one dict block).
_PITCH_TOL = 0.7


def _line_text(line: dict) -> str:
    return "".join(_raw_text(raw) for raw in line["spans"])


# A lone bullet-marker line is folded onto a body line sharing its baseline
# (same visual row, split by the x-gap) that starts deeper and within this gap.
# The gap bound keeps a bullet from folding into an unrelated same-baseline line
# in another column; a hanging indent is only ~18 pt.
_MARKER_FOLD_BASELINE_TOL = 2.0
_MARKER_FOLD_MAX_GAP = 72.0
# A lone ORDINAL span folds only when it sits hard against its body (the
# marker gutter is a few points wide): a table's number column pads more,
# and folding a row number onto its row would swallow table structure.
_ORDINAL_FOLD_MAX_GAP = 12.0


def _line_marker_kind(line: dict) -> str | None:
    """ "bullet"/"number" when the line is NOTHING BUT a list marker.

    v1 folded only bullets ("an inline number already groups") — true for
    helv markers that merge into the body span. v2 draws EVERY marker in the
    marker FONT (detection needs the separate span), and MuPDF then puts an
    Arial "1." and its helv body in separate blocks, so ordinal markers need
    the same folding or a committed numbered item re-extracts as a lone
    marker paragraph plus a plain body (the merge probe caught it)."""
    text = _line_text(line)
    if is_bullet_only(text):
        return "bullet"
    stripped = text.strip()
    mk = leading_marker(stripped)
    if mk is not None and mk.kind != "bullet" and mk.end >= len(stripped):
        return "number"
    return None


def _merge_lines(marker: dict, body: dict) -> dict:
    """One line dict: a marker line's spans prepended to a body line's spans."""
    mb, bb = marker["bbox"], body["bbox"]
    return {
        "spans": list(marker["spans"]) + list(body["spans"]),
        "bbox": (min(mb[0], bb[0]), min(mb[1], bb[1]), max(mb[2], bb[2]), max(mb[3], bb[3])),
        "dir": body.get("dir", (1.0, 0.0)),
        "wmode": body.get("wmode", 0),
    }


def _folded_page_blocks(page: pymupdf.Page) -> list[list[dict]]:
    """Per-block line lists with lone bullet markers folded onto their body
    lines — ACROSS blocks (list L1).

    On the page a bullet is its own span at a lesser indent, sharing the first
    body line's baseline (MuPDF splits them by the x-gap); the pitch-run
    grouping, needing a real vertical advance, otherwise leaves it its own
    paragraph. After an EDIT the re-inserted body can also land in a DIFFERENT
    MuPDF block from its (kept) bullet, so the match is cross-block: each bullet
    folds onto the NEAREST body line sharing its baseline that starts deeper and
    within ``_MARKER_FOLD_MAX_GAP``. ``_build_paragraph`` reads the folded
    marker/body x-gap back as a hanging indent. (Numbered markers are inline in
    the body span already, so only bullets fold.)"""
    from pdfcore import comments as comments_module

    blocks = [
        [line for line in block.get("lines", ()) if line["spans"]]
        for block in comments_module.rawdict_without_annotations(page)["blocks"]
        if block.get("type") == 0
    ]
    bodies = [
        (bi, li, _line_baseline(line), line["bbox"][0])
        for bi, lines in enumerate(blocks)
        for li, line in enumerate(lines)
        if _line_rotation(line) == 0 and _line_marker_kind(line) is None
    ]
    merge_into: dict[tuple[int, int], dict] = {}  # (bi, li) body -> marker line
    remove: set[tuple[int, int]] = set()  # marker lines consumed
    claimed: set[tuple[int, int]] = set()
    for bi, lines in enumerate(blocks):
        for li, line in enumerate(lines):
            if _line_rotation(line) != 0:
                continue
            marker_kind = _line_marker_kind(line)
            if marker_kind is None:
                continue
            mbase, mx = _line_baseline(line), line["bbox"][0]
            m_right = line["bbox"][2]
            best = None
            for bbi, bli, bbase, bx0 in bodies:
                if (bbi, bli) in claimed:
                    continue
                gap = bx0 - mx
                aligned = abs(bbase - mbase) <= _MARKER_FOLD_BASELINE_TOL
                if marker_kind == "number" and bx0 - m_right > _ORDINAL_FOLD_MAX_GAP:
                    continue  # a padded table number column, not a marker gutter
                if aligned and 1.0 < gap <= _MARKER_FOLD_MAX_GAP:
                    if best is None or gap < best[0]:
                        best = (gap, bbi, bli)
            if best is not None:
                _, bbi, bli = best
                merge_into[(bbi, bli)] = line
                claimed.add((bbi, bli))
                remove.add((bi, li))
    out: list[list[dict]] = []
    for bi, lines in enumerate(blocks):
        folded = [
            _merge_lines(merge_into[(bi, li)], line) if (bi, li) in merge_into else line
            for li, line in enumerate(lines)
            if (bi, li) not in remove
        ]
        if folded:
            out.append(folded)
    return out


def _block_units(lines: list[dict]) -> list[list[int]]:
    """Split a block's line INDICES into paragraph-candidate units.

    A unit is a maximal run of consecutive HORIZONTAL lines (pitch grouping
    applies within it); every rotated/arbitrary-angle line stands alone —
    its baseline advance is not comparable to horizontal neighbours', and a
    CAD dimension label must never read as a line of the paragraph next to
    it.
    """
    units: list[list[int]] = []
    horizontal: list[int] = []
    for i, line in enumerate(lines):
        if _line_rotation(line) == 0:
            horizontal.append(i)
            continue
        if horizontal:
            units.append(horizontal)
            horizontal = []
        units.append([i])
    if horizontal:
        units.append(horizontal)
    return units


def paragraph_at(
    doc: pymupdf.Document,
    page_index: int,
    px: float,
    py: float,
    pad: float = 1.0,
    boundaries: Sequence[tuple[float, float, float, float]] = (),
) -> Paragraph | None:
    """The paragraph under an (unrotated) page point, or None.

    Seeded by the line containing the point, grown up/down within its dict
    block while the baseline pitch matches the block's dominant (median)
    pitch. Dict blocks over-group (headers + body); separate blocks (e.g.
    different table rows) are never merged; rotated lines stand alone.
    ``boundaries`` (insert-box bboxes) additionally keep a line inside an
    isolation region from joining lines outside it.
    """
    page = doc[page_index]
    embedded_by_font = _embedded_font_map(doc, page_index)
    strokes = _page_line_strokes(page)
    bounds = _normalize_boundaries(boundaries)
    # Hit-test in ORIGINAL block/line order — overlap ties (a box's line bbox
    # bleeding into a neighbour's) must resolve exactly as they always did.
    for lines in _folded_page_blocks(page):
        hit = None
        for line in lines:
            bx0, by0, bx1, by1 = line["bbox"]
            if bx0 - pad <= px <= bx1 + pad and by0 - pad <= py <= by1 + pad:
                hit = line
                break
        if hit is None:
            continue
        if _line_owned(hit, bounds):
            # A registered-box region IS one paragraph — page-wide, even when
            # MuPDF put its lines in different blocks (E10.7).
            region_lines, _plain = _partition_lines(page, bounds)
            region = _line_region(hit, bounds)
            return _build_paragraph(page_index, region_lines[region], embedded_by_font, strokes)
        kept = [line for line in lines if not _line_owned(line, bounds)]
        seed = kept.index(hit)
        unit = next(u for u in _block_units(kept) if seed in u)
        unit_lines = [kept[i] for i in unit]
        run = _pitch_run(unit_lines, unit.index(seed))
        return _build_paragraph(page_index, [kept[unit[j]] for j in run], embedded_by_font, strokes)
    return None


def _line_owned(line: dict, bounds: Sequence[tuple[tuple[float, ...], str]]) -> bool:
    """True when a line belongs to a registered-box region (the ONE ownership
    predicate — paragraph_at and _partition_lines must never disagree).
    ``bounds`` is the NORMALIZED ``[(rect, fingerprint)]`` list."""
    return bool(bounds) and _line_region(line, bounds) >= 0 and _line_rotation(line) == 0


def _partition_lines(
    page: pymupdf.Page,
    bounds: Sequence[tuple[tuple[float, ...], str]],
) -> tuple[dict[int, list[dict]], list[list[dict]]]:
    """Split the page's dict lines into region-owned and plain groups.

    ``bounds`` is the NORMALIZED ``[(rect, fingerprint)]`` list. Lines a
    registered box OWNS (``_line_region`` — content-aware, task 5) form that
    REGION's one paragraph, ordered by baseline, however MuPDF blocked them.
    Everything else stays grouped per original block for the geometric pitch
    flow. Rotated lines never join a region (boxes are inserted horizontal; a
    rotated stray keeps its own rules).
    """
    region_lines: dict[int, list[dict]] = {}
    plain_blocks: list[list[dict]] = []
    for lines in _folded_page_blocks(page):
        if not bounds:
            if lines:
                plain_blocks.append(lines)
            continue
        kept: list[dict] = []
        for line in lines:
            if _line_owned(line, bounds):
                region_lines.setdefault(_line_region(line, bounds), []).append(line)
            else:
                kept.append(line)
        if kept:
            plain_blocks.append(kept)
    for lines in region_lines.values():
        lines.sort(key=_line_baseline)
    return region_lines, plain_blocks


def paragraphs_on_page(
    doc: pymupdf.Document,
    page_index: int,
    boundaries: Sequence[tuple[float, float, float, float]] = (),
) -> list[Paragraph]:
    """Every paragraph on the page, in block/line order (U1).

    The same partition :func:`paragraph_at` samples pointwise: each dict
    block's lines split into units (consecutive horizontal runs; rotated
    lines singleton), and each unit into maximal uniform-pitch runs — so a
    point inside any returned paragraph hands ``paragraph_at`` an equal
    paragraph. (``_pitch_run`` grows to the same delta boundaries from any
    seed inside a run, which is what makes successive-seed partitioning
    consistent.) ``boundaries`` isolate inserted boxes identically both ways.
    """
    page = doc[page_index]
    embedded_by_font = _embedded_font_map(doc, page_index)
    strokes = _page_line_strokes(page)
    result: list[Paragraph] = []
    region_lines, plain_blocks = _partition_lines(page, _normalize_boundaries(boundaries))
    for region in sorted(region_lines):
        result.append(_build_paragraph(page_index, region_lines[region], embedded_by_font, strokes))
    for lines in plain_blocks:
        for unit in _block_units(lines):
            unit_lines = [lines[i] for i in unit]
            seed = 0
            while seed < len(unit_lines):
                run = _pitch_run(unit_lines, seed)
                result.append(
                    _build_paragraph(
                        page_index, [unit_lines[i] for i in run], embedded_by_font, strokes
                    )
                )
                seed = run[-1] + 1
    return result


def _line_baseline(line: dict) -> float:
    return line["spans"][0]["origin"][1]


# A joinable line advance must be at least this (pt). CAD exporters place a
# section label at EACH end of the section line as separate dict "lines" on
# ONE baseline (delta ~0) — those are horizontal fragments, never stacked
# paragraph lines, so near-zero (and negative/out-of-order) deltas always
# break a run.
_MIN_LINE_PITCH = 0.7


def _rect_area(rect: tuple[float, ...]) -> float:
    return max(0.0, rect[2] - rect[0]) * max(0.0, rect[3] - rect[1])


def normalize_box_text(s: str) -> str:
    """Collapse all whitespace (incl. the U+00A0 an embedded TTF can emit) to
    single spaces. THE shared normalizer for box ownership — `_line_region`
    (engine) and `DocumentView._box_for` (UI) must agree, so both go through
    this and `fingerprint_lineset`."""
    return " ".join(s.split())


def fingerprint_lineset(text: str) -> frozenset[str]:
    """A box fingerprint as a set of its NORMALIZED VISUAL lines. Ownership
    matches a line by WHOLE-LINE membership in this set (not substring), so a
    foreign line whose text merely appears inside the box's text is NOT
    absorbed — the 'Bank' under 'International Bank or Wire Fees' bug (task 5,
    2026-07-24). Callers store the box's actual laid-out visual lines
    ("\\n"-joined) so a wrapped box's own lines match exactly."""
    return frozenset(normalize_box_text(ln) for ln in text.split("\n") if ln.strip())


# Internal alias (the engine's ownership helpers read it under the short name).
_normalize_text = normalize_box_text


def _line_text(line: dict) -> str:
    """A rawdict line's text (its spans carry per-char ``chars``, no 'text')."""
    return _normalize_text(
        "".join(ch["c"] for span in line["spans"] for ch in span.get("chars", ()))
    )


def _line_region(line: dict, bounds: Sequence[tuple[tuple[float, ...], str]]) -> int:
    """Index of the isolation region (insert box) a line belongs to, or -1.

    ``bounds`` is the NORMALIZED ``[(rect, lineset)]`` list. A line is a
    candidate for every box whose rect contains its centre. Ownership then
    resolves by CONTENT (task 5): among the containing boxes, one whose visual
    lineset CONTAINS this line's whole text wins — so a box moved OVER other
    text never absorbs it, two overlapping boxes keep their own lines, and a
    foreign line whose text merely appears INSIDE the box's text (e.g. 'Bank'
    within 'International Bank or Wire Fees') is NOT grabbed. Ties (and
    fingerprint-less legacy boxes) fall back to the TIGHTEST containing rect. A
    fingerprinted box does NOT claim a foreign line under it (returns -1 -> the
    line stays in its normal dict-block paragraph).
    """
    bx0, by0, bx1, by1 = line["bbox"]
    cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
    containing = [
        i
        for i, (rect, _fp) in enumerate(bounds)
        if rect[0] <= cx <= rect[2] and rect[1] <= cy <= rect[3]
    ]
    if not containing:
        return -1
    text = _line_text(line)
    matches = [i for i in containing if text and text in bounds[i][1]]
    if matches:
        pool = matches
    else:
        # No content match: legacy (fingerprint-less) boxes still own by pure
        # geometry, but a fingerprinted box must not grab a line that isn't its
        # content.
        pool = [i for i in containing if not bounds[i][1]]
        if not pool:
            return -1
    return min(pool, key=lambda i: _rect_area(bounds[i][0]))


def _normalize_boundaries(
    boundaries: Sequence,
) -> list[tuple[tuple[float, ...], frozenset[str]]]:
    """Normalize the public ``boundaries`` arg to ``[(rect, lineset)]``.

    Accepts a bare rect (legacy — geometry-only isolation, empty lineset) OR
    a ``(rect, text)`` pair (task 5 — content-aware). A ``(rect, text)`` pair
    is a 2-tuple whose first element is itself a sequence; anything else is a
    bare 4-number rect. The fingerprint text becomes a SET of its normalized
    visual lines (whole-line matching — see ``fingerprint_lineset``).
    """
    norm: list[tuple[tuple[float, ...], frozenset[str]]] = []
    for entry in boundaries:
        if len(entry) == 2 and isinstance(entry[0], (tuple, list)):
            rect, text = entry
            norm.append((tuple(float(v) for v in rect), fingerprint_lineset(text)))
        else:
            norm.append((tuple(float(v) for v in entry), frozenset()))
    return norm


def _pitch_run(lines: list[dict], seed: int, regions: list[int] | None = None) -> list[int]:
    """Indices of the maximal uniform-pitch run of lines around ``seed``.

    Only REAL line advances (``>= _MIN_LINE_PITCH``) can join a run, and the
    reference pitch is the median of the real advances only — a block of
    mostly same-baseline fragments (a CAD title block's cell labels) must
    not drag the reference to zero and glue everything together. ``regions``
    (per-line isolation ids) additionally forbids joining lines across an
    isolation boundary — an inserted box never merges with its neighbours.
    """
    if len(lines) == 1:
        return [0]
    baselines = [_line_baseline(line) for line in lines]
    deltas = [baselines[i + 1] - baselines[i] for i in range(len(baselines) - 1)]
    real = sorted(d for d in deltas if d >= _MIN_LINE_PITCH)
    if not real:
        return [seed]  # no vertical rhythm in this block — lines stand alone
    ref = real[len(real) // 2]  # the block's dominant pitch

    def joins(i: int) -> bool:  # advance between line i and i+1
        if regions is not None and regions[i] != regions[i + 1]:
            return False
        delta = deltas[i]
        return delta >= _MIN_LINE_PITCH and abs(delta - ref) <= _PITCH_TOL

    lo = hi = seed
    while lo > 0 and joins(lo - 1):
        lo -= 1
    while hi < len(lines) - 1 and joins(hi):
        hi += 1
    return list(range(lo, hi + 1))


def _build_paragraph(
    page_index: int,
    lines: list[dict],
    embedded_by_font: dict[str, bool],
    strokes: Sequence[tuple[pymupdf.Point, pymupdf.Point]] = (),
) -> Paragraph:
    line_tuples = tuple(
        tuple(
            _span_from_raw(page_index, raw, embedded_by_font, _line_rotation(line), strokes)
            for raw in line["spans"]
        )
        for line in lines
    )
    spans = tuple(span for line in line_tuples for span in line)
    # rawdict spans carry no "text" key — rebuild from the spans we just made
    # (splitting for rules is disabled here anyway; text is char-identical).
    text = "\n".join("".join(s.text for s in line) for line in line_tuples)
    bbox = (
        min(s.bbox[0] for s in spans),
        min(s.bbox[1] for s in spans),
        max(s.bbox[2] for s in spans),
        max(s.bbox[3] for s in spans),
    )
    baselines = [_line_baseline(line) for line in lines]
    first_x = min(raw["origin"][0] for raw in lines[0]["spans"])
    first_origin = (first_x, baselines[0])

    # Dominant style by text length; uniform means every span matches it.
    def style_key(span: TextSpan) -> tuple:
        return (span.font, round(span.size, 1), span.color, span.flags)

    weights: dict[tuple, int] = {}
    for span in spans:
        weights[style_key(span)] = weights.get(style_key(span), 0) + len(span.text)
    dominant_key = max(weights, key=weights.get)  # type: ignore[arg-type]
    rep = next(s for s in spans if style_key(s) == dominant_key)
    uniform = all(style_key(s) == dominant_key for s in spans)

    if len(baselines) > 1:
        pitch = (baselines[-1] - baselines[0]) / (len(baselines) - 1)
    else:
        pitch = rep.size * 1.2
    return Paragraph(
        align=_detect_alignment(line_tuples),
        hang_indent=_hang_indent(line_tuples),
        page_index=page_index,
        text=text,
        bbox=bbox,
        first_origin=first_origin,
        pitch=pitch,
        spans=spans,
        font=rep.font,
        base14=rep.base14,
        size=rep.size,
        color=rep.color,
        flags=rep.flags,
        embedded=rep.embedded,
        uniform_style=uniform,
        lines=line_tuples,
    )


def merge_paragraphs(paras: Sequence[Paragraph]) -> Paragraph:
    """One editable unit from several fragments (E10.7, user request).

    Repaired bystander lines land in separate MuPDF blocks, so a paragraph a
    box was moved across can fragment into several editable zones. Merging
    builds the UNION paragraph — commit it through ``replace_paragraph_runs``
    (same text, offset 0) and the lines are re-inserted as one contiguous
    run, so extraction sees ONE block again (a physical repair, not display
    trickery).

    Horizontal text on one page only. Lines are ordered by baseline;
    same-baseline lines from different fragments are stitched into one line
    (x order). Pitch = median inter-line advance — fragments of one original
    paragraph keep their exact baselines; merging UNRELATED boxes with
    different spacing re-pitches them uniformly (lines move — that is what
    "merge into one paragraph" means).
    """
    if len(paras) < 2:
        raise ValueError("select at least two text boxes to merge")
    if len({p.page_index for p in paras}) != 1:
        raise ValueError("text boxes on different pages can't be merged")
    for para in paras:
        for span in para.spans:
            if span.rotation != 0:
                raise ValueError("only horizontal text boxes can be merged")

    raw_lines = sorted(
        (line for para in paras for line in para.lines if line),
        key=lambda ln: (min(s.origin[1] for s in ln), min(s.bbox[0] for s in ln)),
    )
    grouped: list[list[TextSpan]] = []
    for line in raw_lines:
        baseline = min(s.origin[1] for s in line)
        if grouped and abs(min(s.origin[1] for s in grouped[-1]) - baseline) <= 0.5:
            grouped[-1] = sorted([*grouped[-1], *line], key=lambda s: s.bbox[0])
        else:
            grouped.append(sorted(line, key=lambda s: s.bbox[0]))
    line_tuples = tuple(tuple(line) for line in grouped)
    spans = tuple(span for line in line_tuples for span in line)

    text = "\n".join("".join(s.text for s in line) for line in line_tuples)
    bbox = (
        min(s.bbox[0] for s in spans),
        min(s.bbox[1] for s in spans),
        max(s.bbox[2] for s in spans),
        max(s.bbox[3] for s in spans),
    )
    baselines = [min(s.origin[1] for s in line) for line in line_tuples]
    first_origin = (min(s.origin[0] for s in line_tuples[0]), baselines[0])

    def style_key(span: TextSpan) -> tuple:
        return (span.font, round(span.size, 1), span.color, span.flags)

    weights: dict[tuple, int] = {}
    for span in spans:
        weights[style_key(span)] = weights.get(style_key(span), 0) + len(span.text)
    dominant_key = max(weights, key=weights.get)  # type: ignore[arg-type]
    rep = next(s for s in spans if style_key(s) == dominant_key)
    uniform = all(style_key(s) == dominant_key for s in spans)

    # Pitch: the MEMBERS' OWN line spacing, never the gaps between the boxes
    # being merged. Four list items with 17 pt lines and 25 pt gaps used to
    # take the union median (25) — the re-lay was then TALLER than the boxes
    # it replaced and E9.4 refused the merge against the paragraph below
    # (user report, sample_lists.pdf page 2). Intra-member advances are what
    # "one paragraph" should be set at; only when every member is single-line
    # (nothing intra to measure) does the union median remain — which keeps
    # the fragment-repair case exact and the merge-two-labels case unchanged.
    intra: list[float] = []
    for para in paras:
        member_baselines = [min(s.origin[1] for s in line) for line in para.lines if line]
        intra.extend(
            d
            for d in (
                member_baselines[i + 1] - member_baselines[i]
                for i in range(len(member_baselines) - 1)
            )
            if d >= _MIN_LINE_PITCH
        )
    intra.sort()
    deltas = sorted(
        d
        for d in (baselines[i + 1] - baselines[i] for i in range(len(baselines) - 1))
        if d >= _MIN_LINE_PITCH
    )
    if intra:
        pitch = intra[len(intra) // 2]
    else:
        pitch = deltas[len(deltas) // 2] if deltas else rep.size * 1.2

    return Paragraph(
        align=_detect_alignment(line_tuples),
        page_index=paras[0].page_index,
        text=text,
        bbox=bbox,
        first_origin=first_origin,
        pitch=pitch,
        spans=spans,
        font=rep.font,
        base14=rep.base14,
        size=rep.size,
        color=rep.color,
        flags=rep.flags,
        embedded=rep.embedded,
        uniform_style=uniform,
        lines=line_tuples,
    )


# Clearance (pt) kept between a box's wrap width and the next obstacle to its
# right. The page's own right margin uses _PAGE_MARGIN, which matches what
# insert_new_runs already leaves for free-standing text.
_BOX_CLEARANCE = 4.0
_PAGE_MARGIN = 2.0


def _text_band(origin_y: float, size: float) -> tuple[float, float]:
    """A line's occupied vertical band from its baseline and size.

    The SAME convention the E9.4 growth-collision check uses, deliberately:
    the horizontal and the vertical guard must agree about what counts as
    overlapping text. Span BBOXES are the wrong measure here — they run the
    line's full ascender..descender height, and real documents set lines
    tighter than their font metrics (the sample quote's description lines
    overlap by 2.39 pt), so a bbox test lets the line ABOVE a box veto its
    width.
    """
    return origin_y - 0.8 * size, origin_y + 0.25 * size


def _under(rect: tuple[float, float, float, float], para: Paragraph) -> bool:
    """Whether a form box already lies over the paragraph's own text, so that
    keeping clear of it is no longer possible."""
    return any(
        rect[0] < s.bbox[2] and rect[2] > s.bbox[0] and rect[1] < s.origin[1] < rect[3]
        for s in para.spans
    )


def available_wrap_width(doc: pymupdf.Document, page_index: int, para: Paragraph) -> float:
    """How wide ``para`` may set text without printing over anything to its
    right (the honest wrap width for a user-INSERTED text box).

    An inserted box registers as wide as the glyphs first typed into it, and
    ``replace_paragraph_runs`` falls back to the paragraph's own bbox, so
    re-editing such a box wraps at the width of whatever was typed the first
    time: adding one word manufactures a second line, and the E9.4
    growth-collision check then refuses the edit outright. This measures the
    room the box actually has instead.

    From the paragraph's left edge to the nearest obstacle on its right — any
    other text span or image whose vertical band overlaps one of the
    paragraph's own line bands — less a small clearance, capped by the page's
    right margin. Bands come from :func:`_text_band`, not from bboxes.

    The result is FLOORED at the paragraph's own ink width: never return less
    than the text already occupies, or the next commit would re-wrap text that
    was fitting perfectly (the same class of bug the wrap grace exists for). So
    a box that is already wider than its surroundings allow keeps its width and
    gains nothing, and E9.4 still refuses to grow it, which is honest — there
    really is no room.

    The CALLER decides who gets this: the UI applies it only to paragraphs a
    registered box owns. A pre-existing document paragraph has a real column
    width, and widening that would re-wrap real documents.
    """
    from pdfcore import forms as forms_module
    from pdfcore import imageedit as imageedit_module

    x0 = para.bbox[0]
    ink = max(0.0, para.bbox[2] - x0)
    page = doc[page_index]
    page_w = page.rect.width
    if page.rotation % 180 == 90:  # unrotated bounds (the space we insert in)
        page_w = page.rect.height
    limit = max(0.0, page_w - _PAGE_MARGIN - x0)

    bands = [_text_band(span.origin[1], span.size) for span in para.spans] or [
        (para.bbox[1], para.bbox[3])
    ]

    def overlaps(top: float, bottom: float) -> bool:
        return any(top < b_bot and bottom > b_top for b_top, b_bot in bands)

    members = set(para.spans)
    for span in extract_spans(doc, page_index):
        if span in members or not span.text.strip():
            continue
        # A ROTATED obstacle is measured by its bbox: the baseline band is a
        # horizontal-text rule, and a quarter-turn CAD dimension label really
        # does occupy its whole (tall) box, so the band would under-detect it.
        top, bottom = (
            _text_band(span.origin[1], span.size)
            if span.rotation == 0
            else (span.bbox[1], span.bbox[3])
        )
        if not overlaps(top, bottom):
            continue
        if span.bbox[0] > x0:
            limit = min(limit, span.bbox[0] - x0 - _BOX_CLEARANCE)
        elif span.bbox[2] > x0:
            # The obstacle STRADDLES the box's left edge — the box was placed
            # ON a wider line. No widening past the box's own ink is safe
            # (any new territory is that line's remaining text), so cap at
            # the ink, which is exactly the pre-BW wrap. An obstacle entirely
            # LEFT of the box (bbox[2] <= x0, the label-beside-a-value row)
            # never caps rightward growth.
            limit = min(limit, ink)
    boxes = [r for r in forms_module.box_rects(doc, page_index) if not _under(r, para)]
    for ix0, iy0, ix1, iy1 in [
        *(image.bbox for image in imageedit_module.images_on_page(doc, page_index)),
        *boxes,
    ]:
        # Images deliberately keep the bbox[0] > x0 rule WITHOUT a straddle
        # cap: a box placed ON an image is a label on a diagram, the image is
        # its background, and capping to ink would re-refuse the very growth
        # this function exists to allow. Only an image that STARTS to the
        # box's right is an obstacle to stop before.
        if ix0 > x0 and ix1 > ix0 and overlaps(iy0, iy1):
            limit = min(limit, ix0 - x0 - _BOX_CLEARANCE)
    return max(ink, limit)


def replace_paragraph_text(
    doc: pymupdf.Document,
    page_index: int,
    para: Paragraph,
    new_text: str,
    *,
    fill: tuple[float, float, float] | bool = False,
    offset: tuple[float, float] = (0.0, 0.0),
    style: TextStyle | None = None,
    width: float | None = None,
    align: str | None = None,
) -> ParagraphReplaceResult:
    """Replace a whole paragraph: band-redact every member span, then
    re-insert the new text wrapped WITHIN the paragraph's own box.

    Line pitch is reproduced from the original and the first baseline is
    pinned to the original first line's. ``\\n`` in ``new_text`` is a hard
    break; long lines wrap to the paragraph width. The box GROWS to fit:
    first a ~2% width bump (absorbs substituted-font metric drift — an
    original full-width line can re-measure a hair wider and would otherwise
    spuriously wrap, which is what broke same-text moves), then downward
    line-by-line for genuinely longer text (``resized=True`` in the result so
    the UI can mention it). Growth into OCCUPIED space is refused (E9.4) —
    see ``replace_paragraph_runs``. Text that cannot fit even after maximal
    growth raises ValueError, BEFORE any mutation. Mixed-style paragraphs
    are replaced in the DOMINANT style — ``uniform_style=False`` in the
    result tells the UI to warn (a MOVE of a mixed paragraph flattens it
    too).

    ``offset`` translates the re-insertion box (unrotated page points) —
    passing the paragraph's own text with an offset MOVES it. The translated
    box is clamped to stay on the page. ``align`` overrides the paragraph's
    DETECTED justification (``None`` reproduces it — see
    ``replace_paragraph_runs``).
    """
    new_text = new_text.replace("\r\n", "\n").replace("\r", "\n")
    if style is None:  # automatic matching of the paragraph's dominant style
        style = TextStyle(code=para.base14 or "helv", size=para.size, color=para.color)
        exact_font = para.base14 is not None and not para.embedded
        pitch = para.pitch
    else:  # explicit user style; pitch scales with a size change
        exact_font = True
        pitch = para.pitch * (style.size / para.size) if para.size > 0 else para.pitch
    runs = [StyledRun(new_text, style)] if new_text else []
    return replace_paragraph_runs(
        doc,
        page_index,
        para,
        runs,
        fill=fill,
        offset=offset,
        width=width,
        pitch=pitch,
        exact_font=exact_font,
        align=align,
    )


# Wrap-width grace: ~2% (min 2pt). An originally full-width line re-measured
# with OUR font resolution can come out a hair wider than the recorded box —
# without the grace it spuriously wraps (this broke same-text moves).
_GROW_WIDTH_FACTOR = 0.02


def replace_paragraph_runs(
    doc: pymupdf.Document,
    page_index: int,
    para: Paragraph,
    runs: list[StyledRun],
    *,
    fill: tuple[float, float, float] | bool = False,
    offset: tuple[float, float] = (0.0, 0.0),
    width: float | None = None,
    pitch: float | None = None,
    exact_font: bool = True,
    align: str | None = None,
    hang: float | None = None,
    indent: float = 0.0,
    blocks: Sequence[ListBlock | None] | None = None,
) -> ParagraphReplaceResult:
    """Replace a paragraph with RICH runs, laid out by the engine (E9).

    Selection-level styling: each run carries its own TextStyle (bold words,
    coloured/underlined stretches, per-character super/subscript). The engine
    word-wraps to the paragraph width (or ``width``), pins the first baseline
    to the original's (+``offset``), keeps the original pitch, and draws
    underlines from the computed layout. Because every baseline and x-offset
    is placed explicitly with ``insert_text``, none of the ``insert_textbox``
    page-state metric problems apply (the old calibration probe is gone).

    The text grows DOWNWARD when it needs more lines than the original box
    (``resized=True``); at the page bottom it slides up; text that cannot fit
    the page raises BEFORE any mutation. Growth is allowed only into BLANK
    space: an in-place edit (``offset == 0``) whose extra lines would land on
    text OUTSIDE the paragraph is refused pre-mutation (E9.4 — on the real
    quote the next table row sits exactly one pitch below, so a line break
    added mid-paragraph printed the spilled line straight over it). Deliberate
    MOVES (``offset != 0``) keep their place-anywhere semantics — the user is
    watching the rubber band. ``exact_font`` is reporting-only (the caller
    knows whether its font choices were honoured).

    ``align`` ("left" / "center" / "right") is the user's explicit
    justification, applied within the paragraph's own box; ``None`` keeps the
    justification DETECTED from the original lines (``para.align``), which is
    what a move, a merge or a plain edit wants — nothing re-justifies itself
    behind the user's back.

    Rotated text is refused here (BEFORE any mutation): rotated lines are
    singleton paragraphs by construction, and the UI edits them through the
    single-span path, which re-inserts with the rotation preserved.
    """
    if any(span.rotation != 0 for span in para.spans):
        raise ValueError("rotated text is edited as a single line, not a paragraph")
    # Resolve embedded-font intents to concrete fonts FIRST: the growth-collision
    # pre-flight (E9.4) and the fit check both read the laid-out lines, and a
    # helv substitute for an embedded font measures wider — it manufactured
    # phantom wrap lines that failed those checks on unchanged Word-export text.
    runs, font_fallback = _resolve_embed_runs(doc, page_index, runs)
    align_val = para.align if align is None else _check_align(align)
    pitch_val = pitch if pitch is not None else para.pitch
    wrap = max(20.0, width if width is not None else (para.bbox[2] - para.bbox[0]))
    # Hanging indent (list L1/L2). A folded bullet item keeps its ORIGINAL marker
    # span (a symbol-font bullet does not round-trip through insert_text — it has
    # no Unicode cmap entry) and redacts + re-lays only the BODY at box-left +
    # hang; the leading marker is split off the runs so it is not laid out twice.
    # ``hang`` OVERRIDES the detected indent (make_list creates a list item;
    # None keeps it). Disabled only on a MOVE: a kept bullet must not stay behind
    # while the body translates, so a moved item degrades to plain (marker
    # inline). A width change (box resize) keeps the hang. ``indent`` shifts the
    # whole item's box-left (L4 increase/decrease indent) and forces the marker
    # to be DRAWN at the new position (the kept-glyph span cannot be moved).
    in_place = offset == (0.0, 0.0)
    if not any(run.text.strip() for run in runs):
        blocks = None  # everything was deleted: its bullet or number goes too
    if blocks is not None:
        # Block mode (list v2): per-block markers, indents and hanging
        # indents are laid out by _layout_block_runs with fragment x-offsets
        # pre-baked, so the shared machinery below (fit, collision, insert,
        # bbox) runs with hang 0 and no justification shift. List boxes are
        # left-set; the v1 single-hang/kept-span path never engages.
        hang = 0.0
        marker_runs, body_runs, keep_span = None, runs, None
        align_val = "left"
        specs = paragraph_blocks(para)
        if width is None:
            # The box widens by the DIFFERENCE between the new and existing
            # marker gutters: converting plain text adds the gutter once so
            # the body does not spuriously wrap behind the marker, while
            # re-committing an existing list adds nothing (no width creep),
            # and an explicit ``width`` (a user drag) always wins.
            grown = _blocks_gutter(runs, blocks) - _specs_gutter(specs)
            wrap = max(20.0, wrap + max(0.0, grown))
        body_wrap = wrap
        lines = _layout_block_runs(
            runs, blocks, wrap, slack=_GROW_WIDTH_FACTOR, list_offset=_list_offset(para, specs)
        )
    else:
        detected_hang = para.hang_indent if in_place else 0.0
        hang = detected_hang if hang is None else (hang if in_place else 0.0)
        marker_runs = None
        body_runs = runs
        if hang > 0:
            marker_runs, body_runs = _split_marker_runs(runs)
            if marker_runs is None:  # no leading marker in the runs — plain paragraph
                hang, body_runs = 0.0, runs
        # KEEP an existing folded bullet's original span (preserve its exact
        # symbol glyph) when editing it in place; a CREATED marker (no such
        # span, a numbered marker, or an INDENT that moves the whole item) is
        # DRAWN instead.
        keep_span = (
            para.spans[0]
            if (
                marker_runs is not None
                and indent == 0.0
                and para.hang_indent > 0
                and para.spans
                and is_bullet_only(para.spans[0].text)
            )
            else None
        )
        body_wrap = max(20.0, wrap - hang)
        lines = _layout_runs(body_runs, body_wrap * (1.0 + _GROW_WIDTH_FACTOR) + 2.0)
    while lines and not lines[-1]:
        lines.pop()  # trailing empty lines add height but render nothing
    has_text = any(frag.text.strip() for line in lines for frag in line)

    page = doc[page_index]
    page_w, page_h = page.rect.width, page.rect.height
    if page.rotation % 180 == 90:  # unrotated bounds (the space we insert in)
        page_w, page_h = page_h, page_w

    resized = False
    if has_text:
        max_size = max(
            (frag.style.size for line in lines for frag in line if frag.text.strip()),
            default=11.0,
        )
        ascent, descent = 1.1 * max_size, 0.35 * max_size
        needed = ascent + (len(lines) - 1) * pitch_val + descent
        if needed > page_h + 0.5:  # pre-flight: nothing mutated yet
            raise ValueError("The replacement text does not fit the paragraph box — shorten it.")
        origin_x = min(max(para.bbox[0] + offset[0] + indent, 0.0), max(0.0, page_w - wrap))
        first_baseline = para.first_origin[1] + offset[1]

        def line_shift(line: list[_Fragment]) -> float:
            """Justification x-shift (E9.6): right/centre-aligned paragraphs
            keep their right edge / midpoint within the box. Measured against
            the BODY width (the box minus any hanging indent)."""
            if not line:
                return 0.0
            return _align_shift(align_val, body_wrap, line[-1].x + line[-1].width)

        # Clamp onto the page: ascender room at the top, slide up at the bottom.
        lowest_first = page_h - descent - (len(lines) - 1) * pitch_val
        first_baseline = max(ascent, min(first_baseline, lowest_first))
        original_bottom = para.bbox[3] + offset[1] + 1.0
        resized = (first_baseline + (len(lines) - 1) * pitch_val + descent) > original_bottom + 0.25

        # Growth collision pre-flight (E9.4). New lines may claim baselines
        # OUTSIDE the original strip (below it, or above when slid up at the
        # page bottom). Blank space is fine; landing on text that is NOT part
        # of this paragraph would print straight over it, so that is refused
        # before any mutation. Only for in-place edits — a MOVE (offset != 0)
        # is deliberate placement.
        if offset == (0.0, 0.0):
            orig_first = para.first_origin[1]
            orig_last = max(s.origin[1] for s in para.spans)
            tol = 0.35 * pitch_val
            outside = [
                (first_baseline + i * pitch_val, line)
                for i, line in enumerate(lines)
                if line
                and not (orig_first - tol <= first_baseline + i * pitch_val <= orig_last + tol)
            ]
            if outside:
                from pdfcore import forms as forms_module

                members = set(para.spans)
                occupied = [
                    (o.bbox[0], o.origin[1] - 0.8 * o.size, o.bbox[2], o.origin[1] + 0.25 * o.size)
                    for o in extract_spans(doc, page_index)
                    if o not in members and o.text.strip()
                ]
                occupied += [
                    r for r in forms_module.box_rects(doc, page_index) if not _under(r, para)
                ]
                for o_left, o_top, o_right, o_bot in occupied:
                    for b, line in outside:
                        size = max(f.style.size for f in line)
                        x0 = origin_x + hang + line_shift(line) + line[0].x
                        x1 = origin_x + hang + line_shift(line) + line[-1].x + line[-1].width
                        if (
                            b - 0.8 * size < o_bot
                            and b + 0.25 * size > o_top
                            and x0 < o_right
                            and x1 > o_left
                        ):
                            raise ValueError(
                                "The edited text needs more lines than the paragraph "
                                "box has, and the space it would grow into is already "
                                "occupied by other text or a form box — shorten the "
                                "text or remove a line break."
                            )

    from pdfcore import comments as comments_module
    from pdfcore import links as links_module

    # A kept bullet marker (list L1) is NOT redacted — only the body spans.
    redact_spans = [span for span in para.spans if span is not keep_span]
    bands = [_redact_band(span) for span in redact_spans]
    member_bboxes = [span.bbox for span in redact_spans]
    foreign = _capture_foreign_spans(doc, page_index, bands, member_bboxes)
    moved = (para.bbox, offset[0], offset[1]) if offset != (0.0, 0.0) else None
    comment_guard = comments_module.guard(doc, page_index, moved=moved)
    link_guard = links_module.guard(doc, page_index, moved=moved)
    check = _removal_check(page, redact_spans, foreign)
    for band in bands:
        page.add_redact_annot(band, fill=fill)
    _apply_text_only_redactions(page)
    check.verify(page)
    _repair_foreign_spans(doc, page_index, foreign, member_bboxes)
    _remove_member_rules(page, redact_spans)
    comment_guard.restore()
    link_guard.restore()
    new_bbox = None
    if has_text:
        for i, line in enumerate(lines):
            _insert_line(
                page, origin_x + hang + line_shift(line), first_baseline + i * pitch_val, line
            )
        # A KEPT bullet marker survives the redaction (its span is excluded),
        # preserving the exact symbol glyph. A CREATED marker (L2 make_list, or a
        # numbered marker) has no such span and is DRAWN at the box left.
        ink_right = 0.0
        if marker_runs is not None and keep_span is None:
            marker_lines = _layout_runs(marker_runs, None)
            if marker_lines and marker_lines[0]:
                _insert_line(page, origin_x, first_baseline, marker_lines[0])
                ink_right = marker_lines[0][-1].x + marker_lines[0][-1].width
        # The box rect hugs the laid-out INK, never the wrap width. The rect is
        # what box ownership hit-tests against (``_line_region`` / ``_box_for``),
        # and the wrap width is now the room the box HAS rather than the width
        # of its text (see available_wrap_width) — reporting the wrap would
        # register a page-wide rect around three words and inflate what the box
        # claims. An unbreakable word that overflows the wrap widens the ink
        # honestly.
        ink_right = max(
            ink_right,
            max(
                (hang + line_shift(line) + line[-1].x + line[-1].width for line in lines if line),
                default=0.0,
            ),
        )
        new_bbox = (
            origin_x,
            first_baseline - ascent,
            origin_x + ink_right,
            first_baseline + (max(len(lines), 1) - 1) * pitch_val + descent,
        )
    visual = _visual_line_texts(lines)
    if blocks is not None and new_bbox is not None:
        # Block mode fingerprints must be what the page RE-EXTRACTS, not the
        # layout's own text: MuPDF folds a same-baseline marker fragment onto
        # its body line with its own spacing, and a fingerprint that misses
        # is a box that owns nothing (the v1 L2 bug). ``origins`` restricts
        # the read to the lines just drawn.
        origins = [
            (origin_x + line[0].x, first_baseline + i * pitch_val)
            for i, line in enumerate(lines)
            if line
        ]
        visual = lines_in_box(doc, page_index, new_bbox, origins)
    return ParagraphReplaceResult(
        inserted=has_text,
        used_font=_dominant_label(runs),
        exact_font=exact_font,
        uniform_style=para.uniform_style,
        resized=resized,
        new_bbox=new_bbox,
        visual_lines=visual,
        font_fallback=font_fallback,
    )


# The hanging indent (pt) a created BULLETED list item gets: the gap from the
# marker to the body. Matches the samples' ~18 pt so created and imported lists
# look the same. Numbered items stay inline (no hang — a later refinement).
_LIST_HANG = 18.0
LIST_KINDS = ("bullet", "number")


def _line_runs(
    line: tuple[TextSpan, ...],
    skip: TextSpan | None = None,
    strip: int = 0,
) -> list[StyledRun]:
    """Rich runs for ONE visual line's spans — per-span styles, embedded-font
    intents and drawn rules preserved (the same conversion moves use).

    ``skip`` drops a separate marker span; ``strip`` drops that many leading
    characters (an INLINE marker) off the front of the line's text."""
    runs: list[StyledRun] = []
    codes = _BASE14_CODES["helv"]
    remaining = strip
    for span in line:
        if span is skip:
            continue
        reuse = span.embedded and map_font_to_base14(span.font, span.flags) is None
        idx = (1 if span.flags & FLAG_BOLD else 0) + (2 if span.flags & FLAG_ITALIC else 0)
        segments = getattr(span, "rule_segments", None) or (
            (span.text, span.underline, span.strike),
        )
        for text, underline, strike in segments:
            if remaining:
                take = min(remaining, len(text))
                text = text[take:]
                remaining -= take
                if not text:
                    continue
            runs.append(
                StyledRun(
                    text,
                    TextStyle(
                        code=span.base14 or codes[idx],
                        size=span.size,
                        color=span.color,
                        underline=underline,
                        strike=strike,
                        embed_name=span.font if reuse else None,
                    ),
                )
            )
    return runs


@dataclass(frozen=True)
class BlockSpec:
    """One logical block of a paragraph/box as READ off the page (list v2).

    The read-side counterpart of :class:`ListBlock`: :func:`paragraph_blocks`
    splits a paragraph's visual lines into these, and the rebuild ops /
    editor seeding consume them. ``marker`` is the literal marker text as it
    appears (``""`` for a plain block); ``marker_span`` is a SEPARATE marker
    span to drop on rebuild (a folded/committed bullet or number), while
    ``marker_chars`` counts INLINE marker characters to strip from the first
    line's text instead."""

    kind: str | None
    level: int
    ordinal: int | None
    marker: str
    lines: tuple[tuple[TextSpan, ...], ...]
    marker_span: TextSpan | None = None
    marker_chars: int = 0


def _marker_only(span: TextSpan) -> ListMarker | None:
    """The marker when ``span`` is NOTHING BUT a list marker, else None."""
    stripped = span.text.strip()
    if not stripped:
        return None
    mk = leading_marker(stripped)
    if mk is not None and mk.end >= len(stripped):
        return mk
    return None


# paragraph_blocks line classifications (internal).
_PLAIN, _MARKER = 0, 1


def _marker_style_level(mk: ListMarker) -> int | None:
    """The indent level a marker's own STYLE implies, or ``None``.

    Our committed markers encode their level (• ◦ ▪ and 1. a. i.), and the
    box's leftmost ink IS its shallowest marker, so geometry alone cannot
    tell an indented-only box from a level-0 one (found by probe: indenting
    an item then re-reading it reported level 0 and an outdent wrongly
    unlisted it). Bullets map by glyph; numbers by ordinal family. A lone
    "i." parses as alpha (level 1) rather than roman (level 2) — the same
    ambiguity Word has; siblings ("ii.") resolve their cluster upward."""
    if mk.kind == "bullet":
        try:
            return ("•", "◦", "▪").index(mk.text)
        except ValueError:
            return None
    return {"decimal": 0, "alpha": 1, "roman": 2}.get(mk.kind)


def paragraph_blocks(para: Paragraph) -> list[BlockSpec]:
    """Split a paragraph's visual lines into logical list/plain blocks.

    - A line whose FIRST span is a lone marker with body text sitting deeper
      on the same line starts a list block (a folded imported bullet, or a
      v2-committed marker fragment) — strong geometric evidence, always
      accepted.
    - A line whose text STARTS with a marker (inline — an imported Word
      number, or v1-committed output) starts a list block only with
      corroboration: another marker line in the paragraph, a continuation
      line hanging under it, or the paragraph's own detected hang. A lone
      "1990 was a good year." stays prose.
    - A non-marker line deeper than the current list block's marker is that
      block's continuation; otherwise it is plain. Consecutive plain lines
      group by the reflow classifier's full-width heuristic so wrapped prose
      stays one block.

    Levels derive from each marker's x against the box left in
    ``LIST_INDENT_STEP`` steps.
    """
    lines = [ln for ln in para.lines if any(s.text.strip() for s in ln)]
    if not lines:
        return []
    box_left = para.bbox[0]
    box_right = max(max(s.bbox[2] for s in ln) for ln in lines)

    # Pass 1: classify each line.
    infos: list[dict] = []
    for line in lines:
        spans = [s for s in line if s.text.strip()]
        first = spans[0]
        info = {"line": line, "x0": first.bbox[0], "kind": _PLAIN}
        mk = _marker_only(first)
        body = [s for s in spans[1:] if s.bbox[0] > first.bbox[0] + 1.0]
        if mk is not None and body:
            info.update(
                kind=_MARKER,
                list_kind="bullet" if mk.kind == "bullet" else "number",
                marker=mk,
                marker_span=first,
                marker_chars=0,
                separate=True,
            )
        else:
            mk2 = leading_marker(first.text)
            if mk2 is not None and mk2.end < len(first.text):
                info.update(
                    kind=_MARKER,
                    list_kind="bullet" if mk2.kind == "bullet" else "number",
                    marker=mk2,
                    marker_span=None,
                    marker_chars=mk2.end,
                    separate=False,
                )
        infos.append(info)

    # Pass 2: inline NUMBER markers need corroboration (see docstring).
    marker_count = sum(1 for i in infos if i["kind"] == _MARKER)
    for idx, info in enumerate(infos):
        if info["kind"] != _MARKER or info["separate"] or info["list_kind"] == "bullet":
            continue
        follower_hangs = (
            idx + 1 < len(infos)
            and infos[idx + 1]["kind"] == _PLAIN
            and infos[idx + 1]["x0"] > info["x0"] + 6.0
        )
        if marker_count < 2 and not follower_hangs and para.hang_indent == 0:
            info["kind"] = _PLAIN  # demoted: a sentence that starts with "1."

    # Pass 2.5: marker LEVELS. Geometry gives the relative structure (x steps
    # of LIST_INDENT_STEP against the SHALLOWEST marker); the shallowest
    # cluster's own marker style supplies the base level, because the box's
    # leftmost ink is that marker — see _marker_style_level.
    marker_infos = [i for i in infos if i["kind"] == _MARKER]
    if marker_infos:
        base_x = min(i["x0"] for i in marker_infos)
        base_styles = [
            _marker_style_level(i["marker"])
            for i in marker_infos
            if i["x0"] - base_x < LIST_INDENT_STEP / 2
        ]
        base_level = max((s for s in base_styles if s is not None), default=0)
        for info in marker_infos:
            info["level"] = base_level + max(0, round((info["x0"] - base_x) / LIST_INDENT_STEP))

    # Pass 3: group into blocks.
    specs: list[BlockSpec] = []
    current: dict | None = None  # an open block being accumulated

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        mk = current.get("marker")
        specs.append(
            BlockSpec(
                kind=current.get("list_kind"),
                level=current["level"],
                # At the block's level, not the raw parse: "i." is alpha 9 AND
                # roman 1, and only the rung can say which (the ix/x/xi bug).
                ordinal=ordinal_at_level(mk, current["level"]) if mk is not None else None,
                marker=mk.text if mk is not None else "",
                lines=tuple(current["lines"]),
                marker_span=current.get("marker_span"),
                marker_chars=current.get("marker_chars", 0),
            )
        )
        current = None

    def _prev_line_fills(block: dict) -> bool:
        """Whether the block's last line runs to the box's right edge — the
        soft-wrap signal. Word wraps an item's overflow to the CONTAINER
        left, not the hang (the real sample's '…flag to Dar / us.'), so a
        continuation can sit at the marker indent; the full-width previous
        line is what marks it as a wrap rather than a new paragraph."""
        prev = block["lines"][-1]
        prev_right = max(s.bbox[2] for s in prev)
        size = max((s.size for s in prev if s.text.strip()), default=11.0)
        return prev_right >= box_right - _WRAP_FULL_SLACK_EM * size

    for info in infos:
        if info["kind"] == _MARKER:
            flush()
            current = dict(info, lines=[info["line"]])
            continue
        if (
            current is not None
            and current.get("list_kind") is not None
            and (info["x0"] >= current["x0"] + 6.0 or _prev_line_fills(current))
        ):
            current["lines"].append(info["line"])  # hanging (or wrapped) continuation
            continue
        # Plain line: join wrapped prose onto the open plain block, else start
        # a new one (same full-width heuristic as logical_line_groups).
        if current is not None and current.get("list_kind") is None:
            prev = current["lines"][-1]
            prev_right = max(s.bbox[2] for s in prev)
            size = max((s.size for s in prev if s.text.strip()), default=11.0)
            wide = box_right - box_left >= _MIN_REFLOW_WIDTH
            if wide and prev_right >= box_right - _WRAP_FULL_SLACK_EM * size:
                current["lines"].append(info["line"])
                continue
        flush()
        current = {"list_kind": None, "level": 0, "x0": info["x0"], "lines": [info["line"]]}
    flush()
    return specs


def _spec_body_runs(spec: BlockSpec) -> list[StyledRun]:
    """A block's BODY as rich runs: marker dropped, continuation lines joined
    as soft wraps (the body re-wraps to the new layout width)."""
    runs: list[StyledRun] = []
    for j, line in enumerate(spec.lines):
        line_runs = _line_runs(
            line,
            skip=spec.marker_span if j == 0 else None,
            strip=spec.marker_chars if j == 0 else 0,
        )
        if not line_runs:
            continue
        if runs:
            runs.append(StyledRun(" ", runs[-1].style))
        runs.extend(line_runs)
    return runs


def own_bullets(specs: Sequence[BlockSpec]) -> dict[int, str]:
    """The bullet the paragraph itself uses at each level, so that an edit does
    not swap a ➢ for our own •. A "·" is how our bullet reads back without a
    marker font, so that one is ours."""
    return {
        spec.level: spec.marker
        for spec in reversed(specs)
        if spec.kind == "bullet" and spec.marker not in ("", "·")
    }


def _rebuild_blocks(
    doc: pymupdf.Document,
    page_index: int,
    para: Paragraph,
    specs: list[BlockSpec],
    new_fmt: list[tuple[str | None, int]],
    *,
    start_ordinal: int = 1,
    align: str | None = None,
) -> ParagraphReplaceResult:
    """Re-lay ``para`` with each block reformatted per ``new_fmt`` — the shared
    engine of :func:`set_list_style` and :func:`indent_list_item`.

    All-plain output takes the ordinary paragraph path (justification
    preserved); any list block switches to block layout, with numbered
    markers renumbered per level (deeper counters reset when a shallower
    item appears; level-0 numbering starts at ``start_ordinal`` so a
    multi-selection numbers across boxes)."""
    if all(kind is None for kind, _level in new_fmt):
        runs: list[StyledRun] = []
        for i, spec in enumerate(specs):
            if i:
                runs.append(StyledRun("\n", runs[-1].style if runs else TextStyle()))
            runs.extend(_spec_body_runs(spec))
        return replace_paragraph_runs(doc, page_index, para, runs, hang=0.0, align=align)

    runs = []
    blocks: list[ListBlock] = []
    counters: dict[int, int] = {}
    for i, (spec, (kind, level)) in enumerate(zip(specs, new_fmt, strict=True)):
        if i:
            runs.append(StyledRun("\n", runs[-1].style if runs else TextStyle()))
        runs.extend(_spec_body_runs(spec))
        if kind is None:
            blocks.append(ListBlock(None, 0))
            continue
        if kind == "number":
            for deeper in [lv for lv in counters if lv > level]:
                counters.pop(deeper)
            ordinal = counters.get(level, (start_ordinal - 1) if level == 0 else 0) + 1
            counters[level] = ordinal
        else:
            ordinal = 1
        blocks.append(ListBlock(kind, level, marker_text(kind, level, ordinal)))
    # No explicit width: the engine widens the box by the marker-gutter
    # DIFFERENCE itself (plain -> list grows once, re-formatting never creeps).
    return replace_paragraph_runs(doc, page_index, para, runs, blocks=blocks, align=align)


def paragraph_runs_blocks(
    para: Paragraph,
) -> tuple[list[StyledRun], list[ListBlock] | None]:
    """The runs + list blocks that re-lay ``para`` exactly AS IT IS.

    What a box MOVE, group offset, duplicate or merge feeds the runs ops so
    a LIST box travels as the same list (markers redrawn from structure at
    the new position) instead of degrading to inline marker text with no
    hang. ``(_, None)`` for a plain paragraph — the caller then uses its own
    plain conversion and the ops' non-block path, byte-identical to before.
    Page numbering is preserved VERBATIM (each block's own ordinal as read),
    so moving the "3." item of a split list does not renumber it to "1.".
    """
    specs = paragraph_blocks(para)
    if not any(spec.kind is not None for spec in specs):
        return [], None
    runs: list[StyledRun] = []
    blocks: list[ListBlock] = []
    for i, spec in enumerate(specs):
        if i:
            runs.append(StyledRun("\n", runs[-1].style if runs else TextStyle()))
        runs.extend(_spec_body_runs(spec))
        if spec.kind is None:
            blocks.append(ListBlock(None, 0))
        else:
            marker = marker_text(spec.kind, spec.level, spec.ordinal or 1)
            if spec.kind == "bullet" and spec.marker not in ("", "·"):
                marker = spec.marker
            blocks.append(ListBlock(spec.kind, spec.level, marker))
    return runs, blocks


def set_list_style(
    doc: pymupdf.Document,
    page_index: int,
    para: Paragraph,
    kind: str | None,
    *,
    ordinal: int = 1,
    align: str | None = None,
) -> ParagraphReplaceResult:
    """Convert a paragraph's blocks to/from list items (list v2).

    ``kind`` ``"bullet"``/``"number"`` formats EVERY block of the paragraph
    as that kind (existing levels preserved, markers regenerated with real
    glyphs, numbered items renumbered from ``ordinal``); ``None`` strips all
    list formatting back to plain text. Markers on the page stay literal
    text (Option B) — this re-derives the structure and rewrites it."""
    if kind is not None and kind not in LIST_KINDS:
        raise ValueError(f"list kind must be one of {LIST_KINDS} or None, not {kind!r}")
    specs = paragraph_blocks(para)
    if not specs:
        raise ValueError("nothing to format")
    if kind is None:
        fmt: list[tuple[str | None, int]] = [(None, 0) for _ in specs]
    else:
        fmt = [(kind, spec.level if spec.kind is not None else 0) for spec in specs]
    return _rebuild_blocks(doc, page_index, para, specs, fmt, start_ordinal=ordinal, align=align)


_ORIGIN_TOL = 0.75  # pt, matching a re-extracted line back to a drawn one


def lines_in_box(
    doc: pymupdf.Document,
    page_index: int,
    rect: tuple[float, float, float, float],
    origins: Sequence[tuple[float, float]] = (),
) -> tuple[str, ...]:
    """The page's OWN text for the lines a caller drew inside ``rect``.

    A box-registry fingerprint AS IT WILL RE-EXTRACT — which is not what the op
    that wrote the text can REPORT. A bulleted list item is the case in point:
    the layout draws ``"• "`` as its own span and knows only the BODY lines,
    but MuPDF folds that marker span onto the front of the first body line and
    helv renders U+2022 as U+00B7, so the extracted line reads ``"·Item text"``.
    A fingerprint built from the laid-out text therefore fails whole-line
    membership, ``_line_region`` returns -1, and the box stops owning its own
    content — measured: three bullet items one pitch apart collapsed into ONE
    hanging item with the 2nd and 3rd re-laid as its continuation lines.

    ``origins`` — the ``(x, baseline)`` of each line the caller actually drew —
    restricts the hit set to those lines. Geometry alone does NOT: a
    marker-widened rect reaches into the next column, and a neighbour sharing a
    baseline sits inside it, so a purely positional read would put FOREIGN text
    in the fingerprint and the box would then own it (a later edit physically
    relocates such a line into the box — caught in review). Passing no origins
    keeps the positional read, which is only safe on a rect known to be alone.
    """
    page = doc[page_index]
    hits: list[dict] = []
    for lines in _folded_page_blocks(page):
        for line in lines:
            bx0, by0, bx1, by1 = line["bbox"]
            cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
            if not (rect[0] <= cx <= rect[2] and rect[1] <= cy <= rect[3]):
                continue
            if origins:
                ox, oy = line["spans"][0]["origin"]
                if not any(
                    abs(ox - x) <= _ORIGIN_TOL and abs(oy - y) <= _ORIGIN_TOL for x, y in origins
                ):
                    continue  # a neighbour's line, not one of ours
            hits.append(line)
    hits.sort(key=_line_baseline)
    return tuple(text for line in hits if (text := _line_text(line)))


def list_item_kind(para: Paragraph) -> tuple[str | None, int]:
    """The list kind of a paragraph: the FIRST list block's kind and ordinal
    (``(None, 1)`` for a plain paragraph). Drives the toolbar/menu state."""
    for spec in paragraph_blocks(para):
        if spec.kind is not None:
            return spec.kind, spec.ordinal or 1
    return None, 1


# The indent step (pt) per list LEVEL — the samples' marker gap.
LIST_INDENT_STEP = 18.0


def indent_list_item(
    doc: pymupdf.Document,
    page_index: int,
    para: Paragraph,
    delta: float,
) -> ParagraphReplaceResult:
    """Step the paragraph's list blocks one indent LEVEL deeper (``delta`` > 0)
    or shallower (list v2 — the Acrobat/Word model: indentation nests within
    the box, the box itself never moves).

    Only the sign of ``delta`` matters (the parameter shape is shared with
    the UI's step buttons). Outdenting an item already at level 0 removes its
    list formatting, the Word convention. Raises when the paragraph has no
    list block at all. Markers are REDRAWN at the new level (per-level glyph
    or numbering), which is the point of the level change."""
    specs = paragraph_blocks(para)
    if not any(spec.kind is not None for spec in specs):
        raise ValueError("not a list item")
    step = 1 if delta > 0 else -1
    fmt: list[tuple[str | None, int]] = []
    for spec in specs:
        if spec.kind is None:
            fmt.append((None, 0))
        else:
            level = spec.level + step
            fmt.append((spec.kind, level) if level >= 0 else (None, 0))
    return _rebuild_blocks(doc, page_index, para, specs, fmt)


def _split_span_selection(
    span: TextSpan, x_ranges: list[tuple[float, float]]
) -> list[tuple[str, bool]]:
    """Split a span's text into ``(text, selected)`` pieces by whether each
    word's centre x falls inside one of the selection ranges on its line.

    Word-granular (selections come from whole words); whitespace goes with the
    word before it, so the underline runs continuously through a selected
    phrase. Measured with the span's own base-14 metrics (the same the layout
    uses), so the x-walk matches the on-page glyph positions."""
    if not x_ranges:
        return [(span.text, False)]
    fontname = span.base14 or "helv"
    x = span.bbox[0]
    out: list[tuple[str, bool]] = []
    for token in re.split(r"(\s+)", span.text):
        if not token:
            continue
        width = glyphs.width(fontname, token, span.size)
        centre = x + width / 2
        # Center-in-range for EVERY token (whitespace included) so the space
        # inside a selected phrase stays selected — the underline runs
        # continuously through "click here" rather than breaking at the space.
        selected = any(a <= centre <= b for a, b in x_ranges)
        if out and out[-1][1] == selected:
            out[-1] = (out[-1][0] + token, selected)
        else:
            out.append((token, selected))
        x += width
    return out


def _selection_runs(
    para: Paragraph,
    line_rects: list[tuple[float, float, float, float]],
    color: int,
    underline: bool,
) -> list[StyledRun]:
    """Rebuild ``para`` as runs, with the words covered by ``line_rects`` given
    ``color`` + ``underline`` and everything else keeping its original style."""
    # Assign each selection rect to exactly ONE line — the one whose y-range its
    # centre is nearest. A plain y-overlap test leaks: real documents set lines
    # tighter than their font metrics (the sample quote's lines overlap by
    # 2.39 pt), so a rect would match its neighbours too and style the words
    # above and below it at the same x (user report: auto-detect coloured the
    # phone number and ABN line around a URL).
    owner: dict[int, list[tuple[float, float]]] = {}
    for rect in line_rects:
        centre_y = (rect[1] + rect[3]) / 2
        best, best_dist = None, float("inf")
        for i, line in enumerate(para.lines):
            ly0 = min(s.bbox[1] for s in line)
            ly1 = max(s.bbox[3] for s in line)
            dist = 0.0 if ly0 <= centre_y <= ly1 else min(abs(centre_y - ly0), abs(centre_y - ly1))
            if dist < best_dist:
                best, best_dist = i, dist
        if best is not None:
            owner.setdefault(best, []).append((rect[0], rect[2]))

    runs: list[StyledRun] = []
    for i, line in enumerate(para.lines):
        if i:
            runs.append(StyledRun("\n", runs[-1].style if runs else TextStyle()))
        x_ranges = owner.get(i, [])
        for span in line:
            base = TextStyle(
                code=span.base14 or "helv",
                size=span.size,
                color=span.color,
                underline=span.underline,
                strike=span.strike,
            )
            for text, selected in _split_span_selection(span, x_ranges):
                if selected:
                    runs.append(
                        StyledRun(
                            text,
                            TextStyle(
                                code=span.base14 or "helv",
                                size=span.size,
                                color=color,
                                underline=underline,
                                strike=span.strike,
                            ),
                        )
                    )
                else:
                    runs.append(StyledRun(text, base))
    if not runs:
        runs = [
            StyledRun(
                para.text, TextStyle(code=para.base14 or "helv", size=para.size, color=para.color)
            )
        ]
    return runs


def style_paragraph_selection(
    doc: pymupdf.Document,
    page_index: int,
    para: Paragraph,
    line_rects: list[tuple[float, float, float, float]],
    *,
    color: int,
    underline: bool = True,
) -> ParagraphReplaceResult:
    """Recolour (and optionally underline) the words of ``para`` covered by
    ``line_rects`` (per-visual-line selection rects, unrotated page points),
    leaving the rest of the paragraph's style untouched.

    Reproduces the paragraph in place through the runs engine, so it inherits
    the runs layout (widths unchanged by colour/underline, so the text does not
    move). Used to give linked text the classic blue-underline look; the caller
    restricts it to editable (non-embedded, unrotated) paragraphs."""
    runs = _selection_runs(para, line_rects, color, underline)
    return replace_paragraph_runs(doc, page_index, para, runs)


def insert_new_text(
    doc: pymupdf.Document,
    page_index: int,
    point: tuple[float, float],
    text: str,
    *,
    style: TextStyle | None = None,
    align: str = "left",
) -> tuple[str, ...]:
    """Insert NEW text at a baseline point (unrotated page space). Returns the
    VISUAL line texts (box fingerprint).

    Additive — nothing is redacted. ``\\n`` starts extra lines below.
    ``style`` defaults to non-embedded 11pt black helv; an explicit fontfile
    style embeds a subset of the chosen system font. ``align`` justifies the
    lines against each other (see ``insert_new_runs``).
    """
    style = style or TextStyle()
    return insert_new_runs(doc, page_index, point, [StyledRun(text, style)], align=align)


def insert_new_runs(
    doc: pymupdf.Document,
    page_index: int,
    point: tuple[float, float],
    runs: list[StyledRun],
    *,
    align: str = "left",
    pitch: float | None = None,
    blocks: Sequence[ListBlock | None] | None = None,
    width: float | None = None,
) -> tuple[str, ...]:
    """Insert NEW rich text at a baseline point (E9). Additive. Returns the
    VISUAL line texts laid out (for the box content fingerprint).

    ``blocks`` switches on per-block list layout (list v2, see
    :class:`ListBlock`): markers drawn from structure, bodies hung, and the
    body WRAPS to ``width`` (or to the page's right margin when ``width`` is
    None) — free-standing plain text keeps its no-wrap hard-break layout.
    In block mode the returned lines come from re-reading the page
    (:func:`lines_in_box`), so the fingerprint matches extraction exactly.

    Hard ``\\n`` breaks only (no wrap width for free-standing text); line
    pitch defaults to 1.2 × the first run's base size. The point (and every
    line's baseline) is validated against the unrotated page bounds —
    PyMuPDF's ``insert_text`` accepts off-page points without complaint.

    ``pitch`` sets the baseline spacing explicitly — what a COPY of an
    existing paragraph needs: real blocks are often set tighter than 1.2 em,
    and the default would space the copy visibly looser than its original.

    ``align`` justifies the lines against EACH OTHER — free-standing text has
    no box, so the widest line is the box: "left" starts every line at the
    point (unchanged), "right"/"center" line the shorter ones up on the
    widest one's right edge / midpoint. The point stays the block's left
    edge either way, so the bounds check means the same thing for all three
    (and a single-line insert is identical in all three, honestly — there is
    nothing to justify against).
    """
    _check_align(align)
    if not _runs_have_text(runs):
        raise ValueError("no text to insert")
    # Resolve any embedded-font intent (a duplicated box carries its source
    # spans' fonts) to concrete fonts before layout.
    runs, _font_fallback = _resolve_embed_runs(doc, page_index, runs)
    page = doc[page_index]
    page_w, page_h = page.rect.width, page.rect.height
    if page.rotation % 180 == 90:
        page_w, page_h = page_h, page_w
    x, y = point
    if not (0 <= x < page_w and 0 < y <= page_h):
        raise ValueError("insertion point is outside the page")

    if blocks is not None:
        wrap = width if width is not None else (page_w - 2.0 - x)
        if wrap < 20.0:
            raise ValueError("There is no room for a list here — start it further left.")
        # An EXPLICIT width is a measured box (a duplicate of an existing
        # one): give it the same re-wrap grace as the replace path, or a
        # hair of measurement wobble wraps a line the original held. The
        # page-margin default stays exact (nothing to re-measure against).
        lines = _layout_block_runs(
            runs, blocks, wrap, slack=_GROW_WIDTH_FACTOR if width is not None else 0.0
        )
    else:
        lines = _layout_runs(runs, None)
    while lines and not lines[-1]:
        lines.pop()
    base_size = next(
        (frag.style.size for line in lines for frag in line if frag.text.strip()), 11.0
    )
    if pitch is None:
        pitch = 1.2 * base_size
    elif pitch <= 0:
        raise ValueError("pitch must be positive")
    if y + (len(lines) - 1) * pitch > page_h:
        raise ValueError("the text runs off the page bottom — remove some lines")
    widths = [(line[-1].x + line[-1].width) if line else 0.0 for line in lines]
    block = max(widths, default=0.0)
    if blocks is not None:
        # Block mode: fragment x-offsets are pre-baked (indents, hangs), so
        # every line starts at the point with no justification shift, and the
        # fingerprint comes from re-reading the page (see the docstring).
        for i, line in enumerate(lines):
            _insert_line(page, x, y + i * pitch, line)
        max_size = max(
            (f.style.size for line in lines for f in line if f.text.strip()), default=base_size
        )
        bbox = (x, y - 1.1 * max_size, x + block, y + (len(lines) - 1) * pitch + 0.35 * max_size)
        origins = [(x + line[0].x, y + i * pitch) for i, line in enumerate(lines) if line]
        return lines_in_box(doc, page_index, bbox, origins)
    for i, line in enumerate(lines):
        _insert_line(page, x + _align_shift(align, block, widths[i]), y + i * pitch, line)
    return _visual_line_texts(lines)


def add_highlight(
    doc: pymupdf.Document,
    page_index: int,
    span: TextSpan,
    color: tuple[float, float, float] | None = None,
) -> None:
    """Highlight one span (a standard PDF highlight annotation, E7).

    Additive and non-destructive — the annotation sits over the text. The
    page must stay referenced while the annot is touched: a ``doc[n]``
    temporary gets garbage-collected and orphans the annotation ("annotation
    not bound to any page").

    ``color`` is an ``(r, g, b)`` tuple of 0-1 floats for the highlight STROKE
    colour (highlights use stroke, not fill); ``None`` keeps PyMuPDF's default
    yellow. Colour must be set on the annot AFTER creation and before update().
    """
    page = doc[page_index]
    annot = page.add_highlight_annot(pymupdf.Rect(span.bbox))
    if color is not None:
        annot.set_colors(stroke=color)
    annot.update()


def highlight_region(
    doc: pymupdf.Document,
    page_index: int,
    rect: tuple[float, float, float, float],
    color: tuple[float, float, float] | None = None,
) -> int:
    """Highlight the text inside a selection window (E9.1). Returns the
    number of highlight annotations added.

    Character-level clipping: a line only partly covered by the window gets
    highlighted only where its character CENTRES fall inside the rect — one
    annotation per contiguous stretch per line, so the marks hug the text
    like a real marker instead of one box over whitespace. Whitespace-only
    stretches are skipped. Same page-reference gotcha as add_highlight.

    ``color`` is an ``(r, g, b)`` 0-1 stroke colour; ``None`` = default yellow.
    """
    page = doc[page_index]
    region = pymupdf.Rect(rect)
    count = 0
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", ()):
            for raw_span in line["spans"]:
                stretch: list = []
                stretch_text: list[str] = []

                def flush() -> None:
                    nonlocal count, stretch, stretch_text
                    if stretch and "".join(stretch_text).strip():
                        union = pymupdf.Rect(stretch[0])
                        for bb in stretch[1:]:
                            union |= pymupdf.Rect(bb)
                        annot = page.add_highlight_annot(union)
                        if color is not None:
                            annot.set_colors(stroke=color)
                        annot.update()
                        count += 1
                    stretch, stretch_text = [], []

                for char in raw_span["chars"]:
                    bb = char["bbox"]
                    centre_x = (bb[0] + bb[2]) / 2
                    centre_y = (bb[1] + bb[3]) / 2
                    if region.x0 <= centre_x <= region.x1 and region.y0 <= centre_y <= region.y1:
                        stretch.append(bb)
                        stretch_text.append(char["c"])
                    else:
                        flush()
                flush()
    return count


def highlight_rects(
    doc: pymupdf.Document,
    page_index: int,
    rects: list[tuple[float, float, float, float]],
    color: tuple[float, float, float] | None = None,
) -> int:
    """Add one highlight annotation per rect (page space, unrotated). Returns
    the count added.

    Used for a text-SELECTION highlight (X4): the selection already names the
    exact words per visual line, so its per-line union rects map straight onto
    highlight annotations — no character re-clipping (which could disagree with
    the words the user selected). ``color`` is an ``(r, g, b)`` 0-1 stroke
    colour; ``None`` = default yellow. Same page-reference gotcha as
    ``add_highlight`` — hold ``page`` across the whole loop.
    """
    page = doc[page_index]
    for rect in rects:
        annot = page.add_highlight_annot(pymupdf.Rect(rect))
        if color is not None:
            annot.set_colors(stroke=color)
        annot.update()
    return len(rects)


def _embedded_font_map(doc: pymupdf.Document, page_index: int) -> dict[str, bool]:
    """basefont name (subset prefix stripped) -> is-embedded, for one page.

    ``get_page_fonts`` rows are ``(xref, ext, type, basefont, name, encoding)``;
    ``ext == "n/a"`` means the font is referenced, not embedded.

    One stripped name can appear as BOTH an embedded subset and a non-embedded
    font on the same page (common after merges). Span font names carry no
    subset prefix, so nothing span-side can break the tie — resolve collisions
    conservatively: any embedded row marks the name embedded (flagging a
    mappable span beats silently exact-matching an embedded one).
    """
    mapping: dict[str, bool] = {}
    for entry in doc.get_page_fonts(page_index):
        ext, basefont = entry[1], entry[3]
        name = strip_subset_prefix(basefont)
        mapping[name] = mapping.get(name, False) or ext != "n/a"
    return mapping


# Extracted embedded subsets are written to temp .ttf files (insert_text takes
# a fontfile PATH — there is no fontbuffer kwarg) and cached by content hash so
# repeated edits of the same document reuse one file. The file only has to
# exist during the insert_text call (the glyphs are copied into the page's
# resources then); leaving it in %TEMP% for the process is cheap and safe.
_EMBED_FONT_FILE_CACHE: dict[str, str] = {}

# Weight/slant WORDS a font name uses (regular/bold/italic/...) and the base-14
# CODES that carry the same trait. Both feed the embedded-font match: a span's
# get_text font name ("Calibri") and the same font's get_page_fonts basefont
# ("Calibri Regular") differ, so matching by base FAMILY + weight is what pairs
# them (exact-name matching silently failed and fell back to helv).
_WEIGHT_WORDS = {"bold", "black", "heavy", "semibold", "demibold"}
_ITALIC_WORDS = {"italic", "oblique"}
_STYLE_WORDS = (
    _WEIGHT_WORDS
    | _ITALIC_WORDS
    | {
        "regular",
        "roman",
        "book",
        "light",
        "medium",
        "thin",
        "normal",
    }
)
_BOLD_CODES = {"hebo", "hebi", "tibo", "tibi", "cobo", "cobi"}
_ITALIC_CODES = {"heit", "hebi", "tiit", "tibi", "coit", "cobi"}


def _font_family_key(name: str) -> str:
    """A font name reduced to its base family (subset prefix and weight/slant
    words dropped, separators normalised) for family matching."""
    text = strip_subset_prefix(name).lower().replace(",", " ").replace("-", " ")
    return " ".join(t for t in text.split() if t not in _STYLE_WORDS)


def _font_style_bits(name: str) -> tuple[bool, bool]:
    """(bold, italic) inferred from weight/slant WORDS in a font name."""
    text = strip_subset_prefix(name).lower()
    return (
        any(w in text for w in _WEIGHT_WORDS),
        any(w in text for w in _ITALIC_WORDS),
    )


def _code_style_bits(code: str) -> tuple[bool, bool]:
    """(bold, italic) carried by a base-14 code (hebo/heit/...)."""
    return code in _BOLD_CODES, code in _ITALIC_CODES


def _embedded_fontfile(
    doc: pymupdf.Document,
    page_index: int,
    name: str,
    bold: bool = False,
    italic: bool = False,
) -> str | None:
    """A temp ``.ttf`` path for the embedded font on this page whose base family
    matches ``name`` and whose weight best matches ``(bold, italic)``, or
    ``None`` when the page has no embedded font in that family.

    Family + weight matching (not exact name) is deliberate: PyMuPDF reports a
    font's ``get_text`` name and its ``get_page_fonts`` basefont differently
    (``"Calibri"`` vs ``"Calibri Regular"``), so exact-name matching silently
    failed and fell back to a helv substitute (the bug this fixes)."""
    want_family = _font_family_key(name)
    exact: int | None = None
    weight_only: int | None = None
    any_match: int | None = None
    for entry in doc.get_page_fonts(page_index):
        xref, ext, basefont = entry[0], entry[1], entry[3]
        if ext == "n/a" or _font_family_key(basefont) != want_family:
            continue
        b, i = _font_style_bits(basefont)
        if b == bold and i == italic:
            exact = xref
            break
        if b == bold and weight_only is None:
            weight_only = xref
        if any_match is None:
            any_match = xref
    xref = exact if exact is not None else (weight_only if weight_only is not None else any_match)
    if xref is None:
        return None
    try:
        buffer = doc.extract_font(xref)[3]
    except Exception:  # a malformed/unextractable embedded font — best effort
        return None
    if not buffer:
        return None
    digest = hashlib.md5(buffer).hexdigest()
    cached = _EMBED_FONT_FILE_CACHE.get(digest)
    if cached and os.path.exists(cached):
        return cached
    path = os.path.join(tempfile.gettempdir(), f"pdfedit_emb_{digest}.ttf")
    try:
        with open(path, "wb") as handle:
            handle.write(buffer)
    except OSError:
        return None
    _EMBED_FONT_FILE_CACHE[digest] = path
    return path


def _coverage_segments(text: str, font: pymupdf.Font) -> list[tuple[str, bool]]:
    """Split ``text`` into maximal ``(piece, covered)`` runs by whether the
    embedded ``font`` has a glyph for each character.

    Whitespace and control characters are neutral — they attach to the current
    run without forcing a split — so a single uncovered letter fragments only
    itself, not the spaces around it. A missing glyph renders as ``.notdef``
    (blank) AND corrupts text extraction (NUL bytes), so uncovered pieces must
    be rendered in the base-14 fallback instead."""
    out: list[list] = []  # [chars, covered]
    for ch in text:
        neutral = ch.isspace()
        covered = True if neutral else bool(font.has_glyph(ord(ch)))
        if out and (neutral or out[-1][1] == covered):
            out[-1][0].append(ch)
        else:
            out.append([[ch], covered])
    return [("".join(chars), covered) for chars, covered in out]


def _resolve_embed_runs(
    doc: pymupdf.Document, page_index: int, runs: list[StyledRun]
) -> tuple[list[StyledRun], bool]:
    """Rewrite ``embed_name`` run intents into concrete fonts before layout.

    Each run asking to reuse a document font (``style.embed_name``) is resolved
    to that font's extracted file and split at glyph-coverage boundaries:
    covered pieces get the embedded ``fontfile`` (pixel-faithful, self-consistent
    metrics), uncovered pieces fall back to the run's base-14 ``code``. A font
    the user chose is split the same way. Whatever a base-14 font cannot write
    then gets a font file that can (:mod:`pdfcore.glyphs`). Returns ``(runs, fell_back)`` —
    ``fell_back`` True when a real (non-space) character had to substitute, so
    the UI can say some characters were not in the document's font.
    """
    runs = [StyledRun(glyphs.tidy(run.text), run.style) for run in runs]
    resolved_fonts: dict[tuple[str, bool, bool], tuple[str | None, pymupdf.Font | None]] = {}
    out: list[StyledRun] = []
    fell_back = False
    for run in runs:
        name = run.style.embed_name
        if not name:
            if run.style.fontfile is None:
                out.append(run)
                continue
            for piece, covered in _coverage_segments(run.text, glyphs.font(run.style.fontfile)):
                out.append(
                    StyledRun(piece, run.style if covered else replace(run.style, fontfile=None))
                )
                fell_back = fell_back or not covered
            continue
        # The run's base-14 code carries the intended weight/slant (set
        # weight-correct by the callers), so a bold run pairs with the bold
        # embedded face even when the family name itself omits the weight.
        bold, italic = _code_style_bits(run.style.code)
        key = (name, bold, italic)
        if key not in resolved_fonts:
            path = _embedded_fontfile(doc, page_index, name, bold, italic)
            try:
                font = pymupdf.Font(fontfile=path) if path else None
            except Exception:  # a subset PyMuPDF can extract but not re-load
                path, font = None, None
            resolved_fonts[key] = (path, font)
        path, font = resolved_fonts[key]
        if path is None or font is None:  # not embedded here — use the fallback
            out.append(StyledRun(run.text, replace(run.style, embed_name=None)))
            continue
        for piece, covered in _coverage_segments(run.text, font):
            if covered:
                style = replace(run.style, embed_name=None, fontfile=path)
            else:
                style = replace(run.style, embed_name=None, fontfile=None)
                if piece.strip():
                    fell_back = True
            out.append(StyledRun(piece, style))
    # Characters a standard font lacks (macrons, say) get a font that has them,
    # or the whole edit is refused here, before anything has changed.
    return [
        StyledRun(piece, style) for run in out for piece, style in _font_pieces(run.text, run.style)
    ], fell_back
