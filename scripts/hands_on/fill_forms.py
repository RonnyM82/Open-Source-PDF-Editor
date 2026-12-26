"""Fill copies of the two sample forms with the app's own engine.

Made-up details only. Writes tax-filled.pdf, loan-filled.pdf and expected.json
(what every box should hold and show) into a folder outside the repo. The forms
themselves are private and never committed, so a missing one is skipped.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pdfcore import forms  # noqa: E402
from pdfcore.document import PdfDocument  # noqa: E402

TAX = ROOT / "samples" / "IR330.pdf"
LOAN = ROOT / "samples" / "Home Loan Top Up Application Form (2).pdf"
NAMES = ("Māia Example", "Te Whanganui-a-Tara", "Ōtaki", "Tēst Street 12", "Whāngārei")


def values(path: Path) -> dict[str, dict]:
    """Every box's stored value, and the words it shows for it."""
    with PdfDocument.open(path) as doc:
        return {
            f"{n}:{f.xref}": {
                "name": f.name,
                "kind": f.kind,
                "value": f.checked if f.kind in (forms.CHECKBOX, forms.RADIO) else f.value,
                "shown": "|".join(f.choices[i].label for i in f.selected) or f.value,
                "comb": f.comb,
                "bbox": f.bbox,
            }
            for n in range(doc.page_count)
            for f in doc.form_fields(n)
        }


def fill_tax(out: Path) -> Path:
    entries = {"First Name": NAMES[0], "Family Name": "Whānau-Tēst", "Tax Code": "M SL"}
    entries |= {"Day": "26", "Month": "12", "Year": "26"}
    entries |= {f"Text{63 + i}": digit for i, digit in enumerate("123456789")}
    with PdfDocument.open(TAX) as doc:
        boxes = {f.name: f for f in doc.form_fields(0)}
        for name, entry in entries.items():
            doc.fill_field(0, boxes[name].xref, entry)
        # cleared and typed again, as people do
        doc.fill_field(0, boxes["First Name"].xref, "")
        doc.fill_field(0, boxes["First Name"].xref, NAMES[0])
        doc.save(out / "tax-filled.pdf")
    return out / "tax-filled.pdf"


def fill_loan(out: Path) -> Path:
    with PdfDocument.open(LOAN) as doc:
        order = forms._items(forms._get(forms._acroform(doc._doc), "CO"))
        done = {forms._full_name(obj) for obj in order}  # the form works these out
        amount, names, first_amount = 100.0, 0, None
        for n in range(doc.page_count):
            for f in doc.form_fields(n):
                if not f.fillable or f.name in done:
                    continue
                done.add(f.name)
                if f.kind == forms.CHECKBOX:
                    entry = len(done) % 2 == 0
                elif f.kind == forms.RADIO:
                    entry = True
                elif f.kind == forms.COMBO:
                    entry = 1 + len(done) % (len(f.choices) - 1)
                elif f.entry == "number":
                    amount += 137.35
                    entry = f"{amount:,.2f}"
                    if n == 2 and first_amount is None:
                        first_amount = f  # used in a total
                elif f.max_length == 8:
                    entry = "26122026"
                elif f.max_length:
                    entry = "1" * f.max_length
                else:
                    entry, names = NAMES[names % len(NAMES)], names + 1
                doc.fill_field(n, f.xref, entry)
        doc.fill_field(2, first_amount.xref, "")  # the total must follow
        doc.save(out / "loan-filled.pdf")
    return out / "loan-filled.pdf"


def main(out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    made = {
        path.stem: values(fill(out))
        for path, fill in ((TAX, fill_tax), (LOAN, fill_loan))
        if path.exists()
    }
    expected = dict(zip(("tax-filled", "loan-filled"), made.values(), strict=False))
    (out / "expected.json").write_text(
        json.dumps(expected, indent=1, ensure_ascii=False), encoding="utf-8"
    )
    return expected


if __name__ == "__main__":
    print({name: len(boxes) for name, boxes in main(Path(sys.argv[1])).items()})
