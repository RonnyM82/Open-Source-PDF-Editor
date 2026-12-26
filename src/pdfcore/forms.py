"""Filling the fields of an existing PDF form (AcroForm). Pure PyMuPDF, no Qt.

Built on MuPDF's low-level form calls, never on ``widget.update()`` (it cannot
clear a text field, skips the form's own rules and rewrites unrelated settings)
nor ``recalculate_form()`` (it breaks real forms). Those low-level calls check
NOTHING, so every rule is enforced here: read-only fields, maximum length, the
document's form filling permission, and the lock on forms already signed.

How one fill works (:class:`_Session`):

1. Every page that holds fields is opened, because a total can sit on another
   page and MuPDF redraws only open pages.
2. The state of every field is copied, so a refused entry can be undone exactly.
3. The form's scripts are switched on (never just because a file was opened)
   and :data:`_SCRIPT` replaces MuPDF's faulty helpers.
4. The value is stored, the totals are worked out one at a time, and a total
   that is not a number is blanked instead of saved.
5. Only the fields that changed are redrawn.

The STORED value and the DISPLAYED text differ (12.5 shows as 12.50; "Weekly"
stores 4.333333). Everything here speaks stored values; choices carry both.
Boxes are unrotated page points, like all of pdfcore. The facts behind the odd
steps are in docs/form-filling-plan.md ("Facts the design stands on" and
"What F4 did").
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

import pymupdf

from pdfcore import protect, signing

_mupdf = pymupdf.mupdf

TEXT, CHECKBOX, RADIO, COMBO, LIST = "text", "checkbox", "radio", "combo", "list"
BUTTON, SIGNATURE = "button", "signature"
FILLABLE = frozenset({TEXT, CHECKBOX, RADIO, COMBO, LIST})

# Field flags (ISO 32000 tables 226-230).
_READ_ONLY, _REQUIRED = 1 << 0, 1 << 1
_TX_MULTILINE, _TX_PASSWORD, _TX_FILE, _TX_COMB = 1 << 12, 1 << 13, 1 << 20, 1 << 24
_BTN_NO_TOGGLE_OFF, _BTN_RADIO, _BTN_PUSH, _BTN_UNISON = 1 << 14, 1 << 15, 1 << 16, 1 << 25
_CH_COMBO, _CH_EDIT, _CH_MULTI = 1 << 17, 1 << 18, 1 << 21
# Annotation flags.
_F_INVISIBLE, _F_HIDDEN, _F_PRINT, _F_NO_VIEW = 1 << 0, 1 << 1, 1 << 2, 1 << 5

# What a script leaves behind when its sum went wrong.
_NOT_A_VALUE = frozenset({"nan", "-nan", "infinity", "-infinity", "undefined", "null"})

SIGNED_REASON = (
    "This form has already been signed, so its fields are locked. "
    "Changing a field would break the signature."
)
PERMISSION_REASON = "This document's permissions don't allow filling in the form."
XFA_REASON = (
    "This is an XFA form, an older Adobe format that this app can't fill in. "
    "Open it in Adobe Acrobat instead."
)
READ_ONLY_REASON = "This box is read-only, so it can't be changed."
INLINE_REASON = "This box is stored in an unusual way that this app can't fill in."


class FormError(ValueError):
    """A form operation that was not carried out. The message is plain words
    for the user, and the document is unchanged."""


class FieldLocked(FormError):
    """The field, or the whole form, may not be changed."""


class EntryRefused(FormError):
    """The field may be changed, but not to this value."""


@dataclass(frozen=True)
class Choice:
    """One option of a drop-down or list: what it shows and what it stores."""

    label: str
    value: str


@dataclass(frozen=True)
class FormField:
    """One box or button on a page. ``xref`` identifies the box; several boxes
    can share one field (``name``)."""

    page_index: int
    xref: int
    name: str
    label: str
    kind: str
    bbox: tuple[float, float, float, float]
    value: str = ""
    checked: bool = False
    choices: tuple[Choice, ...] = ()
    selected: tuple[int, ...] = ()
    max_length: int = 0
    multiline: bool = False
    comb: bool = False
    editable: bool = False
    multi_select: bool = False
    read_only: bool = False
    required: bool = False
    visible: bool = True
    prints: bool = True
    signed: bool = False
    align: str = "left"
    font_size: float = 0.0
    rotation: int = 0
    entry: str = ""  # "number" | "percent" | "date" | "time" | "" (from its scripts)
    decimal_comma: bool = False  # the form writes 1.234,56 (stored as 1234.56)

    @property
    def fillable(self) -> bool:
        return self.kind in FILLABLE and not self.read_only and self.visible and bool(self.xref)

    @property
    def typed_value(self) -> str:
        """The value as a person types it. A dot in a decimal-comma box would
        be read back as a separator between thousands."""
        plain = self.decimal_comma and _PLAIN_NUMBER.fullmatch(self.value)
        return self.value.replace(".", ",") if plain else self.value


@dataclass(frozen=True)
class FillResult:
    """``pages`` are the pages whose look changed; empty when nothing did.
    ``overflow`` means the entry is longer than its box can show."""

    changed: bool
    pages: tuple[int, ...] = ()
    value: str = ""
    overflow: bool = False


@dataclass(frozen=True)
class ButtonAction:
    """What a push button does. Only ``"reset"`` can be carried out."""

    kind: str  # "reset" | "unsupported" | "none"
    message: str = ""
    names: tuple[str, ...] = field(default=())
    exclude: bool = False


# --------------------------------------------------------------------------
# The replacement for MuPDF's helper scripts.
#
# MuPDF's own versions refuse to clear a number, date, time or patterned field,
# save "NaN" when a drop-down is left on "Choose...", keep binary dust such as
# 59.849999999999997, and recolour every number black. The sums follow Adobe's
# (and PDF.js's) rules: anything that is not a number counts as zero, a group
# name stands for all its fields, and results are rounded to 6 decimals.
# "@KIDS@" becomes a table of group name -> field names, "@SAMPLE@" any field.
# --------------------------------------------------------------------------
_SCRIPT = r"""
var pdfed_kids = @KIDS@;
function pdfed_wrap(original) {
    return function () {
        if (event.willCommit && AFMergeChange(event) === '') return;
        return original.apply(this, arguments);
    };
}
/* "26122026" was read as 2 January 2026 when the form asks for d/m/yyyy. */
function pdfed_date(original) {
    return function (format) {
        var wanted = typeof format == 'number' ? AFDate_oldFormats[format] : String(format);
        if (event.willCommit && /[^a-z]/i.test(wanted)
                && /^\s*\d+\s*$/.test(AFMergeChange(event))) {
            event.rc = false;
            return;
        }
        return original.apply(this, arguments);
    };
}
/* MuPDF writes the year 2005 as "5" where the form asks for "yy". */
var pdfed_printd = util.printd;
util.printd = function (format, date) {
    if (typeof format == 'string' && date && date.getFullYear)
        format = format.replace(/(^|[^y\\])yy(?!y)/g, function (all, before) {
            return before + ('0' + date.getFullYear() % 100).slice(-2);
        });
    return pdfed_printd.call(util, format, date);
};
/* MuPDF refuses every time from 1:00 pm on, so it is given the 24-hour time. */
var pdfed_time = AFParseTime;
AFParseTime = function (string, date) {
    var text = String(string).replace(/(\d{1,2})(:\d+(?::\d+)?)\s*([ap])(?:\.?m\.?)?(?![a-z])/i,
        function (all, hour, rest, half) {
            hour = Number(hour);
            if (hour <= 12) hour = hour % 12 + (half.toLowerCase() == 'p' ? 12 : 0);
            return hour + rest;
        });
    return pdfed_time(text, date);
};
/* MuPDF refuses everything in a box for one part of a date, or for a time. */
var pdfed_months = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august',
    'september', 'october', 'november', 'december'];
