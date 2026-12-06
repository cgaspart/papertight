"""With GPU_AUTOSCALE=on a PDF is readable from its text layer at once, and every page waits for the rented GPU."""
from classeur.readers import read
from classeur.store import add_file, get_document
from tests.helpers import make_pdf, process_all, write


def test_first_glance_reads_text_pages_and_queues_every_page(tmp_path, monkeypatch):
    monkeypatch.setenv("GPU_AUTOSCALE", " On ")
    result = read(write(tmp_path, "c.pdf", make_pdf(["Clause 1 rent", None, "Clause 9 term"])), "pdf")
    assert [e.page for e in result.elements] == [1, 3] and {e.method for e in result.elements} == {"text"}
    assert "Clause 9 term" in result.elements[1].text
    assert result.ocr_pages == [1, 2, 3]
    assert result.parsed["first_glance"] is True and result.parsed["text_pages"] == 2


def test_without_gpu_autoscale_pdfs_read_as_before(tmp_path, monkeypatch):
    monkeypatch.delenv("GPU_AUTOSCALE", raising=False)
    monkeypatch.setattr("classeur.readers.office.read_pdf", lambda path: "docling path")
    assert read(write(tmp_path, "c.pdf", make_pdf(["x"])), "pdf") == "docling path"


def test_parse_job_makes_the_text_searchable_and_waits_for_the_gpu(conn, data_dir, monkeypatch):
    monkeypatch.setenv("GPU_AUTOSCALE", "on")
    doc_id, _ = add_file(conn, make_pdf(["Rent 4,200 EUR", "Term 9 years"]), "lease.pdf")
    # A try again after a deep read: the last run's page count must not show on the new one.
    conn.execute("""update documents set progress = '{"done": 37, "total": 112}' where id = %s""", [doc_id])
    process_all(conn)
    doc = get_document(conn, doc_id)
    assert doc["status"] == "ocr" and doc["progress"] is None
    assert conn.execute("select count(*) as n from elements where document_id = %s", [doc_id]).fetchone()["n"] == 2
    stages = [r["stage"] for r in conn.execute(
        "select stage from jobs where document_id = %s and status = 'queued'", [doc_id])]
    assert stages == ["ocr"]  # no extraction before the deep read
