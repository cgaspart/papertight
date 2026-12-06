import io
import json

import docx
import openpyxl
import pptx
import pytest

from classeur.queue import claim
from classeur.store import add_file, get_document
from tests.helpers import CALL, make_eml, make_pdf, process_all


def test_json_upload_becomes_elements(conn, data_dir):
    doc_id, _ = add_file(conn, json.dumps(CALL).encode(), "call.json")
    process_all(conn)
    doc = get_document(conn, doc_id)
    assert (doc["kind"], doc["method"], doc["status"]) == ("json", "json", "extracting")
    assert conn.execute("select count(*) as n from elements where document_id = %s", [doc_id]).fetchone()["n"] == 4


def test_unsupported_file_is_kept_and_marked(conn, data_dir):
    doc_id, _ = add_file(conn, b"\x00\x00\x00\x18ftypheic", "photo.heic")
    process_all(conn)
    assert get_document(conn, doc_id)["status"] == "unsupported"


def test_deploy_requeues_unsupported_files_of_a_type_now_read(conn, admin, data_dir):
    from classeur.worker import requeue_unsupported
    heic, _ = add_file(conn, b"\x00\x00\x00\x18ftypheic", "photo.heic")
    notes, _ = add_file(conn, b"hello", "notes.txt")
    process_all(conn)
    conn.execute("update documents set status = 'unsupported' where id = %s", [notes])  # as an older release left it
    assert requeue_unsupported(admin) == 1
    process_all(conn)
    assert (get_document(conn, heic)["status"], get_document(conn, notes)["status"]) == ("unsupported", "extracting")


def test_image_goes_to_ocr_queue(conn, data_dir):
    doc_id, _ = add_file(conn, b"\x89PNG\r\n\x1a\n", "receipt")
    process_all(conn)
    doc = get_document(conn, doc_id)
    assert (doc["kind"], doc["status"], doc["parsed"]["ocr_pages"]) == ("image", "ocr", [1])
    assert claim(conn, "ocr", "t")["document_id"] == doc_id


def test_empty_image_fails_at_once_without_waiting_for_a_gpu(conn, data_dir):
    doc_id, _ = add_file(conn, b"", "CamScanner.JPG")
    process_all(conn)
    doc = get_document(conn, doc_id)
    assert doc["status"] == "failed" and doc["error"].startswith("EmptyFile")
    assert claim(conn, "ocr", "t") is None


def test_bad_json_fails_after_three_attempts_without_elements(conn, data_dir):
    doc_id, _ = add_file(conn, b"{nope", "bad.json")
    process_all(conn)
    doc = get_document(conn, doc_id)
    assert doc["status"] == "failed" and doc["error"].startswith("JSONDecodeError")
    assert conn.execute("select count(*) as n from elements").fetchone()["n"] == 0


def test_attachment_already_uploaded_is_linked_not_duplicated(conn, data_dir):
    notes_id, _ = add_file(conn, b"Compte rendu", "notes.txt")
    mail_id, _ = add_file(conn, make_eml(attachments=(("notes.txt", b"Compte rendu", "text/plain"),)), "m.eml")
    process_all(conn)
    assert get_document(conn, mail_id)["parsed"]["children"] == [{"filename": "notes.txt", "document_id": notes_id}]
    assert conn.execute("select count(*) as n from documents").fetchone()["n"] == 2


def test_mixed_pdf_reads_text_and_queues_scans(conn, data_dir):
    doc_id, _ = add_file(conn, make_pdf(["Facture F-2026-0142", None]), "mixed.pdf")
    process_all(conn)
    doc = get_document(conn, doc_id)
    assert (doc["status"], doc["method"], doc["parsed"]["ocr_pages"]) == ("ocr", "docling", [2])
    assert conn.execute("select distinct page from elements where document_id = %s", [doc_id]).fetchall() == [{"page": 1}]


def test_reupload_of_a_failed_document_tries_again(conn, data_dir):
    doc_id, _ = add_file(conn, b"{nope", "bad.json")
    process_all(conn)
    assert get_document(conn, doc_id)["status"] == "failed"
    assert add_file(conn, b"{nope", "bad.json") == (doc_id, False)
    assert get_document(conn, doc_id)["status"] == "queued"
    assert claim(conn, "parse", "w")["document_id"] == doc_id


def _xlsx() -> bytes:
    wb = openpyxl.Workbook()
    wb.active.append(["Client", "Montant"])
    wb.active.append(["Acme", 1000])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _docx() -> bytes:
    d = docx.Document()
    d.add_paragraph("Contrat de prestation")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _pptx() -> bytes:
    prs = pptx.Presentation()
    prs.slides.add_slide(prs.slide_layouts[1]).shapes.title.text = "Devis refonte"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


SAMPLES = {
    "notes.txt": lambda: b"Bonjour\n\nFin",
    "call.json": lambda: json.dumps(CALL).encode(),
    "releve.csv": lambda: "Date;Montant\n03/10/2026;12,50\n".encode(),
    "clients.xlsx": _xlsx,
    "m.eml": make_eml,
    "contrat.docx": _docx,
    "deck.pptx": _pptx,
    "page.html": lambda: b"<html><body><h1>Devis</h1><p>Total 300 EUR</p></body></html>",
    "notes.md": lambda: b"# Devis\n\nTotal 300 EUR\n",
    "facture.pdf": lambda: make_pdf(["Facture F-1"]),
}


@pytest.mark.parametrize("name", SAMPLES)
def test_every_kind_reads_through_the_stored_file(conn, data_dir, name):
    # Stored files are named by hash, without extension: readers must not depend on the name.
    doc_id, _ = add_file(conn, SAMPLES[name](), name)
    process_all(conn)
    doc = get_document(conn, doc_id)
    assert doc["status"] == "extracting", doc["error"]
    assert conn.execute("select count(*) as n from elements where document_id = %s", [doc_id]).fetchone()["n"] > 0


def _stops() -> None:
    """A worker process that ends at once."""


def test_the_worker_stops_when_one_of_its_processes_does(conn):
    # Docker then restarts it, and reset_running puts the stopped process's job back in line.
    from classeur.worker import run_processes
    with pytest.raises(RuntimeError, match="exit code 0"):
        run_processes(_stops, 2, None)
