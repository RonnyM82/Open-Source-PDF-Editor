"""PASS/FAIL recording, and the ways of measuring a saved PDF or a picture.

Saved files are judged with pymupdf from disk, never by what the screen says.
"""

from __future__ import annotations

import time
import traceback
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

import numpy as np
import pymupdf
from PIL import Image, ImageFilter

Box = tuple[float, float, float, float]


class Report:
    """Collects checks per scenario, prints them, and files the screenshots."""

    def __init__(self, out: Path) -> None:
        self.out = out
        self.results: list[tuple[str, str, bool]] = []
        self.scenario = ""
        self._shots = 0

    def start(self, scenario: str) -> None:
        self.scenario = scenario
        print(f"\n== {scenario}", flush=True)

    def check(self, name: str, ok: object, detail: object = "") -> bool:
        ok = bool(ok)
        self.results.append((self.scenario, name, ok))
        text = str(detail)
        if ok and len(text) > 160:
            text = text[:160] + "…"
        note = f"  [{text}]" if text else ""
        print(f"  {'PASS' if ok else 'FAIL'}  {name}{note}", flush=True)
        return ok

    def equal(self, name: str, got: object, want: object) -> bool:
        return self.check(name, got == want, f"got {got!r}, want {want!r}")

    def near(self, name: str, got: Iterable[float], want: Iterable[float], tol: float) -> bool:
        got, want = [round(v, 2) for v in got], [round(v, 2) for v in want]
        ok = len(got) == len(want) and all(
            abs(a - b) <= tol for a, b in zip(got, want, strict=True)
        )
        return self.check(name, ok, f"got {got}, want {want}, within {tol}")

    def crash(self, error: BaseException) -> None:
        self.check(f"ran to the end ({type(error).__name__}: {error})", False)
        traceback.print_exception(error)

    def shot(self, image: Image.Image, name: str) -> Path:
        """File a screenshot, scaled to a width that is comfortable to read."""
        self._shots += 1
        path = self.out / f"{self._shots:02d}-{self.scenario}-{name}.png"
        if image.width > 1400:
            image = image.resize((1400, round(image.height * 1400 / image.width)))
        image.save(path)
        print(f"        picture: {path}", flush=True)
        return path

    def failures(self) -> list[tuple[str, str]]:
        return [(s, n) for s, n, ok in self.results if not ok]

    def summary(self) -> None:
        print("\n== summary", flush=True)
        for scenario in dict.fromkeys(s for s, _n, _ok in self.results):
            marks = [ok for s, _n, ok in self.results if s == scenario]
            verdict = "PASS" if all(marks) else "FAIL"
            print(f"  {verdict}  {scenario}: {sum(marks)} of {len(marks)} checks passed")
        for scenario, name in self.failures():
            print(f"  failed: {scenario}: {name}")


# --- a PDF on disk ---------------------------------------------------------
def load(path: Path) -> pymupdf.Document:
    """Open from bytes, so the file is never held while the app wants it."""
    return pymupdf.open(stream=path.read_bytes(), filetype="pdf")


def render(path: Path, page: int = 0, dpi: int = 144, annots: bool = True) -> np.ndarray:
    with load(path) as doc:
        pix = doc[page].get_pixmap(dpi=dpi, alpha=False, annots=annots)
        return np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n).copy()


def content_lines(path: Path, page: int = 0) -> list[str]:
    """The page's own lines of text, with every annotation taken away first."""
    with load(path) as doc:
        sheet = doc[page]  # an annotation dies with the page object it came from
        while (annot := sheet.first_annot) is not None:
            sheet.delete_annot(annot)
        for box in [w for w in sheet.widgets() if w.is_signed]:
            sheet.delete_widget(box)  # its stamp is text too
        with pymupdf.open(stream=doc.tobytes(), filetype="pdf") as clean:
            text = clean[page].get_text().replace("\xa0", " ")
    return [" ".join(line.split()) for line in text.splitlines() if line.strip()]


def content_text(path: Path, page: int = 0) -> str:
    """The same as one line, for looking phrases up in."""
    return " ".join(content_lines(path, page))