var pdfed_parse = AFParseDateEx;
AFParseDateEx = function (string, format) {
    var text = String(string).replace(/^\s+|\s+$/g, ''), number = Number(text), i;
    if (format == 'yyyy' && /^\d{4}$/.test(text)) return new Date(number, 0, 1);
    if (format == 'yy' && /^\d\d$/.test(text))
        return new Date(number + (number < 50 ? 2000 : 1900), 0, 1);
    if (/^mm?$/.test(format) && /^\d\d?$/.test(text))
        return number >= 1 && number <= 12 ? new Date(2000, number - 1, 1) : null;
    if (/^dd?$/.test(format) && /^\d\d?$/.test(text))
        return number >= 1 && number <= 31 ? new Date(2000, 0, number) : null;
    if (/^mmmm?$/.test(format)) {
        for (i = 0; text.length >= 3 && i < 12; i++)
            if (pdfed_months[i].indexOf(text.toLowerCase()) === 0) return new Date(2000, i, 1);
        return null;
    }
    if (/^[Hh][HhMst: ]*$/.test(format)) return AFParseTime(text);
    return pdfed_parse(string, format);
};
/* Notes whether a script sets the figure it is asked for. */
var pdfed_set = false;
function pdfed_watch() {
    var figure = event.value;
    Object.defineProperty(event, 'value', {
        configurable: true,
        enumerable: true,
        get: function () { return figure; },
        set: function (wanted) { figure = wanted; pdfed_set = true; }
    });
    pdfed_set = false;
}
/* Standard parts of a field that MuPDF lacks. */
(function (sample) {
    if (!sample) return;
    var field = Object.getPrototypeOf(sample);
    Object.defineProperty(field, 'valueAsString', {
        get: function () { return String(this.value); }
    });
    field.isBoxChecked = function () { return this.value != 'Off' && this.value !== ''; };
    field.getArray = function () {
        var names = pdfed_kids[this.name] || [this.name], found = [], i;
        for (i = 0; i < names.length; i++) found.push(getField(names[i]));
        return found;
    };
})(@SAMPLE@);
AFNumber_Keystroke = pdfed_wrap(AFNumber_Keystroke);
AFPercent_Keystroke = pdfed_wrap(AFPercent_Keystroke);
AFDate_KeystrokeEx = pdfed_wrap(pdfed_date(AFDate_KeystrokeEx));
AFDate_Keystroke = pdfed_wrap(pdfed_date(AFDate_Keystroke));
AFTime_Keystroke = pdfed_wrap(AFTime_Keystroke);
AFTime_KeystrokeEx = AFTime_Keystroke;
AFSpecial_Keystroke = pdfed_wrap(AFSpecial_Keystroke);
AFSpecial_KeystrokeEx = pdfed_wrap(AFSpecial_KeystrokeEx);
var pdfed_range = AFRange_Validate;
AFRange_Validate = function () {
    if (event.value === '') return;
    return pdfed_range.apply(this, arguments);
};
function pdfed_blank_format(original) {
    return function () {
        if (event.value === '') return;
        return original.apply(this, arguments);
    };
}
AFDate_FormatEx = pdfed_blank_format(AFDate_FormatEx);
AFTime_FormatEx = pdfed_blank_format(AFTime_FormatEx);
AFTime_Format = pdfed_blank_format(AFTime_Format);
AFMakeNumber = function (string) {
    if (typeof string == 'number') return isFinite(string) ? string : null;
    if (typeof string != 'string') return null;
    var text = string.replace(/^\s+|\s+$/g, '');
    /* "$ 1,234.50" and "NZD 2 000" are read as people mean them, not as 1.2345. */
    /* An accountant's (500) is minus 500, as is 500-. */
    var owed = /^\(([^\d()-]*[\d., \u00a0]+[^\d()]*)\)$/.exec(text);
    if (owed) text = '-' + owed[1];
    var pattern = /^[^\d.-]*(-?)[^\d.-]*([1-9]\d{0,2}(?:[, \u00a0]\d{3})+(?:\.\d*)?)\D*$/;
    var grouped = pattern.exec(text);
    if (grouped)
        text = (grouped[1] || /-$/.test(text) ? '-' : '') + grouped[2].replace(/[, \u00a0]/g, '');
    if (/^[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i.test(text)) return Number(text);
    var nums = AFExtractNums(text);
    if (!nums) return null;
    var result = Number(nums.join('.'));
    if (text.indexOf('-.') >= 0) result = Number('0.' + nums.join('.'));
    if (!isFinite(result)) return null;
    return text.indexOf('-') >= 0 ? -result : result;
};
AFNumber_Format = function (nDec, sepStyle, negStyle, currStyle, strCurrency, bCurrencyPrepend) {
    var value = AFMakeNumber(event.value);
    if (value == null) { event.value = ''; return; }
    var negative = value < 0;
    var amount = Math.abs(value);
    /* Round half up on the decimal the user sees, not on its binary form. */
    var scale = Math.pow(10, nDec);
    var rounded = Math.round(Number((amount * scale).toPrecision(15))) / scale;
    if (isFinite(rounded) && amount < 1e15 / scale) amount = rounded;
    if (amount === 0) negative = false;
    var quote = sepStyle == 4;
    var text = util.printf('%,' + (quote ? 0 : sepStyle) + '.' + nDec + 'f', amount);
    if (quote) text = text.replace(/,/g, "'");
    text = bCurrencyPrepend ? strCurrency + text : text + strCurrency;
    if (negative) {
        if (negStyle == 2 || negStyle == 3) text = '(' + text + ')';
        else if (negStyle == 0) text = '-' + text;
    }
    if (negStyle == 1 || negStyle == 3)
        event.target.textColor = negative ? color.red : color.black;
    event.value = text;
};
AFPercent_Format = function (nDec, sepStyle) {
    var value = AFMakeNumber(event.value);
    if (value == null) { event.value = ''; return; }
    event.value = String(Number((value * 100).toPrecision(15)));
    AFNumber_Format(nDec, sepStyle, 0, 0, '%', false);
};
function AFMakeArrayFromList(list) {
    return typeof list == 'string' ? list.split(/ *, */) : list;
}
AFSimple_Calculate = function (op, list) {
    var names = AFMakeArrayFromList(list), values = [], i, j;
    for (i = 0; i < names.length; i++) {
        var group = pdfed_kids[names[i]] || [names[i]];
        for (j = 0; j < group.length; j++) {
            var source = getField(group[j]);
            if (source) values.push(AFMakeNumber(source.value) || 0);
        }
    }
    var result = op == 'PRD' ? 1 : 0;
    for (i = 0; i < values.length; i++) {
        if (op == 'PRD') result *= values[i];
        else if (op == 'MIN') result = i == 0 ? values[i] : Math.min(result, values[i]);
        else if (op == 'MAX') result = i == 0 ? values[i] : Math.max(result, values[i]);
        else result += values[i];
    }
    if (op == 'AVG' && values.length) result /= values.length;
    var tidy = Math.round(result * 1e6) / 1e6;
    event.value = isFinite(tidy) ? tidy : 0;
};
"""


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------
def _pdf(doc: pymupdf.Document):
    return _mupdf.pdf_document_from_fz_document(doc.this)


def _get(obj, key: str):
    return _mupdf.pdf_dict_gets(obj, key)


def _inherited(obj, key: str):
    return _mupdf.pdf_dict_gets_inheritable(obj, key)


def _text(obj) -> str:
    """A string, name or text stream as str; "" for anything else."""
    if _mupdf.pdf_is_name(obj):
        return _mupdf.pdf_to_name(obj)
    if _mupdf.pdf_is_stream(obj):
        return _mupdf.pdf_load_stream_or_string_as_utf8(obj)
    if _mupdf.pdf_is_string(obj):
        return _mupdf.pdf_to_text_string(obj)
    return ""


def _items(array) -> list:
    return [_mupdf.pdf_array_get(array, i) for i in range(_mupdf.pdf_array_len(array))]


def _acroform(doc: pymupdf.Document):
    if not doc.is_pdf:  # asking a picture for its form ends the whole program
        return _mupdf.PdfObj()
    return _mupdf.pdf_dict_getp(_mupdf.pdf_trailer(_pdf(doc)), "Root/AcroForm")


def has_form(doc: pymupdf.Document) -> bool:
    """True when the document has at least one form field."""
    form = _acroform(doc)
    return bool(_mupdf.pdf_array_len(_get(form, "Fields"))) or is_xfa(doc)


def is_xfa(doc: pymupdf.Document) -> bool:
    return bool(_get(_acroform(doc), "XFA").m_internal)


def lock_reason(doc: pymupdf.Document) -> str | None:
    """Why NO field of this form may be filled, in plain words, or None."""
    if is_xfa(doc):
        return XFA_REASON
    if signing.has_signatures(doc):
        return SIGNED_REASON
    if not protect.Permissions.from_mask(int(doc.permissions)).can_fill_forms:
        return PERMISSION_REASON
    return None


def _iter_widgets(page: pymupdf.Page) -> Iterator:
    # Keep `page` referenced by the caller: a widget dies with its page.
    widget = _mupdf.pdf_first_widget(_mupdf.pdf_page_from_fz_page(page.this))
    while widget.m_internal:
        yield widget
        widget = _mupdf.pdf_next_widget(widget)


def _full_name(obj) -> str:
    return _mupdf.pdf_load_field_name(obj)


def _kind(obj) -> str:
    kind = _text(_inherited(obj, "FT"))
    flags = _mupdf.pdf_field_flags(obj)
    if kind == "Tx":
        return TEXT
    if kind == "Ch":
        return COMBO if flags & _CH_COMBO else LIST
    if kind == "Sig":
        return SIGNATURE
    if kind == "Btn" and not flags & _BTN_PUSH:
        return RADIO if flags & _BTN_RADIO else CHECKBOX
    return BUTTON


def _choices(obj) -> tuple[Choice, ...]:
    result = []
    for item in _items(_inherited(obj, "Opt")):
        if _mupdf.pdf_array_len(item) == 2:
            value, label = (_text(part) for part in _items(item))
            result.append(Choice(label, value))
        else:
            result.append(Choice(_text(item), _text(item)))
    return tuple(result)


def _selection(obj, choices: tuple[Choice, ...]) -> tuple[int, ...]:
    """Indices of the chosen options. ``V`` decides; ``I`` only settles which of
    several options with the same stored value is meant."""
    stored = _inherited(obj, "V")
    values = [_text(v) for v in _items(stored)] if _mupdf.pdf_is_array(stored) else []
    if not values and _text(stored):
        values = [_text(stored)]
    hints = [_mupdf.pdf_to_int(i) for i in _items(_inherited(obj, "I"))]
    picked = []
    for value in values:
        matches = [i for i, c in enumerate(choices) if c.value == value]
        matches = matches or [i for i, c in enumerate(choices) if c.label == value]
        if matches:
            picked.append(next((i for i in matches if i in hints), matches[0]))
    return tuple(sorted(set(picked)))


def _style(obj) -> str:
    """The text style (``DA``) of a field: its own, a parent's or the form's."""
    own = _text(_inherited(obj, "DA"))
    if own:
        return own
    pdf = _mupdf.pdf_get_bound_document(obj)
    shared = _text(_mupdf.pdf_dict_getp(_mupdf.pdf_trailer(pdf), "Root/AcroForm/DA"))
    return shared or "/Helv 0 Tf 0 g"


def _on_state(obj) -> str:
    return _mupdf.pdf_to_name(_mupdf.pdf_button_field_on_state(obj))


def _is_on(obj) -> bool:
    return _text(_get(obj, "AS")) not in ("", "Off")


def _action_script(obj, trigger: str) -> str:
    """The JavaScript of one of a field's events (``K`` keystroke, ``F`` format,
    ``V`` validate, ``C`` calculate), or ""."""
    script = _mupdf.pdf_dict_getp_inheritable(obj, f"AA/{trigger}/JS")
    return _mupdf.pdf_load_stream_or_string_as_utf8(script) if script.m_internal else ""


def _strip_comments(script: str) -> str:
    return re.sub(r"/\*.*?\*/|//[^\r\n]*", " ", script, flags=re.S)


def _entry_kind(obj) -> str:
    scripts = _strip_comments(_action_script(obj, "K") + "\n" + _action_script(obj, "F"))
    for needle, kind in (
        ("AFNumber_", "number"),
        ("AFPercent_", "percent"),
        ("AFDate_", "date"),
        ("AFTime_", "time"),
    ):
        if needle in scripts:
            return kind
    return ""


def _describe(page: pymupdf.Page, widget) -> FormField:
    obj = _mupdf.pdf_annot_obj(widget)
    kind = _kind(obj)
    flags = _mupdf.pdf_field_flags(obj)
    annot_flags = _mupdf.pdf_dict_get_int(obj, pymupdf.PDF_NAME("F"))
    choices = _choices(obj) if kind in (COMBO, LIST) else ()
    rect = pymupdf.Rect(_mupdf.pdf_bound_widget(widget)) * page.derotation_matrix
    entry = _entry_kind(obj) if kind in (TEXT, COMBO) else ""
    return FormField(
        page_index=page.number,
        xref=_mupdf.pdf_to_num(obj),
        name=_full_name(obj),
        label=_text(_inherited(obj, "TU")),
        kind=kind,
        bbox=tuple(rect.normalize()),
        value="" if kind in (BUTTON, SIGNATURE) else _stored(obj),
        checked=kind in (CHECKBOX, RADIO) and _is_on(obj),
        choices=choices,
        selected=_selection(obj, choices) if choices else (),
        max_length=_mupdf.pdf_to_int(_inherited(obj, "MaxLen")) if kind == TEXT else 0,
        multiline=kind == TEXT and bool(flags & _TX_MULTILINE),
        comb=kind == TEXT and bool(flags & _TX_COMB) and not flags & _TX_MULTILINE,
        editable=kind == COMBO and bool(flags & _CH_EDIT),
        multi_select=kind == LIST and bool(flags & _CH_MULTI),
        read_only=bool(flags & _READ_ONLY),
        required=bool(flags & _REQUIRED),
        visible=not annot_flags & (_F_INVISIBLE | _F_HIDDEN | _F_NO_VIEW),
        prints=bool(annot_flags & _F_PRINT) and not annot_flags & _F_HIDDEN,
        signed=kind == SIGNATURE and bool(_inherited(obj, "V").m_internal),
        align=("left", "center", "right")[_mupdf.pdf_to_int(_inherited(obj, "Q")) % 3],
        font_size=_font_size(obj),
        rotation=_mupdf.pdf_to_int(_get(_get(obj, "MK"), "R")) % 360,
        entry=entry,
        decimal_comma=entry in ("number", "percent") and _number_style(obj)[0] in (2, 3),
    )


def _stored(obj) -> str:
    value = _inherited(obj, "V")
    if _mupdf.pdf_is_array(value):
        return "\n".join(_text(v) for v in _items(value))
    return _text(value)


def fields_on_page(doc: pymupdf.Document, n: int) -> list[FormField]:
    """Every box on page ``n`` in the order Tab should visit them.

    That is the order they are stored in. Position decides only when the page
    asks for row or column order (``/Tabs`` of ``R`` or ``C``).
    """
    page = doc[n]
    found = [_describe(page, w) for w in _iter_widgets(page)]
    order = _text(_mupdf.pdf_dict_gets(_mupdf.pdf_page_from_fz_page(page.this).obj(), "Tabs"))
    if order in ("R", "C"):
        return _by_position(page, found, by_row=order == "R")
    return found


def _by_position(page: pymupdf.Page, found: list[FormField], *, by_row: bool) -> list[FormField]:
    """Row or column order as the page is VIEWED, with boxes that mostly overlap
    along the other axis counted as one row (or column)."""

    def span(f: FormField):
        rect = pymupdf.Rect(f.bbox) * page.rotation_matrix
        rect.normalize()
        return (rect.y0, rect.y1, rect.x0) if by_row else (rect.x0, rect.x1, rect.y0)

    lines: list[list[tuple[float, FormField]]] = []
    end = 0.0
    for low, high, along, item in sorted(((*span(f), f) for f in found), key=lambda t: t[:3]):
        if lines and (low + high) / 2 < end:
            lines[-1].append((along, item))
        else:
            lines.append([(along, item)])
            end = high
    return [item for line in lines for _, item in sorted(line, key=lambda pair: pair[0])]


def find_field(doc: pymupdf.Document, n: int, xref: int) -> FormField:
    """The box with this xref, as it stands now. Raises :class:`FormError`."""
    page = doc[n]
    for widget in _iter_widgets(page):
        if _mupdf.pdf_to_num(_mupdf.pdf_annot_obj(widget)) == xref:
            return _describe(page, widget)
    raise FormError("That field is no longer on the page.")


# --------------------------------------------------------------------------
# One change to a form
# --------------------------------------------------------------------------
# Everything a script or a fill can alter on a field. AP is redrawn, not copied.
_STATE_KEYS = ("V", "AS", "F", "DA", "MK", "BS", "RV", "I", "TI")


_FIGURE = r"\bevent\s*(?:\.\s*value\b|\[\s*[\"']value[\"']\s*\])"
_SETS_FIGURE = re.compile(_FIGURE + r"\s*(?:[-+*/%]?=(?!=)|\+\+|--)|\bAFSimple_Calculate\b")
# A figure built up in steps: "+=", or "event.value = event.value + ...".
_ADDS_UP = re.compile(_FIGURE + r"\s*(?:[-+*/%]=|\+\+|--|=(?!=)[^;\n]*" + _FIGURE + ")")
_FUNCTION = re.compile(r"\bfunction\s+(\w+)\s*\(|\b(\w+)\s*=\s*function\b")
_QUOTED = re.compile(r"\"([^\"\n]*)\"|'([^'\n]*)'")


class _Session:
    def __init__(self, doc: pymupdf.Document) -> None:
        self.doc = doc
        self.pdf = _pdf(doc)
        # Pages stay referenced for the whole change: widgets die with them.
        self.pages = {n: doc[n] for n in range(doc.page_count) if _has_widgets(doc, n)}
        self.widgets: dict[int, tuple[int, object]] = {}
        for n, page in self.pages.items():
            for widget in _iter_widgets(page):
                xref = _mupdf.pdf_to_num(_mupdf.pdf_annot_obj(widget))
                if xref:  # a box stored inside the page has no number to go by
                    self.widgets[xref] = (n, widget)
        self.nodes = self._collect_nodes()
        self.before = self._capture()
        self.too_long: dict[int, bool] = {}
        self.typed = 0  # the field whose value the user typed, kept word for word
        self.failed: set[str] = set()  # totals that could not be worked out
        self._bodies: dict[str, str] | None = None
        self._start_scripts()

    # --- field state ----------------------------------------------------
    def _collect_nodes(self) -> dict[int, object]:
        """Every field dictionary by xref: the boxes and all their parents."""
        nodes: dict[int, object] = {}
        for _, widget in self.widgets.values():
            obj = _mupdf.pdf_annot_obj(widget)
            while obj.m_internal and _mupdf.pdf_to_num(obj) not in nodes:
                nodes[_mupdf.pdf_to_num(obj)] = obj
                obj = _get(obj, "Parent")
        return nodes

    def _capture(self) -> dict[int, dict[str, object]]:
        return {
            xref: {
                key: _mupdf.pdf_deep_copy_obj(_mupdf.pdf_resolve_indirect_chain(value))
                for key in _STATE_KEYS
                if (value := _get(obj, key)).m_internal and not _mupdf.pdf_is_stream(value)
            }
            for xref, obj in self.nodes.items()
        }

    def _differs(self, xref: int, keys: Iterable[str] = _STATE_KEYS) -> bool:
        obj, old = self.nodes[xref], self.before[xref]
        for key in keys:
            now, was = _get(obj, key), old.get(key)
            if was is None:
                if now.m_internal and not _mupdf.pdf_is_stream(now):
                    return True
            elif not now.m_internal or _mupdf.pdf_objcmp_resolve(now, was):
                return True
        return False

    def rollback(self) -> None:
        """Put every field back exactly as it was before the change."""
        for xref, obj in self.nodes.items():
            old = self.before[xref]
            for key in _STATE_KEYS:
                now, was = _get(obj, key), old.get(key)
                if was is None:
                    if now.m_internal and not _mupdf.pdf_is_stream(now):
                        _mupdf.pdf_dict_dels(obj, key)
                elif not now.m_internal or _mupdf.pdf_objcmp_resolve(now, was):
                    _mupdf.pdf_dict_puts(obj, key, _mupdf.pdf_deep_copy_obj(was))
            _mupdf.pdf_clean_obj(obj)
        self.pdf.m_internal.recalculate = 0
        self.pdf.m_internal.resynth_required = 0

    # --- scripts --------------------------------------------------------
    def _start_scripts(self) -> None:
        """Switch the form's scripts on, once per open document. Undo, redo and
        save reopen the document, which switches them off again."""
        if _mupdf.pdf_js_supported(self.pdf):
            return
        _mupdf.pdf_enable_js(self.pdf)
        names = [name for obj in self.nodes.values() if (name := _full_name(obj))]
        sample = f"getField({json.dumps(names[0])})" if names else "null"
        script = _SCRIPT.replace("@SAMPLE@", sample)
        self.run(script.replace("@KIDS@", json.dumps(self._groups())))
        # The document's own start-up scripts have now run. They may define
        # functions the fields need, but they must not overwrite an answer.
        self.rollback()

    def run(self, code: str) -> str:
        return _mupdf.ll_pdf_js_execute(self.pdf.m_internal.js, "pdf-editor", code) or ""

    def _groups(self) -> dict[str, list[str]]:
        """Group name -> names of the fields under it (a sum may list a group)."""
        groups: dict[str, list[str]] = {}
        for xref in self.widgets:
            name = _full_name(self.nodes[xref])
            parts = name.split(".")
            for i in range(1, len(parts)):
                members = groups.setdefault(".".join(parts[:i]), [])
                if name not in members:
                    members.append(name)
        return groups

    # --- totals ---------------------------------------------------------
    def calculate(self) -> None:
        """``pdf_calculate_form``, one field at a time, so that a result that is
        not a number is blanked BEFORE the next total reads it."""
        lent = self._lend_values()
        for obj in _items(_get(_acroform(self.doc), "CO")):
            before = _mupdf.pdf_deep_copy_obj(_inherited(obj, "V"))
            if not self._calculate_one(obj):
                parts = _full_name(obj).split(".")  # a sum may name its whole group
                self.failed |= {".".join(parts[: i + 1]) for i in range(len(parts))}
                if _mupdf.pdf_field_flags(obj) & _READ_ONLY:
                    # Its old figure belongs to the old entries. A box people
                    # can type in keeps what they typed.
                    before = _mupdf.pdf_new_text_string("")
                if _stored(obj):
                    _mupdf.pdf_dict_puts(_head(obj), "V", before)
            self._blank_if_broken(obj)
        for obj, value in lent:
            if not _mupdf.pdf_objcmp_resolve(_get(obj, "V"), value):
                _mupdf.pdf_dict_dels(obj, "V")
        # A script can also write to a field that has no calculation of its own.
        for xref, obj in self.nodes.items():
            if xref != self.typed and self._differs(xref, ("V",)):
                self._blank_if_broken(obj)
                if _get(obj, "T").m_internal and _kind(obj) in (TEXT, COMBO, LIST):
                    _drop_copies(obj)
        self.pdf.m_internal.recalculate = 0

    def _lend_values(self) -> list:
        """Give each field the value only its boxes hold, for the scripts to read.
        ``calculate`` takes it back unless a script changed it."""
        lent = []
        for obj in self.nodes.values():
            if not _get(obj, "T").m_internal or _inherited(obj, "V").m_internal:
                continue
            number = _mupdf.pdf_to_num(obj)
            for kid in _kids(obj):
                if not _get(kid, "V").m_internal or _mupdf.pdf_to_num(_head(kid)) != number:
                    continue
                if _kind(kid) in (CHECKBOX, RADIO) and not _is_on(kid):
                    continue
                value = _mupdf.pdf_deep_copy_obj(_get(kid, "V"))
                _mupdf.pdf_dict_puts(obj, "V", value)
                lent.append((obj, value))
                break
        return lent

    def _with_helpers(self, code: str) -> str:
        """``code`` and the form's own functions it calls, without comments."""
        if self._bodies is None:
            self._bodies = {}
            tree = _mupdf.pdf_load_name_tree(self.pdf, _mupdf.pdf_new_name("JavaScript"))
            for i in range(_mupdf.pdf_dict_len(tree)):
                script = _get(_mupdf.pdf_dict_get_val(tree, i), "JS")
                if script.m_internal:
                    text = _strip_comments(_mupdf.pdf_load_stream_or_string_as_utf8(script))
                    starts = list(_FUNCTION.finditer(text))
                    ends = [*(m.start() for m in starts[1:]), len(text)]
                    for m, end in zip(starts, ends, strict=True):
                        self._bodies[m.group(1) or m.group(2)] = text[m.start() : end]
        text, called = _strip_comments(code), set()
        while more := {n for n in self._bodies if n not in called and re.search(rf"\b{n}\b", text)}:
            called |= more
            text += "\n" + "\n".join(self._bodies[n] for n in sorted(more))
        return text

    def _calculate_one(self, obj) -> bool:
        """Work out one total. False when its script should have set a figure but
        failed before the figure was whole, or it reads a total that failed.
        MuPDF doesn't report that, so the script is watched."""
        action = _mupdf.pdf_dict_getp_inheritable(obj, "AA/C")
        original = _get(action, "JS")
        if not original.m_internal:
            return True
        code = _mupdf.pdf_load_stream_or_string_as_utf8(original)
        self.run("var pdfed_done = false;")
        marked = _mupdf.pdf_new_text_string(f"pdfed_watch();\n{code}\n;pdfed_done = true;")
        _mupdf.pdf_dict_puts(action, "JS", marked)
        try:
            _mupdf.pdf_field_event_calculate(self.pdf, obj)
        finally:
            _mupdf.pdf_dict_puts(action, "JS", original)
        done, figure = json.loads(self.run("[pdfed_done, pdfed_set]"))
        if done and not self.failed:
            return True
        text = self._with_helpers(code)
        steps = len(_SETS_FIGURE.findall(text))
        quoted = {n.strip() for pair in _QUOTED.findall(text) for n in "".join(pair).split(",")}
        if self.failed & quoted:  # it reads a total that could not be worked out
            return not (steps or figure)
        if done or not steps:
            return True
        # The figure is whole only if one plain step sets it.
        return figure and steps == 1 and not _ADDS_UP.search(text)

    def _blank_if_broken(self, obj) -> None:
        value = _get(obj, "V")
        word = _text(value).strip().lower() if _mupdf.pdf_is_string(value) else ""
        if word in _NOT_A_VALUE:
            totals = {_mupdf.pdf_to_num(o) for o in _items(_get(_acroform(self.doc), "CO"))}
            for xref, entry in self.nodes.items():
                typed = _get(entry, "V")
                if xref not in totals and _text(typed).strip().lower() == word:
                    # Somebody's name, repeated here. MuPDF makes "Nan" a number.
                    _mupdf.pdf_dict_puts(obj, "V", _mupdf.pdf_deep_copy_obj(typed))
                    return
            _mupdf.pdf_dict_puts(obj, "V", _mupdf.pdf_new_text_string(""))

    # --- drawing --------------------------------------------------------
    def finish(self) -> tuple[int, ...]:
        """Redraw the boxes that changed and return the pages they are on."""
        pages: set[int] = set()
        redraw = []
        for xref, obj in self.nodes.items():
            if self._differs(xref, ("V",)):  # formatted text would show the old value
                for node in (obj, *_kids(obj)):
                    _mupdf.pdf_dict_dels(node, "RV")
        for xref, (n, widget) in self.widgets.items():
            obj = self.nodes[xref]
            changed = self._looks_different(xref)
            if changed:
                pages.add(n)
            kind = _kind(obj)
            if changed and (kind in (TEXT, COMBO, LIST) or not _get(obj, "AP").m_internal):
                redraw.append((n, widget, obj, kind))
            else:
                # MuPDF would replace the form's own tick marks with plain ones.
                _mupdf.pdf_clean_obj(obj)
        self._draw(redraw, trial=True)
        again = []
        for item in redraw:
            _, _, obj, kind = item
            if kind == LIST:
                _highlight_rows(self.pdf, obj)
            elif self._is_trial(obj, kind):
                too_long = _finish_line(self.pdf, obj, _font_size(obj))
                if too_long is None:
                    again.append(item)  # MuPDF drew it plainly, so no trial was needed
                else:
                    self.too_long[_mupdf.pdf_to_num(obj)] = too_long
        self._draw(again, trial=False)
        for obj in self.nodes.values():
            _mupdf.pdf_clean_obj(obj)
        self.pdf.m_internal.resynth_required = 0
        return tuple(sorted(pages))

    def _draw(self, items: list, *, trial: bool) -> None:
        """Have MuPDF draw these boxes. It draws from the field itself, so what
        should be SEEN is swapped in and the stored values are put back after."""
        swapped = []
        for _, widget, obj, kind in items:
            for key, value in self._drawn_as(obj, kind, trial):
                own = _get(obj, key)
                original = _mupdf.pdf_deep_copy_obj(own) if own.m_internal else None
                swapped.append((obj, key, original))
                if value is None:
                    _mupdf.pdf_dict_dels(obj, key)
                else:
                    _mupdf.pdf_dict_puts(obj, key, value)
            _mupdf.pdf_annot_request_resynthesis(widget)
        if items:
            self.pdf.m_internal.resynth_required = 1
            for n in {n for n, *_ in items}:
                _mupdf.pdf_update_page(_mupdf.pdf_page_from_fz_page(self.pages[n].this))
        for obj, key, original in swapped:
            if original is None:
                _mupdf.pdf_dict_dels(obj, key)
            else:
                _mupdf.pdf_dict_puts(obj, key, original)

    def _is_trial(self, obj, kind: str) -> bool:
        """Whether a one-line box is first drawn small and then scaled up.

        MuPDF lays out text beyond its basic fonts (macrons, for one) as a
        paragraph even in a one-line box, so words that reach the edge would
        wrap out of sight. Drawn small it cannot wrap; :func:`_finish_line`
        then measures it and gives it its real size.
        """
        if kind not in (TEXT, COMBO) or _mupdf.pdf_field_flags(obj) & _TX_MULTILINE * (
            kind == TEXT
        ):
            return False
        try:
            self.shown_text(obj).encode("cp1252")
        except UnicodeEncodeError:
            return True
        return False

    def _looks_different(self, xref: int) -> bool:
        if _kind(self.nodes[xref]) in (CHECKBOX, RADIO):
            # Which button of a group is lit is its own AS, not the shared value.
            return self._differs(xref, ("AS", "F", "MK", "BS"))
        while xref:
            if self._differs(xref):
                return True
            xref = _mupdf.pdf_to_num(_get(self.nodes[xref], "Parent"))
        return False

    def shown_text(self, obj) -> str:
        """The text a filled box displays, after the form's own formatting."""
        choices = _choices(obj)
        picked = _selection(obj, choices)
        if picked:
            return choices[picked[0]].label
        stored = _stored(obj)
        shown = _mupdf.pdf_field_event_format(self.pdf, obj)
        return stored if shown is None else shown

    def _drawn_as(self, obj, kind: str, trial: bool) -> list[tuple[str, object]]:
        """(key, value) pairs to swap in while MuPDF draws this box; a value of
        None hides the key."""
        if kind == LIST:
            # It draws only the options held by the box itself, not its parent's.
            inherited = _inherited(obj, "Opt")
            needed = inherited.m_internal and not _get(obj, "Opt").m_internal
            return [("Opt", inherited)] if needed else []
        if kind not in (TEXT, COMBO):
            return []
        swaps = []
        if _get(obj, "DS").m_internal:
            swaps.append(("DS", None))  # a second style, which would overrule DA
        shown = self.shown_text(obj)
        if kind == COMBO and shown != _stored(obj):
            # It draws a drop-down's stored value ("4.333333"), not its label.
            swaps.append(("V", _mupdf.pdf_new_text_string(shown)))
        size = _font_size(obj)
        if trial and self._is_trial(obj, kind):
            wanted = _trial_size(obj, shown)
        elif shown and not size:
            wanted = _fit(obj, kind, shown)[0]
        else:
            return swaps
        sized = _SIZE_IN_DA.sub(lambda m: f"{m.group(1)}{wanted:g}{m.group(3)}", _style(obj), 1)
        swaps.append(("DA", _mupdf.pdf_new_text_string(sized)))
        return swaps


