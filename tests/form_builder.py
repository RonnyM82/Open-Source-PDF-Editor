"""Build small PDF forms from raw objects, so that a test controls every key.

PyMuPDF's own ``Widget`` class cannot make list boxes with separate stored
values, radio groups, calculation orders or most scripts.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf

# Field flags
READ_ONLY, REQUIRED = 1, 2
MULTILINE, PASSWORD, COMB = 1 << 12, 1 << 13, 1 << 24
NO_TOGGLE_OFF, RADIO, PUSH, UNISON = 1 << 14, 1 << 15, 1 << 16, 1 << 25
COMBO, EDIT, MULTI = 1 << 17, 1 << 18, 1 << 21

NUMBER = {
    "K": 'AFNumber_Keystroke(2, 0, 0, 0, "", true);',
    "F": 'AFNumber_Format(2, 0, 0, 0, "", true);',
}


def date_scripts(fmt: str) -> dict[str, str]:
    return {"K": f'AFDate_KeystrokeEx("{fmt}");', "F": f'AFDate_FormatEx("{fmt}");'}


def calc(op: str, *names: str) -> dict[str, str]:
    listed = ", ".join(f'"{n}"' for n in names)
    return {**NUMBER, "C": f'AFSimple_Calculate("{op}", new Array({listed}));'}


class FormBuilder:
    def __init__(self, pages: int = 2, width: float = 595, height: float = 842) -> None:
        self.doc = pymupdf.open()
        self.height = height
        for i in range(pages):
            page = self.doc.new_page(width=width, height=height)
            page.insert_text((72, 40), f"PAGE-BODY-{i}")
        self.fields: list[int] = []
        self.order: list[int] = []
        self.boxes: dict[int, list[int]] = {i: [] for i in range(pages)}
        self.font = self.new(
            "<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>"
        )

    def new(self, body: str = "<<>>") -> int:
        xref = self.doc.get_new_xref()
        self.doc.update_object(xref, body)
        return xref

    def stream(self, data: bytes, body: str) -> int:
        xref = self.new(body)
        self.doc.update_stream(xref, data)
        return xref

    @staticmethod
    def text(value: str) -> str:
        return "<" + ("\ufeff" + value).encode("utf-16-be").hex() + ">"

    def scripts(self, scripts: dict[str, str] | None) -> str:
        if not scripts:
            return ""
        parts = "".join(f"/{k}<</S/JavaScript/JS{self.text(v)}>>" for k, v in scripts.items())
        return f"/AA<<{parts}>>"

    def box(self, page: int, rect, extra: str, *, flags: int | None = 4) -> int:
        x0, y0, x1, y1 = rect
        f = "" if flags is None else f"/F {flags}"
        xref = self.new(
            f"<</Type/Annot/Subtype/Widget{f}/P {self.doc[page].xref} 0 R"
            f"/Rect[{x0} {self.height - y1} {x1} {self.height - y0}]{extra}>>"
        )
        self.boxes[page].append(xref)
        return xref

    def field(
        self,
        page: int,
        rect,
        name: str,
        *,
        ft: str = "Tx",
        ff: int = 0,
        value: str | None = None,
        scripts: dict[str, str] | None = None,
        extra: str = "",
        flags: int | None = 4,
        da: str = "/Helv 10 Tf 0 g",
    ) -> int:
        v = "" if value is None else f"/V{self.text(value)}"
        xref = self.box(
            page,
            rect,
            f"/FT/{ft}/Ff {ff}/T{self.text(name)}/DA({da}){v}{self.scripts(scripts)}{extra}",
            flags=flags,
        )
        self.fields.append(xref)
        if scripts and "C" in scripts:
            self.order.append(xref)
        return xref

    def choice(self, page, rect, name, options, *, ff=COMBO, value=None, **kw) -> int:
        opts = "".join(
            f"[{self.text(o[1])}{self.text(o[0])}]" if isinstance(o, tuple) else self.text(o)
            for o in options
        )
        return self.field(
            page,
            rect,
            name,
            ft="Ch",
            ff=ff,
            value=value,
            extra=f"/Opt[{opts}]" + kw.pop("extra", ""),
            **kw,
        )

    def _mark(self, size: float, on: bool) -> int:
        mark = f"0.2 0.4 0.9 rg 2 2 {size - 4} {size - 4} re f" if on else ""
        return self.stream(
            mark.encode(), f"<</Type/XObject/Subtype/Form/BBox[0 0 {size} {size}]/Resources<<>>>>"
        )

    def _button(self, page, rect, state: str, on: bool, extra: str) -> int:
        size = rect[2] - rect[0]
        ap = f"/AP<</N<</{state} {self._mark(size, True)} 0 R/Off {self._mark(size, False)} 0 R>>>>"
        return self.box(page, rect, f"{ap}/AS/{state if on else 'Off'}{extra}")

    def checkbox(self, page, rect, name, *, state="Yes", on=False, extra="") -> int:
        v = f"/V/{state}" if on else ""
        xref = self._button(page, rect, state, on, f"/FT/Btn/T{self.text(name)}{v}{extra}")
        self.fields.append(xref)
        return xref

    def radios(self, name, buttons, *, ff=RADIO | NO_TOGGLE_OFF) -> list[int]:
        """``buttons`` are (page, rect, state)."""
        parent = self.new()
        kids = [
            self._button(page, rect, state, False, f"/Parent {parent} 0 R")
            for page, rect, state in buttons
        ]
        refs = " ".join(f"{k} 0 R" for k in kids)
        self.doc.update_object(parent, f"<</FT/Btn/Ff {ff}/T{self.text(name)}/Kids[{refs}]>>")
        self.fields.append(parent)
        return kids

    def group(self, name: str, members: list[int]) -> int:
        """Nest already made fields under a parent name."""
        refs = " ".join(f"{m} 0 R" for m in members)
        parent = self.new(f"<</T{self.text(name)}/Kids[{refs}]>>")
        for m in members:
            self.doc.xref_set_key(m, "Parent", f"{parent} 0 R")
            self.fields.remove(m)
        self.fields.append(parent)
        return parent

    def save(self, path: Path, *, script: str = "", form_extra: str = "", **kwargs) -> Path:
        for i, xrefs in self.boxes.items():
            refs = " ".join(f"{x} 0 R" for x in xrefs)
            self.doc.xref_set_key(self.doc[i].xref, "Annots", f"[{refs}]")
        fields = " ".join(f"{x} 0 R" for x in self.fields)
        order = " ".join(f"{x} 0 R" for x in self.order)
        form = self.new(
            f"<</Fields[{fields}]/CO[{order}]/DA(/Helv 0 Tf 0 g)"
            f"/DR<</Font<</Helv {self.font} 0 R>>>>{form_extra}>>"
        )
        catalog = self.doc.pdf_catalog()
        self.doc.xref_set_key(catalog, "AcroForm", f"{form} 0 R")
        if script:
            js = self.new(f"<</S/JavaScript/JS{self.text(script)}>>")
            self.doc.xref_set_key(catalog, "Names", f"<</JavaScript<</Names[(s) {js} 0 R]>>>>")
        self.doc.save(str(path), **kwargs)
        self.doc.close()
        return path
