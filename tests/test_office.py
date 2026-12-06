import docx
from docling_core.types.doc import ContentLayer, DocItemLabel, DoclingDocument
import pytest

from classeur.readers import office
from classeur.readers.office import elements_from_docling, pages_without_text, read_office, read_pdf
from tests.helpers import CII_XML, attach, make_pdf, write


def test_pages_without_text(tmp_path):
    assert pages_without_text(write(tmp_path, "m.pdf", make_pdf(["Facture F-1", None, "Page 3"]))) == [2]


def test_pdf_text_page_has_page_bbox_and_ref(tmp_path):
    r = read_pdf(write(tmp_path, "m.pdf", make_pdf(["Facture F-2026-0142", None])))
    assert (r.ocr_pages, r.method) == ([2], "docling")
    e = next(e for e in r.elements if "F-2026-0142" in e.text)
    assert e.page == 1 and e.method == "docling" and e.locator["ref"].startswith("#/")
    x0, y0, x1, y1 = e.bbox
    assert 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1 and y0 < 0.5      # top-left origin: text sits near the top


def test_docling_buffers_few_pages():
    # By default Docling queues up to 100 pages between its stages; a 476-page statement ran out of memory.
    from docling.datamodel.base_models import InputFormat

    assert office._converter().format_to_options[InputFormat.PDF].pipeline_options.queue_max_size <= 4


def test_fully_scanned_pdf_skips_docling(tmp_path, monkeypatch):
    monkeypatch.setattr(office, "_converter", lambda: pytest.fail("Docling should not run"))
    r = read_pdf(write(tmp_path, "s.pdf", make_pdf([None, None])))
    assert (r.ocr_pages, r.elements) == ([1, 2], [])


def test_docx_paragraphs(tmp_path):
    d = docx.Document()
    d.add_heading("Contrat de prestation", 1)
    d.add_paragraph("Durée : 12 mois, reconduction tacite.")
    d.save(tmp_path / "c.docx")
    texts = [e.text for e in read_office(tmp_path / "c.docx").elements]
    assert "Contrat de prestation" in texts and "Durée : 12 mois, reconduction tacite." in texts


def test_facturx_pdf_gets_einvoice_element(tmp_path):
    r = read_pdf(write(tmp_path, "f.pdf", attach(make_pdf(["Facture F-2026-0142"]), "factur-x.xml", CII_XML)))
    assert r.parsed["einvoice"]["gross"] == "300.00"
    e = next(e for e in r.elements if e.kind == "einvoice")
    assert (e.method, e.locator) == ("factur-x", {"attachment": "factur-x.xml"})


def test_page_headers_and_footers_are_kept():
    # French invoices often print SIREN, VAT and IBAN in the footer.
    doc = DoclingDocument(name="t")
    doc.add_text(label=DocItemLabel.TEXT, text="Facture F-1")
    doc.add_text(label=DocItemLabel.PAGE_FOOTER, text="SIREN 123 456 789", content_layer=ContentLayer.FURNITURE)
    assert [(e.kind, e.text) for e in elements_from_docling(doc)] == [
        ("text", "Facture F-1"), ("page_footer", "SIREN 123 456 789")]


