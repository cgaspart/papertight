"""PDFs and office documents through Docling. Pages without a text layer are left for OCR."""
import io
import os
from functools import cache
from pathlib import Path

import pypdfium2 as pdfium

from classeur.readers import Element, ReadResult
from classeur.readers.einvoice import einvoice_attachment, einvoice_text, parse_cii


def pages_without_text(path: Path) -> list[int]:
    pdf = pdfium.PdfDocument(path)
    try:
        return [n + 1 for n in range(len(pdf)) if not pdf[n].get_textpage().get_text_range().strip()]
    finally:
        pdf.close()


def _page_count(path: Path) -> int:
    pdf = pdfium.PdfDocument(path)
    try:
        return len(pdf)
    finally:
        pdf.close()


@cache
def _converter(do_ocr: bool = False):
    # Imported here: Docling loads torch, which the web app never needs.
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    # queue_max_size: Docling's default lets 100 pages wait at each stage for the slow table model, which ran out
    # of memory on a 476-page statement. 4 is its batch size.
    pdf_options = PdfPipelineOptions(do_ocr=do_ocr, do_table_structure=True, queue_max_size=4)
    return DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_options)})


def _convert(path: Path, kind: str, *, do_ocr: bool = False):
    from docling.datamodel.base_models import DocumentStream

    # Stored files are named by their hash, so give Docling the extension it uses to pick a reader.
    stream = DocumentStream(name=f"document.{kind}", stream=io.BytesIO(path.read_bytes()))
    return _converter(do_ocr=do_ocr).convert(stream).document


def _clamp(value: float) -> float:
    return min(max(value, 0.0), 1.0)


def _table_rows_misaligned(item, page_height: float) -> bool:
    """True when Docling's table cells disagree with their PDF y-coordinates: two cells in the same row sit at
    disjoint heights, or a cell in one row reaches into the next row's vertical band (common on borderless statements)."""
    by_row: dict[int, list[tuple[float, float]]] = {}
    for cell in item.data.table_cells:
        if not cell.text.strip() or cell.bbox is None:
            continue
        if cell.end_row_offset_idx - cell.start_row_offset_idx != 1:
            continue
        box = cell.bbox.to_top_left_origin(page_height=page_height)
        by_row.setdefault(cell.start_row_offset_idx, []).append((box.t, box.b))
    row_ranges: list[tuple[float, float]] = []
    for r in sorted(by_row):
        spans = by_row[r]
        for i, (t1, b1) in enumerate(spans):
            for t2, b2 in spans[i + 1:]:
                if b1 + 2.0 < t2 or b2 + 2.0 < t1:
                    return True
        row_ranges.append((min(t for t, _ in spans), max(b for _, b in spans)))
    return any(b1 - t2 > 4.0 for (_, b1), (t2, _) in zip(row_ranges, row_ranges[1:]))