# --------------------------------------------------------------------------
# Measuring
# --------------------------------------------------------------------------
_LINE_HEIGHT = 1.2  # the taller of the two spacings MuPDF uses for fields
_LARGEST_AUTO, _SMALLEST_AUTO = 12.0, 4.0


_SIZE_IN_DA = re.compile(r"(/\S+\s+)(-?[\d.]+)(\s+Tf)")


def _font_size(obj) -> float:
    """The size a field asks for; 0 means automatic."""
    found = _SIZE_IN_DA.search(_style(obj))
    return abs(float(found.group(2))) if found else 0.0


def _inside(obj) -> tuple[float, float]:
    """Width and height available for text, along the text's own direction."""
    rect = _mupdf.pdf_to_rect(_get(obj, "Rect"))
    width, height = abs(rect.x1 - rect.x0), abs(rect.y1 - rect.y0)
    if _mupdf.pdf_to_int(_get(_get(obj, "MK"), "R")) % 180:
        width, height = height, width
    style = _get(_get(obj, "BS"), "W")
    padding = 4 * (_mupdf.pdf_to_real(style) if style.m_internal else 1.0)
    return max(width - padding, 1.0), max(height - padding, 1.0)


def _trial_size(obj, text: str) -> float:
    """Small enough that the text cannot wrap, whichever font it is drawn in."""
    width, height = _inside(obj)
    length = pymupdf.Font("helv").text_length(text, 1.0)
    return min(height, 0.4 * width / max(length, 1.0))