def test_misaligned_pdf_table_is_rebuilt_from_pdf_coordinates(tmp_path):
    from docling_core.types.doc import BoundingBox, CoordOrigin, ProvenanceItem, TableCell, TableData
    from docling_core.types.doc.document import PageItem, Size
    from fpdf import FPDF

    # Build a synthetic borderless statement PDF with two rows at distinct y baselines.
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("helvetica", size=9)
    for y, cols in [
        (30, [(15, "Ref"), (45, "Date"), (80, "Counterparty"), (150, "Amount"), (175, "Type")]),
        (38, [(15, "1001"), (45, "2026-08-07"), (80, "Client Alpha SAS"), (150, "4 200.00"), (175, "KT")]),
        (46, [(15, "1002"), (45, "2026-08-10"), (80, "Vendor Beta EOOD"), (150, "150.00"), (175, "DT")]),
    ]:
        for x, label in cols:
            pdf.set_xy(x, y)
            pdf.cell(0, 5, label)
    path = write(tmp_path, "statement.pdf", bytes(pdf.output()))

    # Simulate Docling putting cells from different y-bands into the same row (shifted amounts).
    def box(l, t, r, b):
        return BoundingBox(l=l, t=t, r=r, b=b, coord_origin=CoordOrigin.TOPLEFT)

    doc = DoclingDocument(name="statement")
    doc.pages[1] = PageItem(page_no=1, size=Size(width=595.0, height=842.0))
    shifted = TableData(num_rows=2, num_cols=3, table_cells=[
        TableCell(start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=0, end_col_offset_idx=1,
                  text="Client Alpha SAS", bbox=box(220, 105, 320, 118)),
        TableCell(start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=1, end_col_offset_idx=2,
                  text="150.00", bbox=box(420, 128, 460, 141)),
        TableCell(start_row_offset_idx=1, end_row_offset_idx=2, start_col_offset_idx=0, end_col_offset_idx=1,
                  text="Vendor Beta EOOD", bbox=box(220, 128, 320, 141)),
        TableCell(start_row_offset_idx=1, end_row_offset_idx=2, start_col_offset_idx=1, end_col_offset_idx=2,
                  text="4 200.00", bbox=box(420, 105, 460, 118)),
    ])
    doc.add_table(data=shifted, prov=ProvenanceItem(page_no=1, bbox=box(30, 80, 560, 160), charspan=(0, 0)))

    els = elements_from_docling(doc, pdf_path=path)
    assert len(els) == 1 and els[0].kind == "table"
    lines = els[0].text.splitlines()
    assert any("Client Alpha SAS" in ln and "4 200.00" in ln and "KT" in ln for ln in lines)
    assert any("Vendor Beta EOOD" in ln and "150.00" in ln and "DT" in ln for ln in lines)


def test_aligned_table_keeps_docling_markdown():
    from docling_core.types.doc import BoundingBox, CoordOrigin, TableCell, TableData
    from classeur.readers.office import _table_rows_misaligned

    def box(l, t, r, b):
        return BoundingBox(l=l, t=t, r=r, b=b, coord_origin=CoordOrigin.TOPLEFT)

    # Row 0 has a 3-line wrapped cell next to a 1-line vertically centered cell: still overlaps, not misaligned.
    doc = DoclingDocument(name="ok")
    item = doc.add_table(data=TableData(num_rows=2, num_cols=2, table_cells=[
        TableCell(start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=0, end_col_offset_idx=1,
                  text="Line 1\nLine 2\nLine 3", bbox=box(40, 100, 200, 136)),
        TableCell(start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=1, end_col_offset_idx=2,
                  text="100.00", bbox=box(400, 112, 460, 124)),
        TableCell(start_row_offset_idx=1, end_row_offset_idx=2, start_col_offset_idx=0, end_col_offset_idx=1,
                  text="Next row", bbox=box(40, 142, 200, 154)),
        TableCell(start_row_offset_idx=1, end_row_offset_idx=2, start_col_offset_idx=1, end_col_offset_idx=2,
                  text="200.00", bbox=box(400, 142, 460, 154)),
    ]))
    assert not _table_rows_misaligned(item, 842.0)


def test_inline_html_fragments_coalesce_into_one_element_and_table_children_are_not_duplicated():
    from docling_core.types.doc import GroupLabel, TableCell, TableData

    doc = DoclingDocument(name="contract")
    inline = doc.add_group(label=GroupLabel.INLINE)
    doc.add_text(label=DocItemLabel.TEXT, text="Expires on the fifteenth (15", parent=inline)
    doc.add_text(label=DocItemLabel.TEXT, text="th", parent=inline)
    doc.add_text(label=DocItemLabel.TEXT, text=") anniversary, per ", parent=inline)
    doc.add_text(label=DocItemLabel.TEXT, text="Section 3.1(b)", parent=inline)
    doc.add_text(label=DocItemLabel.TEXT, text=".", parent=inline)

    tbl = doc.add_table(data=TableData(num_rows=1, num_cols=2, table_cells=[
        TableCell(start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=0, end_col_offset_idx=1, text="2015"),
        TableCell(start_row_offset_idx=0, end_row_offset_idx=1, start_col_offset_idx=1, end_col_offset_idx=2, text="$1,587,653"),
    ]))
    # Simulate Docling HTML emitting rich-cell child TextItems under a TableItem.
    cell_grp = doc.add_group(parent=tbl)
    doc.add_text(label=DocItemLabel.TEXT, text="2015", parent=cell_grp)
    doc.add_text(label=DocItemLabel.TEXT, text="$1,587,653", parent=cell_grp)

    els = elements_from_docling(doc)
    assert [(e.kind, e.text) for e in els] == [
        ("text", "Expires on the fifteenth (15th) anniversary, per Section 3.1(b)."),
        ("table", els[1].text),
    ]
    assert "2015" in els[1].text and "$1,587,653" in els[1].text