def words(path: Path, page: int = 0) -> Counter:
    return Counter(content_text(path, page).split())


def annotations(path: Path, page: int = 0) -> list[dict]:
    with load(path) as doc:
        return [
            {
                "type": a.type[1],
                "text": a.info["content"],
                "rect": tuple(a.rect),
                "stroke": tuple(a.colors["stroke"] or ()),
                "vertices": a.vertices,
            }
            for a in doc[page].annots()
        ]


def images(path: Path, page: int = 0) -> list[Box]:
    with load(path) as doc:
        return [tuple(i["bbox"]) for i in doc[page].get_image_info()]


def changed_outside(before: np.ndarray, after: np.ndarray, boxes: list[Box], dpi: int = 144) -> int:
    """Pixels that differ anywhere except inside ``boxes`` (page points)."""
    if before.shape != after.shape:
        return before.shape[0] * before.shape[1]
    differs = np.abs(before.astype(int) - after).max(axis=2) > 24
    scale = dpi / 72
    for x0, y0, x1, y1 in boxes:
        differs[
            max(0, int(y0 * scale)) : int(y1 * scale) + 1,
            max(0, int(x0 * scale)) : int(x1 * scale) + 1,
        ] = False
    return int(differs.sum())


def grow(box: Box, by: float = 2.0) -> Box:
    return box[0] - by, box[1] - by, box[2] + by, box[3] + by


# --- pictures --------------------------------------------------------------
def unlike(a: Image.Image | np.ndarray, b: Image.Image | np.ndarray) -> float:
    """Share of pixels that clearly differ (1.0 when the sizes do)."""
    a, b = np.asarray(a).astype(int), np.asarray(b).astype(int)
    if a.shape != b.shape:
        return 1.0
    return float((np.abs(a - b).max(axis=2) > 40).mean())


def ink_box(image: np.ndarray) -> tuple[int, int, int, int]:
    """Where anything is drawn on a white picture."""
    ink = image.min(axis=2) < 200
    rows, columns = np.flatnonzero(ink.any(axis=1)), np.flatnonzero(ink.any(axis=0))
    return int(columns[0]), int(rows[0]), int(columns[-1]) + 1, int(rows[-1]) + 1


def marks_apart(seen: np.ndarray, wanted: np.ndarray, width: int = 1000) -> tuple[int, int]:
    """Marks of ``wanted`` that ``seen`` lacks, and marks it has too many of.

    Each page is cropped to its ink first, so a print scaled to the paper still
    matches. A mark counts as there when something dark is within 3 of 1000
    pixels of it: that forgives thin lines falling between pixels, but not a
    missing word. (0, 0) means the same page.
    """

    def small(image: np.ndarray, size: tuple[int, int] | None) -> Image.Image:
        x0, y0, x1, y1 = ink_box(image)
        crop = Image.fromarray(image[y0:y1, x0:x1]).convert("L")
        size = size or (width, round(width * crop.height / crop.width))
        return crop.resize(size, Image.Resampling.BOX)

    want = small(wanted, None)
    got = small(seen, want.size)

    def lacking(marks: Image.Image, there: Image.Image) -> int:
        nearby = np.asarray(there.filter(ImageFilter.MinFilter(7)))
        return int(((np.asarray(marks) < 140) & (nearby > 200)).sum())

    return lacking(want, got), lacking(got, want)


def without_a_patch(page: np.ndarray) -> np.ndarray:
    """The page with one small piece of its ink wiped, to test a check with."""
    x0, y0, x1, y1 = ink_box(page)
    high, wide = (y1 - y0) // 30, (x1 - x0) // 15
    dark = page.min(axis=2) < 140
    corners = [(y, x) for y in range(y0, y1 - high, high) for x in range(x0, x1 - wide, wide)]
    y, x = max(corners, key=lambda c: dark[c[0] : c[0] + high, c[1] : c[1] + wide].sum())
    broken = page.copy()
    broken[y : y + high, x : x + wide] = 255
    return broken


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")