def _fit(obj, kind: str, text: str) -> tuple[float, bool]:
    """(font size, whether the text is too big for the box).

    An automatic size (0) shrinks to fit. MuPDF does that only for one-line text
    in its basic fonts: text with macrons would run out of the box, and
    several lines would always be drawn at 12 points.
    """
    width, height = _inside(obj)
    size = _font_size(obj)
    found = _SIZE_IN_DA.search(_style(obj))
    font = pymupdf.Font(_measuring_font(found.group(1).strip("/ ") if found else ""))
    flags = _mupdf.pdf_field_flags(obj)
    if kind == TEXT and flags & _TX_MULTILINE:
        width = max(width - 2.0, 1.0)  # the paragraph layout keeps 2 points more

        def fits(points: float) -> bool:
            return _line_count(font, text, points, width) * points * _LINE_HEIGHT <= height

        if size:
            return size, not fits(size)
        size = _LARGEST_AUTO
        while size > _SMALLEST_AUTO and not fits(size):
            size -= 0.5
        return size, not fits(size)
    if kind == TEXT and flags & _TX_COMB:
        return size or min(height, _LARGEST_AUTO), False
    length = font.text_length(text, 1.0)
    if size:
        return size, length * size > width + 0.5
    # A hair under the full width: at exactly full width the last word wraps
    # onto a second line, out of sight.
    size = min(height, int(width * 9.9 / length) / 10 if length else _LARGEST_AUTO)
    return max(size, _SMALLEST_AUTO), size < _SMALLEST_AUTO