def _table_text_from_pdf(pdf_doc, page_no: int, box) -> str | None:
    """Rebuilds a misaligned PDF table directly from its text-layer coordinates inside `box` (top-left origin),
    keeping every visual line locked to its own y-baseline so amounts can never shift onto a neighbour's row."""
    page = pdf_doc.get_page(page_no)
    h = page.dimension.height
    pad = 2.0
    words: list[tuple[float, float, float, float, str]] = []
    for cell in page.iterate_cells("word"):
        txt = cell.text.replace("\r", "").strip()
        if not txt or set(txt) <= {"-"}:
            continue
        r = cell.rect.to_bounding_box()
        y0, y1 = h - r.t, h - r.b
        cx, cy = (r.l + r.r) / 2, (y0 + y1) / 2
        if box.l - pad <= cx <= box.r + pad and box.t - pad <= cy <= box.b + pad:
            words.append((r.l, y0, r.r, y1, txt))
    if not words:
        return None
    heights = sorted(w[3] - w[1] for w in words if w[3] > w[1])
    lh = heights[len(heights) // 2] if heights else 8.0
    y_tol = max(2.0, lh * 0.45)
    col_gap = max(5.5, lh * 1.0)
    words.sort(key=lambda w: ((w[1] + w[3]) / 2, w[0]))
    rows: list[tuple[float, list[tuple[float, float, float, float, str]]]] = []
    for w in words:
        yc = (w[1] + w[3]) / 2
        if rows and abs(yc - rows[-1][0]) <= y_tol:
            rows[-1][1].append(w)
        else:
            rows.append((yc, [w]))
    lines = []
    for _, line_words in rows:
        line_words.sort(key=lambda w: w[0])
        cells: list[str] = []
        cur_x1, cur_t = line_words[0][2], line_words[0][4]
        for x0, _, x1, _, txt in line_words[1:]:
            if x0 - cur_x1 > col_gap:
                cells.append(cur_t)
                cur_x1, cur_t = x1, txt
            else:
                cur_t = f"{cur_t} {txt}"
                cur_x1 = max(cur_x1, x1)
        cells.append(cur_t)
        lines.append(" | ".join(cells))
    return "\n".join(lines) if lines else None


def _under_table(doc, item) -> bool:
    """True when `item` is a rich-cell descendant of a TableItem already exported as markdown."""
    from docling_core.types.doc import TableItem

    ref = getattr(item, "parent", None)
    while ref is not None:
        parent = ref.resolve(doc)
        if isinstance(parent, TableItem):
            return True
        ref = getattr(parent, "parent", None)
    return False


def _inline_group_ref(doc, item) -> str | None:
    """Returns the parent GroupItem's ref when `item` is an inline-formatted fragment (HTML <b>, <u>, <sup>, <a>)."""
    from docling_core.types.doc import GroupItem, GroupLabel

    ref = getattr(item, "parent", None)
    if ref is None:
        return None
    parent = ref.resolve(doc)
    return ref.cref if isinstance(parent, GroupItem) and parent.label == GroupLabel.INLINE else None


def elements_from_docling(doc, *, pdf_path: Path | None = None) -> list[Element]:
    from docling_core.types.doc import ContentLayer, TableItem, TextItem

    # Page headers and footers are "furniture" and skipped by default; French invoices print SIREN, VAT and IBAN there.
    layers = {ContentLayer.BODY, ContentLayer.FURNITURE, ContentLayer.NOTES}
    pdf_doc = None
    elements: list[Element] = []
    inline_ref: str | None = None
    inline_buf: list[str] = []
    inline_meta: tuple[str, int | None, list[float] | None, str] | None = None

    def flush_inline() -> None:
        nonlocal inline_ref, inline_buf, inline_meta
        if inline_meta is not None:
            joined = "".join(inline_buf).strip()
            if joined:
                k, p, b, self_ref = inline_meta
                elements.append(Element(k, joined, page=p, bbox=b, locator={"ref": self_ref}, method="docling"))
        inline_ref, inline_buf, inline_meta = None, [], None

    try:
        for item, _level in doc.iterate_items(included_content_layers=layers):
            page = bbox = prov_box = None
            if item.prov and item.prov[0].page_no in doc.pages:
                prov = item.prov[0]
                page = prov.page_no
                size = doc.pages[page].size
                prov_box = prov.bbox.to_top_left_origin(page_height=size.height)
                bbox = [_clamp(prov_box.l / size.width), _clamp(prov_box.t / size.height),
                        _clamp(prov_box.r / size.width), _clamp(prov_box.b / size.height)]
            if isinstance(item, TableItem):
                flush_inline()
                kind = "table"
                text = None
                if pdf_path is not None and page is not None and prov_box is not None and \
                        _table_rows_misaligned(item, doc.pages[page].size.height):
                    if pdf_doc is None:
                        from docling_parse.pdf_parser import DoclingPdfParser

                        pdf_doc = DoclingPdfParser().load(pdf_path)
                    text = _table_text_from_pdf(pdf_doc, page, prov_box)
                if text is None:
                    text = item.export_to_markdown(doc=doc)
                elements.append(Element(kind, text, page=page, bbox=bbox, locator={"ref": item.self_ref}, method="docling"))
            elif isinstance(item, TextItem):
                if _under_table(doc, item):
                    continue  # rich table-cell text is already included in its parent TableItem markdown
                group_ref = _inline_group_ref(doc, item)
                if group_ref is not None:
                    if group_ref != inline_ref:
                        flush_inline()
                        inline_ref = group_ref
                        inline_meta = (item.label.value, page, bbox, item.self_ref)
                    inline_buf.append(item.text)
                elif item.text.strip():
                    flush_inline()
                    elements.append(Element(item.label.value, item.text, page=page, bbox=bbox,
                                            locator={"ref": item.self_ref}, method="docling"))
            else:
                continue  # pictures and empty items
        flush_inline()
    finally:
        if pdf_doc is not None and hasattr(pdf_doc, "unload"):
            pdf_doc.unload()
    return elements


def read_office(path: Path, kind: str | None = None) -> ReadResult:
    kind = kind or path.suffix.lstrip(".").lower()
    return ReadResult(method="docling", elements=elements_from_docling(_convert(path, kind)))


def _add_einvoice(path: Path, elements: list[Element], parsed: dict) -> None:
    found = einvoice_attachment(path)
    if found:
        name, xml = found
        parsed["einvoice"] = parse_cii(xml)
        elements.append(Element("einvoice", einvoice_text(parsed["einvoice"]), locator={"attachment": name},
                                method="factur-x"))


def local_ocr_enabled() -> bool:
    """LOCAL_OCR=on: run Docling's local CPU OCR on scanned PDFs and images when GPU autoscaling is off."""
    return os.environ.get("LOCAL_OCR", "off").strip().lower() in ("1", "true", "on", "yes")


def read_pdf(path: Path) -> ReadResult:
    ocr_pages = pages_without_text(path)
    if ocr_pages and local_ocr_enabled() and not gpu_reads_pdfs():
        elements = elements_from_docling(_convert(path, "pdf", do_ocr=True), pdf_path=path)
        parsed = {}
        _add_einvoice(path, elements, parsed)
        return ReadResult(method="docling-ocr", elements=elements, parsed=parsed, ocr_pages=[])
    elements = elements_from_docling(_convert(path, "pdf"), pdf_path=path) if len(ocr_pages) < _page_count(path) else []
    parsed = {}
    _add_einvoice(path, elements, parsed)
    return ReadResult(method="docling", elements=elements, parsed=parsed, ocr_pages=ocr_pages)


def read_image_local(path: Path) -> ReadResult:
    """Reads a standalone image (PNG, JPEG, WebP) on CPU through Docling OCR."""
    from classeur.readers import sniff_image_mime

    with open(path, "rb") as f:
        mime = sniff_image_mime(f.read(16))
    ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(mime or "", "png")
    elements = elements_from_docling(_convert(path, ext, do_ocr=True))
    return ReadResult(method="docling-ocr", elements=elements, ocr_pages=[])


def gpu_reads_pdfs() -> bool:
    """GPU_AUTOSCALE=on: every PDF page is read by the rented GPU, not only the pages without a text layer."""
    return os.environ.get("GPU_AUTOSCALE", "off").strip().lower() == "on"


def read_pdf_first_glance(path: Path) -> ReadResult:
    """The text layer, one element per page, in seconds: searchable while every page waits for the GPU's deep read,
    which replaces these elements page by page."""
    pdf = pdfium.PdfDocument(path)
    try:
        texts = [pdf[n].get_textpage().get_text_range() for n in range(len(pdf))]
    finally:
        pdf.close()
    elements = [Element("page", text.strip(), page=n, method="text")
                for n, text in enumerate(texts, start=1) if text.strip()]
    parsed = {"first_glance": True, "text_pages": len(elements)}
    _add_einvoice(path, elements, parsed)
    return ReadResult(method="text", elements=elements, parsed=parsed, ocr_pages=list(range(1, len(texts) + 1)))
