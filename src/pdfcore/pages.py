"""Page-manipulation operations. Pure PyMuPDF, no Qt.

Each in-place op mutates an open ``pymupdf.Document``; ``PdfDocument`` exposes
thin wrappers so the UI has one object to talk to. File-level ops (merge, split)
create new files. Every op is round-trip tested (open -> operate -> save ->
reopen -> assert), per CLAUDE rule 10.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

import pymupdf

from pdfcore import boxregistry

_mupdf = pymupdf.mupdf


def rotate(doc: pymupdf.Document, page_nos: Iterable[int], deg: int) -> None:
    """Rotate each page in ``page_nos`` BY ``deg`` degrees (relative).

    ``deg`` must be a multiple of 90 (may be negative). Rotation is normalized to
    ``[0, 360)``.
    """
    if deg % 90 != 0:
        raise ValueError("rotation must be a multiple of 90 degrees")
    for n in page_nos:
        page = doc[n]
        page.set_rotation((page.rotation + deg) % 360)


def delete(doc: pymupdf.Document, page_nos: Iterable[int]) -> None:
    """Delete the given pages. A PDF must keep at least one page.

    Deletes in descending order so earlier indices stay valid as pages are
    removed.
    """
    targets = sorted(set(page_nos), reverse=True)
    if len(targets) >= doc.page_count:
        raise ValueError("cannot delete every page; a PDF must keep at least one page")
    old_count = doc.page_count
    for n in targets:
        doc.delete_page(n)
    # Box registry follows the surviving pages (boxes on deleted pages drop).
    deleted = set(targets)
    mapping: dict[int, int] = {}
    new_index = 0
    for old_index in range(old_count):
        if old_index not in deleted:
            mapping[old_index] = new_index
            new_index += 1
    boxregistry.remap_pages(doc, mapping)


def _select_keeping_form(doc: pymupdf.Document, page_nos: list[int]) -> None:
    """``Document.select`` that leaves a PDF form working.

    ``select`` rebuilds the catalog and drops the form definition (AcroForm)
    and the document-level scripts a form's totals can call. The widgets stay
    on their pages, so the boxes still show but belong to no form. Both entries
    are put back as the ORIGINAL objects, which keeps field names, nesting and
    calculation order exactly as they were.

    When ``page_nos`` leaves pages out, their fields leave the form too.
    """
    pdf = _mupdf.pdf_document_from_fz_document(doc.this)

    def catalog():
        return _mupdf.pdf_dict_gets(_mupdf.pdf_trailer(pdf), "Root")

    acroform = _mupdf.pdf_dict_gets(catalog(), "AcroForm")
    scripts = _mupdf.pdf_dict_getp(catalog(), "Names/JavaScript")
    kept = {doc.page_xref(n) for n in page_nos}
    gone_pages = {doc.page_xref(n) for n in range(doc.page_count)} - kept
    kept_widgets: set[int] = set()
    gone_widgets: set[int] = set()
    if gone_pages:
        for n in range(doc.page_count):
            group = kept_widgets if doc.page_xref(n) in kept else gone_widgets
            group.update(
                xref for xref, kind, _ in doc[n].annot_xrefs() if kind == pymupdf.PDF_ANNOT_WIDGET
            )

    def is_gone(widget) -> bool:
        xref = _mupdf.pdf_to_num(widget)
        if xref in kept_widgets:  # wins over a stale /P page link
            return False
        page = _mupdf.pdf_to_num(_mupdf.pdf_dict_gets(widget, "P"))
        return xref in gone_widgets or page in gone_pages

    doc.select(page_nos)

    if _mupdf.pdf_is_dict(acroform):
        _mupdf.pdf_dict_puts(catalog(), "AcroForm", acroform)
        if gone_pages:
            _prune_fields(_mupdf.pdf_dict_gets(acroform, "Fields"), is_gone)
            _prune_fields(_mupdf.pdf_dict_gets(acroform, "CO"), is_gone)
    if _mupdf.pdf_is_dict(scripts):
        _mupdf.pdf_dict_putp(catalog(), "Names/JavaScript", scripts)


def _prune_fields(fields, is_gone: Callable[..., bool]) -> None:
    """Drop the fields of removed pages from a Fields / Kids / CO array.

    A parent left with no kids goes too; a field that never had a widget stays.
    """
    for i in reversed(range(_mupdf.pdf_array_len(fields))):
        field = _mupdf.pdf_array_get(fields, i)
        kids = _mupdf.pdf_dict_gets(field, "Kids")
        if _mupdf.pdf_array_len(kids):
            _prune_fields(kids, is_gone)
            gone = _mupdf.pdf_array_len(kids) == 0
        else:
            # An empty Kids array means an earlier pass already removed them all.
            gone = is_gone(field) or _mupdf.pdf_is_array(kids)
        if gone:
            _mupdf.pdf_array_delete(fields, i)


def _keep_only(doc: pymupdf.Document, page_nos: list[int]) -> None:
    """Cut ``doc``, a throwaway copy of a form, down to ``page_nos``.

    Used instead of ``insert_pdf`` for forms: that removes the page links from
    the SOURCE's widgets, keeps only the first batch of fields per source
    object, renames nested fields, reorders calculations, and carries whole
    unselected pages along when a field appears on several pages.
    """
    kept = {doc.page_xref(n) for n in page_nos}
    dropped = {doc.page_xref(n) for n in range(doc.page_count)} - kept
    _select_keeping_form(doc, page_nos)
    # A button or link may still point at a removed page, which would keep that
    # page's content in the output. Blank the page objects themselves.
    for xref in dropped:
        doc.update_object(xref, "null")
    # Match insert_pdf, which starts a new document: no tags describing the
    # removed pages, no bookmarks, no title/author carried over.
    catalog = doc.pdf_catalog()
    for key in {"StructTreeRoot", "Outlines"} & set(doc.xref_get_keys(catalog)):
        doc.xref_set_key(catalog, key, "null")
    doc.set_metadata({})


def reorder(doc: pymupdf.Document, order: Iterable[int]) -> None:
    """Reorder pages to ``order``, a permutation of ALL page indices.

    Uses ``Document.select``; every existing page index must appear exactly once
    (``select`` would otherwise drop unlisted pages).
    """
    order = list(order)
    if sorted(order) != list(range(doc.page_count)):
        raise ValueError("order must be a permutation of all page indices")
    # select() rebuilds the catalog and DROPS PieceInfo (probe-verified) —
    # capture the registry first, write it back remapped after. The form
    # definition is dropped the same way and handled by the helper.
    boxes_before = boxregistry.read_boxes(doc)
    _select_keeping_form(doc, order)
    if boxes_before:
        mapping = {old: new for new, old in enumerate(order)}
        boxregistry.write_boxes(
            doc,
            [
                boxregistry.BoxRecord(b.id, mapping[b.page], b.rect, b.text, b.width)
                for b in boxes_before
                if b.page in mapping
            ],
        )


def insert_from(
    doc: pymupdf.Document,
    src_path: str | Path,
    at: int,
    from_page: int | None = None,
    to_page: int | None = None,
) -> None:
    """Insert pages from another PDF into ``doc``, starting at index ``at``.

    ``from_page``/``to_page`` select an inclusive 0-based source range; omit both
    to insert the whole source. ``at == doc.page_count`` appends.
    """
    old_count = doc.page_count
    src = pymupdf.open(str(src_path))
    try:
        kwargs: dict[str, int] = {"start_at": at}
        if from_page is not None:
            kwargs["from_page"] = from_page
        if to_page is not None:
            kwargs["to_page"] = to_page
        doc.insert_pdf(src, **kwargs)
    finally:
        src.close()
    # Boxes at/after the insertion point shift down by the inserted count.
    inserted = doc.page_count - old_count
    if inserted:
        boxregistry.remap_pages(
            doc, {i: (i + inserted if i >= at else i) for i in range(old_count)}
        )


def insert_blank(doc: pymupdf.Document, at: int, width: float, height: float) -> None:
    """Insert one blank page at ``at`` with dimensions in PDF points."""
    if not 0 <= at <= doc.page_count:
        raise ValueError(f"insertion index {at} is outside this {doc.page_count}-page document")
    if width <= 0 or height <= 0:
        raise ValueError("page width and height must be positive")

    old_count = doc.page_count
    doc.new_page(pno=at, width=width, height=height)
    boxregistry.remap_pages(doc, {i: (i + 1 if i >= at else i) for i in range(old_count)})


def _form_copy(doc: pymupdf.Document, password: str | None) -> pymupdf.Document:
    """A separate copy of ``doc`` as it stands now, unsaved changes included.

    The copy MUST keep the encryption. Serialising an encrypted document
    without it garbles the text strings (field names and values) in every later
    protected save of the ORIGINAL, so the copy is unlocked instead.
    """
    copy = pymupdf.open(stream=doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP), filetype="pdf")
    if copy.needs_pass and not copy.authenticate(password or ""):
        copy.close()
        raise ValueError("the document's password is needed to extract its pages")
    return copy


def extract(
    doc: pymupdf.Document,
    page_nos: Iterable[int],
    out: str | Path,
    password: str | None = None,
) -> None:
    """Export selected pages from the current in-memory document to a new PDF.

    ``doc`` itself is never changed: a form is cut down from a temporary copy.
    ``password`` is the one that opened ``doc``, needed to unlock that copy.
    """
    selected = list(page_nos)
    if not selected:
        raise ValueError("extract requires at least one page")
    if len(set(selected)) != len(selected):
        raise ValueError("extract page indices must be unique")
    if any(n < 0 or n >= doc.page_count for n in selected):
        raise ValueError("extract page index is outside the document")

    if doc.is_form_pdf:
        dst = _form_copy(doc, password)
    else:
        dst = pymupdf.open()
    try:
        if doc.is_form_pdf:
            _keep_only(dst, selected)
        else:
            for n in selected:
                dst.insert_pdf(doc, from_page=n, to_page=n)

        boxes_before = boxregistry.read_boxes(doc)
        if boxes_before:
            mapping = {old: new for new, old in enumerate(selected)}
            boxregistry.write_boxes(
                dst,
                [
                    boxregistry.BoxRecord(b.id, mapping[b.page], b.rect, b.text, b.width)
                    for b in boxes_before
                    if b.page in mapping
                ],
            )
        dst.save(str(out), garbage=4, deflate=True)
    finally:
        dst.close()


def merge(paths: Iterable[str | Path], out: str | Path) -> None:
    """Concatenate several PDFs into a new file ``out`` (in the given order)."""
    inputs = [Path(p) for p in paths]
    if not inputs:
        raise ValueError("merge requires at least one input file")
    dst = pymupdf.open()
    try:
        for path in inputs:
            src = pymupdf.open(str(path))
            try:
                dst.insert_pdf(src)
            finally:
                src.close()
        dst.save(str(out), garbage=4, deflate=True)
    finally:
        dst.close()


def split(
    path: str | Path,
    ranges: Iterable[tuple[int, int]],
    out_dir: str | Path,
) -> list[Path]:
    """Split ``path`` into one new file per (start, end) range (inclusive, 0-based).

    Files are named ``<stem>_part<N>.pdf`` in ``out_dir`` and the created paths
    are returned in order.
    """
    src_path = Path(path)
    out_path_dir = Path(out_dir)
    range_list = [tuple(r) for r in ranges]
    if not range_list:
        raise ValueError("split requires at least one page range")

    out_path_dir.mkdir(parents=True, exist_ok=True)
    src = pymupdf.open(str(src_path))
    outputs: list[Path] = []
    try:
        n = src.page_count
        for i, (start, end) in enumerate(range_list):
            if not (0 <= start <= end < n):
                raise ValueError(f"invalid range {(start, end)} for a {n}-page document")
            # A form is cut down from its own fresh copy for each output file.
            dst = pymupdf.open(str(src_path)) if src.is_form_pdf else pymupdf.open()
            try:
                if src.is_form_pdf:
                    _keep_only(dst, list(range(start, end + 1)))
                else:
                    dst.insert_pdf(src, from_page=start, to_page=end)
                out_file = out_path_dir / f"{src_path.stem}_part{i + 1}.pdf"
                dst.save(str(out_file), garbage=4, deflate=True)
                outputs.append(out_file)
            finally:
                dst.close()
    finally:
        src.close()
    return outputs