def _measuring_font(name: str) -> str:
    """MuPDF draws fields in a standard font picked by the short name."""
    known = {"cour": "cour", "tiro": "tiro", "times": "tiro", "helv": "helv"}
    known |= {"hebo": "hebo", "cobo": "cobo", "tibo": "tibo"}
    return known.get(name[:5].lower(), known.get(name[:4].lower(), "helv"))


def _line_count(font: pymupdf.Font, text: str, size: float, width: float) -> int:
    count = 0
    for paragraph in text.split("\n"):
        count += 1
        used = 0.0
        for word in re.findall(r"\S+\s*|\s+", paragraph):
            length = font.text_length(word.rstrip(), size)
            if used and used + length > width:
                count += 1
                used = 0.0
            while length > width:  # a single word longer than the box
                count += 1
                length -= width
            used += font.text_length(word, size) if used or length else length
    return count


def _has_widgets(doc: pymupdf.Document, n: int) -> bool:
    return any(kind == pymupdf.PDF_ANNOT_WIDGET for _, kind, *_ in doc.page_annot_xrefs(n))


def box_rects(doc: pymupdf.Document, n: int) -> list[tuple]:
    """Where page ``n`` has form boxes that text must not be printed over."""
    if not _has_widgets(doc, n):
        return []
    boxes = [f.bbox for f in fields_on_page(doc, n) if f.visible]
    return [b for b in boxes if b[2] - b[0] >= 1 and b[3] - b[1] >= 1]


def empty_signature_rects(doc: pymupdf.Document, n: int) -> list[tuple]:
    """Where page ``n`` has a signature box nobody has signed."""
    if not _has_widgets(doc, n):
        return []
    return [f.bbox for f in fields_on_page(doc, n) if f.kind == SIGNATURE and not f.signed]


def _head(obj):
    """The dictionary that carries a field's value: the nearest one with a name."""
    while not _get(obj, "T").m_internal and _get(obj, "Parent").m_internal:
        obj = _get(obj, "Parent")
    return obj


def _begin(doc: pymupdf.Document) -> _Session:
    reason = lock_reason(doc)
    if reason:
        raise FieldLocked(reason)
    return _Session(doc)


def _drop_usage_rights(doc: pymupdf.Document) -> None:
    """Remove Adobe's "Reader may save this form" seal. ANY other program's save
    breaks it, and Reader then refuses to work with the whole file."""
    perms = _mupdf.pdf_dict_getp(_mupdf.pdf_trailer(_pdf(doc)), "Root/Perms")
    for key in ("UR", "UR3"):
        if _get(perms, key).m_internal:
            _mupdf.pdf_dict_dels(perms, key)


# --------------------------------------------------------------------------
# Filling
# --------------------------------------------------------------------------
def fill(
    doc: pymupdf.Document, n: int, xref: int, value: str | bool | int | Iterable[int]
) -> FillResult:
    """Fill the box ``xref`` on page ``n`` and update the form's totals.

    ``value`` depends on the field: text for a text box; True/False for a tick
    box or radio button; an option index for a drop-down (or text, if it takes
    typing); option indices for a list. "" and an empty list clear a field.

    Raises :class:`FieldLocked` or :class:`EntryRefused` with a plain-words
    reason and leaves the document exactly as it was.
    """
    reason = lock_reason(doc)
    if reason:
        raise FieldLocked(reason)
    if not xref:
        raise FieldLocked(INLINE_REASON)
    target = find_field(doc, n, xref)
    if target.kind == BUTTON:
        raise FieldLocked("That is a button, not a box that can be filled in.")
    if target.kind == SIGNATURE:
        raise FieldLocked("That is a signature box. It is filled by signing the document.")
    if target.read_only:
        raise FieldLocked(READ_ONLY_REASON)
    if target.kind in (CHECKBOX, RADIO):
        return _fill_button(doc, target, bool(value))
    if target.kind == LIST:
        return _fill_list(doc, target, value)
    if target.kind == COMBO:
        return _fill_combo(doc, target, value)
    return _fill_text(doc, target, str(value))


def _change(doc: pymupdf.Document, target: FormField, store) -> FillResult:
    """Run ``store(session, widget, obj)`` as one all-or-nothing change."""
    session = _begin(doc)
    _, widget = session.widgets[target.xref]
    obj = session.nodes[target.xref]
    try:
        if target.kind in (TEXT, COMBO, LIST):
            _drop_copies(_head(obj))
        store(session, widget, obj)
        session.calculate()
    except BaseException:
        session.rollback()
        raise
    pages = session.finish()
    if pages:
        _drop_usage_rights(doc)
    shown = session.shown_text(obj) if target.kind in (TEXT, COMBO) else ""
    overflow = session.too_long.get(target.xref)
    if overflow is None:
        overflow = bool(shown) and _fit(obj, target.kind, shown)[1]
    return FillResult(bool(pages), pages, _stored(obj), overflow)


def _fill_text(doc: pymupdf.Document, target: FormField, raw: str) -> FillResult:
    text = _clean_text(raw, target.multiline)
    session_obj = _raw_object(doc, target)
    flags = _mupdf.pdf_field_flags(session_obj)
    if flags & _TX_PASSWORD:
        raise FieldLocked(
            "This is a password box. A password saved in a PDF can be read by anyone, "
            "so this app doesn't fill it in."
        )
    if flags & _TX_FILE:
        raise FieldLocked("This box attaches a file, which this app doesn't support.")
    if text == target.typed_value:
        text = target.value
    else:
        text = _tidy_entry(session_obj, target.entry, text)
    if target.max_length and len(text) > target.max_length:
        raise EntryRefused(f"This box holds {_count(target.max_length, 'character')} at most.")
    if text == target.value:
        return FillResult(False, (), text)

    def store(session: _Session, widget, obj) -> None:
        _store_text(session, widget, obj, text, target.entry)
        for node in {_mupdf.pdf_to_num(o): o for o in (obj, _head(obj))}.values():
            # Formatted text left by another program would be drawn instead.
            _mupdf.pdf_dict_dels(node, "RV")

    return _change(doc, target, store)


def _store_text(session: _Session, widget, obj, text: str, entry: str) -> None:
    """Store ``text`` through the form's own rules, or raise EntryRefused."""
    if not _mupdf.pdf_set_text_field_value(widget, text):
        raise EntryRefused(_refusal(session, obj, text, entry))
    stored = _stored(obj)
    if stored.strip().lower() in _NOT_A_VALUE and stored != text:
        raise EntryRefused(_refusal(session, obj, text, entry))
    if stored == text:
        session.typed = _mupdf.pdf_to_num(_head(obj))
    shown = session.shown_text(obj)
    if "nan" in shown.lower() and "nan" not in text.lower():
        raise EntryRefused(_refusal(session, obj, text, entry))


def _fill_button(doc: pymupdf.Document, target: FormField, on: bool) -> FillResult:
    if on == target.checked:
        return FillResult(False, (), target.value)
    flags = _mupdf.pdf_field_flags(_raw_object(doc, target))
    if target.kind == RADIO and not on and flags & _BTN_NO_TOGGLE_OFF:
        # One of the group must stay chosen; choosing another one changes it.
        return FillResult(False, (), target.value)

    def store(session: _Session, widget, obj) -> None:
        _mupdf.pdf_toggle_widget(widget)
        if target.kind == RADIO and on and not flags & _BTN_UNISON:
            # MuPDF switches every button with this value on. That is right only
            # when the form asks for its buttons to switch together.
            for other in _kids(_head(obj)):
                if _mupdf.pdf_to_num(other) != target.xref and _is_on(other):
                    _mupdf.pdf_dict_puts(other, "AS", _mupdf.pdf_new_name("Off"))
        if _button_script(obj):
            _mupdf.pdf_annot_event_up(widget)

    return _change(doc, target, store)


def _kids(obj) -> list:
    """The boxes at the bottom of a field's tree."""
    kids = _items(_get(obj, "Kids"))
    return [leaf for kid in kids for leaf in _kids(kid)] if kids else [obj]


def _drop_copies(obj) -> None:
    """Only the named field holds the value. A box with a copy of its own would
    go on showing the old one. A value held by the boxes alone moves up."""
    for kid in _items(_get(obj, "Kids")):
        if _get(kid, "T").m_internal:
            continue
        _drop_copies(kid)
        copy = _get(kid, "V")
        if copy.m_internal:
            if not _get(obj, "V").m_internal:
                _mupdf.pdf_dict_puts(obj, "V", copy)
            _mupdf.pdf_dict_dels(kid, "V")


def _button_script(obj) -> str:
    """JavaScript a tick box or radio button runs when clicked, or ""."""
    action = _get(obj, "A")
    if not action.m_internal:
        action = _mupdf.pdf_dict_getp_inheritable(obj, "AA/U")
    if _text(_get(action, "S")) != "JavaScript":
        return ""
    return _mupdf.pdf_load_stream_or_string_as_utf8(_get(action, "JS"))


def _fill_combo(doc: pymupdf.Document, target: FormField, value) -> FillResult:
    index: int | None = None
    if isinstance(value, int) and not isinstance(value, bool):
        if not 0 <= value < len(target.choices):
            raise EntryRefused("That isn't one of the choices in this list.")
        index, text = value, target.choices[value].value
    else:
        text = _clean_text(str(value), multiline=False)
        matches = [i for i, c in enumerate(target.choices) if text in (c.label, c.value)]
        if matches:
            index, text = matches[0], target.choices[matches[0]].value
        elif text and not target.editable:
            raise EntryRefused("That isn't one of the choices in this list.")
        elif text and text == target.typed_value:
            text = target.value
        elif text:
            text = _tidy_entry(_raw_object(doc, target), target.entry, text)
    if text == target.value and target.selected == (() if index is None else (index,)):
        return FillResult(False, (), text)

    def store(session: _Session, widget, obj) -> None:
        if index is None:
            _store_text(session, widget, obj, text, target.entry)
        elif not _mupdf.pdf_set_choice_field_value(widget, text):
            raise EntryRefused(_refusal(session, obj, text, target.entry))
        _set_index(session.pdf, _head(obj), obj, () if index is None else (index,))

    return _change(doc, target, store)


def _fill_list(doc: pymupdf.Document, target: FormField, value) -> FillResult:
    if isinstance(value, str):
        labels = value.split("\n") if value else []
        picks = [
            next((i for i, c in enumerate(target.choices) if label in (c.label, c.value)), -1)
            for label in labels
        ]
    else:
        picks = [value] if isinstance(value, int) else list(value)
    if any(not 0 <= i < len(target.choices) for i in picks):
        raise EntryRefused("That isn't one of the choices in this list.")
    chosen = tuple(sorted(set(picks)))
    if len(chosen) > 1 and not target.multi_select:
        raise EntryRefused("Only one choice can be picked in this list.")
    if chosen == target.selected:
        return FillResult(False, (), target.value)

    def store(session: _Session, widget, obj) -> None:
        head = _head(obj)
        values = [target.choices[i].value for i in chosen]
        accepted = _mupdf.pdf_field_event_validate(session.pdf, obj, "\n".join(values))
        if not (accepted[0] if isinstance(accepted, tuple | list) else accepted):
            raise EntryRefused(_refusal(session, obj, "", ""))
        if not values:
            _mupdf.pdf_dict_dels(head, "V")
        elif len(values) == 1:
            _mupdf.pdf_dict_puts(head, "V", _mupdf.pdf_new_text_string(values[0]))
        else:
            array = _mupdf.pdf_new_array(session.pdf, len(values))
            for item in values:
                _mupdf.pdf_array_push(array, _mupdf.pdf_new_text_string(item))
            _mupdf.pdf_dict_puts(head, "V", array)
        _set_index(session.pdf, head, obj, chosen)
        _scroll_to(obj, chosen)

    return _change(doc, target, store)


def _scroll_to(obj, chosen: tuple[int, ...]) -> None:
    """Make sure the first chosen row of a list box is one of those in view."""
    if not chosen:
        return
    rect = _mupdf.pdf_to_rect(_get(obj, "Rect"))
    row = _font_size(obj) or _LARGEST_AUTO
    rows = max(1, int((abs(rect.y1 - rect.y0) - 4) / (row * _LINE_HEIGHT)))
    top = _mupdf.pdf_to_int(_get(obj, "TI"))
    if not top <= chosen[0] < top + rows:
        _mupdf.pdf_dict_puts(obj, "TI", _mupdf.pdf_new_int(chosen[0]))


def _set_index(pdf, head, obj, chosen: tuple[int, ...]) -> None:
    """Keep ``I`` in step with ``V``; readers may trust either one."""
    if _mupdf.pdf_to_num(obj) != _mupdf.pdf_to_num(head):
        _mupdf.pdf_dict_dels(obj, "I")
    if not chosen:
        _mupdf.pdf_dict_dels(head, "I")
        return
    array = _mupdf.pdf_new_array(pdf, len(chosen))
    for i in chosen:
        _mupdf.pdf_array_push_int(array, i)
    _mupdf.pdf_dict_puts(head, "I", array)


def _raw_object(doc: pymupdf.Document, target: FormField):
    return _mupdf.pdf_new_indirect(_pdf(doc), target.xref, 0)


# --------------------------------------------------------------------------
# Entries: tidying what was typed, and saying why it was refused
# --------------------------------------------------------------------------
def _clean_text(text: str, multiline: bool) -> str:
    """Drop characters a field cannot hold (a NUL would cut the value short)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    if not multiline:
        text = text.replace("\n", " ")
    return "".join(
        c for c in text if (c == "\n" or ord(c) >= 32) and not 0xD800 <= ord(c) <= 0xDFFF
    )


_GROUPED = {
    ",": re.compile(r"[+-]?[1-9]\d{0,2}(,\d{3})+(\.\d*)?"),
    ".": re.compile(r"[+-]?[1-9]\d{0,2}(\.\d{3})+(,\d*)?"),
}
_PLAIN_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)")
_COMMA_NUMBER = re.compile(r"[+-]?(\d+[.,]?\d*|[.,]\d+)")


def _number_style(obj) -> tuple[int, str]:
    """(separator style, currency) of a number box; styles 2 and 3 write
    1.234,56 and 1234,56."""
    call = re.search(
        r"AF(?:Number|Percent)_\w+\s*\(\s*\d+\s*,\s*(\d)(?:[^)]*?[\"']([^\"']*)[\"'])?",
        _strip_comments(_action_script(obj, "K") or _action_script(obj, "F")),
    )
    return (int(call.group(1)), (call.group(2) or "").strip()) if call else (0, "")


def _tidy_entry(obj, entry: str, text: str) -> str:
    """Accept a number the way people type it: "$1,234.50" is stored as 1234.50.
    MuPDF refuses the comma, and a stored comma would spoil the totals. A
    decimal comma is stored as a dot for the same reason."""
    if entry not in ("number", "percent"):
        return text
    if not text.strip():
        return ""
    style, currency = _number_style(obj)
    number = re.sub(r"[\s\u00a0\u202f$€£]", "", text)
    if currency:
        number = number.replace(currency, "")
    is_percent = entry == "percent" and number.endswith("%")
    number = number.removesuffix("%") if is_percent else number
    separator = "." if style in (2, 3) else ","
    if _GROUPED[separator].fullmatch(number):
        number = number.replace(separator, "")
    pattern = _COMMA_NUMBER if separator == "." else _PLAIN_NUMBER
    if not pattern.fullmatch(number):
        raise EntryRefused("This box takes numbers only.")
    number = number.replace(",", ".")
    if is_percent:
        try:
            number = format(Decimal(number) / 100, "f")
        except InvalidOperation as exc:  # pragma: no cover - the pattern rules it out
            raise EntryRefused("This box takes numbers only.") from exc
    return number


def _refusal(session: _Session, obj, text: str, entry: str) -> str:
    """The most helpful plain reason for an entry the form's scripts refused."""
    keystroke = _strip_comments(_action_script(obj, "K"))
    validate = _strip_comments(_action_script(obj, "V"))
    if entry in ("number", "percent") and "AFRange_Validate" not in validate:
        return "This box takes numbers only."
    if "AFRange_Validate" in validate:
        return _range_message(validate)
    if entry == "date":
        example = _date_example(session, keystroke)
        return (
            f"This box needs a date, written like {example}."
            if example
            else ("This box needs a date.")
        )
    if entry == "time":
        return "This box needs a time, such as 14:30."
    if "AFSpecial_KeystrokeEx" in keystroke:
        mask = re.search(r"AFSpecial_KeystrokeEx\s*\(\s*[\"']([^\"']*)", keystroke)
        if mask:
            return (
                f"This box needs an entry in the pattern {mask.group(1)}, "
                "where 9 is a digit, A is a letter and X is either."
            )
    special = re.search(r"AFSpecial_Keystroke\s*\(\s*(\d)", keystroke)
    if special:
        wanted = (
            "a 5-digit US ZIP code",
            "a 9-digit US ZIP code",
            "a US phone number with 7 or 10 digits",
            "a US Social Security number",
        )
        return f"This box needs {wanted[int(special.group(1)) % 4]}."
    alerts = re.findall(
        r"app\.alert\s*\(\s*(?:\{\s*cMsg\s*:\s*)?([\"'])(.*?)\1", keystroke + validate
    )
    if len({message for _, message in alerts}) == 1:
        return f"The form didn't accept that. It says: {alerts[0][1]}"
    return "The form doesn't accept that entry."


def _range_message(script: str) -> str:
    args = re.search(r"AFRange_Validate\s*\(([^)]*)\)", script)
    parts = [p.strip().strip("\"'") for p in args.group(1).split(",")] if args else []
    if len(parts) == 4:
        low = parts[1] if parts[0] == "true" else None
        high = parts[3] if parts[2] == "true" else None
        if low and high:
            return f"This box needs a number from {low} to {high}."
        if low:
            return f"This box needs a number that is {low} or more."
        if high:
            return f"This box needs a number that is {high} or less."
    return "That number is outside the range this box allows."


def _date_example(session: _Session, script: str) -> str:
    named = re.search(r"AFDate_KeystrokeEx\s*\(\s*([\"'][^\"']*[\"'])", script)
    numbered = re.search(r"AFDate_Keystroke\s*\(\s*(\d+)", script)
    if named:
        wanted = named.group(1)
    elif numbered:
        wanted = f"AFDate_oldFormats[{numbered.group(1)}]"
    else:
        return ""
    shown = session.run(f"util.printd({wanted}, new Date(2026, 11, 26, 14, 30, 0))")
    return shown.strip("\"'") if "Error" not in shown else ""


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


# --------------------------------------------------------------------------
# Reset
# --------------------------------------------------------------------------
_UNSUPPORTED = {
    "SubmitForm": "This button sends the form somewhere, which this app doesn't support. "
    "Save the file and send it yourself.",
    "ImportData": "This button loads answers from another file, which this app doesn't support.",
    "Launch": "This button opens another program or file, which this app doesn't support.",
    "URI": "This button opens a web page, which this app doesn't support.",
    "JavaScript": "This button runs a script that this app doesn't support.",
}


def button_action(doc: pymupdf.Document, n: int, xref: int) -> ButtonAction:
    """What pressing the push button ``xref`` should do."""
    target = find_field(doc, n, xref)
    if target.kind != BUTTON:
        raise FormError("That isn't a button.")
    obj = _raw_object(doc, target)
    action = _get(obj, "A")
    if not action.m_internal:
        action = _mupdf.pdf_dict_getp_inheritable(obj, "AA/U")
    if not action.m_internal:
        action = _mupdf.pdf_dict_getp_inheritable(obj, "AA/D")
    if not action.m_internal:
        return ButtonAction("none", "This button doesn't do anything.")
    kind = _text(_get(action, "S"))
    if kind == "ResetForm":
        listed = _items(_get(action, "Fields"))
        names = tuple(
            _text(item) if _mupdf.pdf_is_string(item) else _full_name(item) for item in listed
        )
        return ButtonAction(
            "reset", "", names, bool(_mupdf.pdf_to_int(_get(action, "Flags")) & 1) or not names
        )
    if kind == "JavaScript":
        script = _strip_comments(_mupdf.pdf_load_stream_or_string_as_utf8(_get(action, "JS")))
        call = re.search(r"resetForm\s*\(\s*(\[[^\]]*\]|)\s*\)", script)
        if call:
            names = tuple(m[1] for m in re.findall(r"([\"'])(.*?)\1", call.group(1)))
            return ButtonAction("reset", "", names, not names)
    return ButtonAction(
        "unsupported", _UNSUPPORTED.get(kind, "This app doesn't support what this button does.")
    )


def reset(doc: pymupdf.Document, names: Iterable[str] = (), *, exclude: bool = True) -> FillResult:
    """Put fields back to their original values and update the totals.

    ``names`` are fields or groups: with ``exclude`` they are the ones to LEAVE
    alone (none by default, so everything resets), otherwise the only ones to
    reset. MuPDF's own ``pdf_reset_form`` is not used: it resets nothing when a
    button names no fields, which is how the common "reset everything" button
    is stored.
    """
    listed = tuple(names)
    session = _begin(doc)
    try:
        heads = {}
        for xref in session.widgets:
            obj = session.nodes[xref]
            name = _full_name(obj)
            hit = any(name == item or name.startswith(item + ".") for item in listed)
            if hit != exclude and _kind(obj) in FILLABLE:
                head = _head(obj)
                heads[_mupdf.pdf_to_num(head)] = head
        for head in heads.values():
            _mupdf.pdf_field_reset(session.pdf, head)
            leaves = _kids(head)
            for node in (head, *leaves):
                _mupdf.pdf_dict_dels(node, "RV")
            if _kind(leaves[0]) in (COMBO, LIST):
                _set_index(session.pdf, head, head, ())
                _set_index(session.pdf, head, head, _selection(leaves[0], _choices(leaves[0])))
        session.calculate()
    except BaseException:
        session.rollback()
        raise
    pages = session.finish()
    if pages:
        _drop_usage_rights(doc)
    return FillResult(bool(pages), pages)


# --------------------------------------------------------------------------
# Finishing MuPDF's drawing of a box
# --------------------------------------------------------------------------
_NUM = rb"(-?[\d.]+)"
_CLIP = re.compile(_NUM + rb" " + _NUM + rb" " + _NUM + rb" " + _NUM + rb" re\nW\nn\n")
# Text outside MuPDF's basic fonts (macrons, for one) is laid out by its HTML
# engine instead, upside down and with the letters as glyph numbers.
_ONE = rb"(?:1|1\.0000\d*|0?\.9999\d*)"  # float dust: MuPDF can write .99999997
_RICH = re.compile(_ONE + rb" 0 0 -" + _ONE + rb" -?[\d.]+ " + _NUM + rb" cm\n")
_LAYOUT_CLIP = re.compile(rb"(cm\nq\n)" + _NUM + rb" [-\d.]+ " + _NUM + rb" [-\d.]+ re\nW n\n")
_RICH_START = re.compile(_ONE + rb" 0 0 -" + _ONE + rb" " + _NUM + rb" " + _NUM + rb" Tm\n")


def _appearance(obj):
    stream = _mupdf.pdf_dict_getp(obj, "AP/N")
    if not _mupdf.pdf_is_stream(stream):
        return stream, b""
    return stream, _mupdf.pdf_load_stream(stream).fz_buffer_extract_copy()


def _write_appearance(pdf, stream, data: bytes) -> None:
    _mupdf.pdf_update_stream(pdf, stream, _mupdf.fz_new_buffer_from_copied_data(data), 0)


def _highlight_rows(pdf, obj) -> None:
    """Shade the chosen rows of a list box, which MuPDF leaves out."""
    chosen = _selection(obj, _choices(obj))
    stream, data = _appearance(obj)
    clip = _CLIP.search(data)
    size_found = re.search(rb"/\S+ " + _NUM + rb" Tf", data)
    if not chosen or not clip or not size_found:
        return
    size = float(size_found.group(1))
    rich, rich_start = _RICH.search(data), _RICH_START.search(data)
    if rich and rich_start:
        row, baseline = size * 1.2, float(rich.group(1)) - float(rich_start.group(2))
    else:
        start = re.search(_NUM + rb" " + _NUM + rb" Td\n", data)
        if not start:
            return
        row = size * 1.116
        baseline = float(start.group(2)) - row
    x, bottom, width, _ = (float(v) for v in clip.groups())
    first = _mupdf.pdf_to_int(_get(obj, "TI"))
    shades = b""
    for i in chosen:
        low = baseline - (i - first) * row - 0.25 * size
        if i >= first and low + row > bottom:
            shades += b"%g %g %g %g re f\n" % (x, low, width, row)
    if shades:
        shades = b"q 0.6 0.757 0.855 rg\n" + shades + b"Q\n"
        _write_appearance(pdf, stream, data[: clip.end()] + shades + data[clip.end() :])


def _finish_line(pdf, obj, size: float) -> bool | None:
    """Give a one-line trial drawing its real size and say whether it is too
    long for the box. None means MuPDF drew it plainly and nothing was done."""
    stream, data = _appearance(obj)
    rich, start = _RICH.search(data), _RICH_START.search(data)
    body = re.search(rb"BT\n(.*?)ET\n", data, re.S)
    laid_out = _LAYOUT_CLIP.search(data)
    if not (rich and start and body and laid_out):
        return None
    glyphs, font, small = [], b"", 0.0
    for name, points, shown in re.findall(rb"/(\S+) ([\d.]+) Tf|\[(.*?)\]TJ", body.group(1), re.S):
        if name:
            font, small = name, float(points)
        for run in re.findall(rb"<([0-9a-fA-F]*)>", shown):
            glyphs += [(font, run[i : i + 4]) for i in range(0, len(run), 4)]
    if not glyphs or not small:
        return None
    fonts = _mupdf.pdf_dict_getp(stream, "Resources/Font")
    widths = [_glyph_width(_get(fonts, f.decode()), int(g, 16)) / 1000 for f, g in glyphs]
    box = _mupdf.pdf_to_rect(_get(stream, "BBox"))
    across, up = box.x1 - box.x0, box.y1 - box.y0
    width, height = _inside(obj)
    comb = _kind(obj) == TEXT and _mupdf.pdf_field_flags(obj) & _TX_COMB
    cells = _mupdf.pdf_to_int(_inherited(obj, "MaxLen")) if comb else 0
    if not size:
        size = min(height, _LARGEST_AUTO) if cells else min(height, 0.99 * width / sum(widths))
        size = max(size, _SMALLEST_AUTO)
    # MuPDF centres one line on the box's height, so the drop from the middle
    # to the letters' feet grows with the size.
    old_x, old_y = float(start.group(1)), float(start.group(2))
    y = up / 2 + (old_y - up / 2) * size / small
    if cells >= len(glyphs):
        lines, cell = b"", across / cells
        for i, ((name, glyph), advance) in enumerate(zip(glyphs, widths, strict=True)):
            x = cell * i + (cell - advance * size) / 2
            lines += b"/%s %g Tf 1 0 0 -1 %g %g Tm <%s> Tj\n" % (name, size, x, y, glyph)
        data = data[: body.start(1)] + lines + data[body.end(1) :]
        too_long = False
    else:
        # Everything after the start is relative to it, so scaling that one
        # matrix scales the line. The start moves so that the edge the text is
        # aligned to lands on the box's edge (the layout's own is 2 points off).
        align = _mupdf.pdf_to_int(_inherited(obj, "Q"))
        left, room = float(laid_out.group(2)), float(laid_out.group(3))
        old = {1: left + room / 2, 2: left + room}.get(align, old_x)
        new = {1: across / 2, 2: (across + width) / 2}.get(align, old_x)
        x = new - (old - old_x) * size / small
        scale = size / small
        matrix = b"%g 0 0 %g %g %g Tm\n" % (scale, -scale, x, y)
        data = data[: start.start()] + matrix + data[start.end() :]
        too_long = sum(widths) * size > width + 0.5
    # The layout's own clip fits the small drawing; the box's clip stays.
    data = _LAYOUT_CLIP.sub(rb"\1", data, count=1)
    clip = _CLIP.search(data)
    if cells and clip and _get(_get(obj, "MK"), "BC").m_internal:  # lines between the cells
        edge, low, inner, high = (float(v) for v in clip.groups())
        rules = b"".join(
            b"%g %g m %g %g l s\n"
            % (edge + inner / cells * i, low, edge + inner / cells * i, high + low)
            for i in range(1, cells)
        )
        data = data[: clip.end()] + rules + data[clip.end() :]
    _write_appearance(pdf, stream, data)
    return too_long


def _glyph_width(font, glyph: int) -> float:
    """A glyph's advance (1/1000 em) from a composite font's width table."""
    parts = _items(
        _mupdf.pdf_dict_getp(_mupdf.pdf_array_get(_get(font, "DescendantFonts"), 0), "W")
    )
    i = 0
    while i + 1 < len(parts):
        first = _mupdf.pdf_to_int(parts[i])
        if _mupdf.pdf_is_array(parts[i + 1]):
            widths = _items(parts[i + 1])
            if first <= glyph < first + len(widths):
                return _mupdf.pdf_to_real(widths[glyph - first])
            i += 2
        else:
            if i + 2 < len(parts) and first <= glyph <= _mupdf.pdf_to_int(parts[i + 1]):
                return _mupdf.pdf_to_real(parts[i + 2])
            i += 3
    return 1000.0


# --------------------------------------------------------------------------
# Printing
# --------------------------------------------------------------------------
def prepare_for_print(doc: pymupdf.Document) -> dict[int, int | None]:
    """Hide the fields marked "do not print" and show the print-only ones.
    Empty signature boxes are hidden too, for the tag MuPDF draws in them.

    Returns their original flags for :func:`restore_after_print`, which MUST be
    called afterwards. A box stored inside its page is left alone: it has no
    number to find it by again, so it would stay hidden. Nothing is redrawn;
    drawing reads the flags live.
    """
    changed: dict[int, int | None] = {}
    for n in range(doc.page_count if doc.is_pdf else 0):
        if not _has_widgets(doc, n):
            continue
        page = doc[n]
        for widget in _iter_widgets(page):
            obj = _mupdf.pdf_annot_obj(widget)
            stored = _get(obj, "F")
            flags = _mupdf.pdf_to_int(stored)
            wanted = flags & ~_F_NO_VIEW if flags & _F_PRINT else flags | _F_HIDDEN
            if _text(_inherited(obj, "FT")) == "Sig" and not _inherited(obj, "V").m_internal:
                wanted = flags | _F_HIDDEN  # MuPDF's own "SIGN" tag, not the form's
            xref = _mupdf.pdf_to_num(obj)
            if wanted != flags and xref:
                changed[xref] = flags if stored.m_internal else None
                _put_flags(obj, wanted)
    return changed


def restore_after_print(doc: pymupdf.Document, changed: dict[int, int | None]) -> None:
    for xref, flags in changed.items():
        _put_flags(_mupdf.pdf_new_indirect(_pdf(doc), xref, 0), flags)


def _put_flags(obj, flags: int | None) -> None:
    if flags is None:
        _mupdf.pdf_dict_dels(obj, "F")
    else:
        _mupdf.pdf_dict_puts(obj, "F", _mupdf.pdf_new_int(flags))
    _mupdf.pdf_clean_obj(obj)
