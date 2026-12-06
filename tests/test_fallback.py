"""The fallback worker reads text PDFs the GPU queue has kept 10 minutes; scans wait for a GPU however long it takes."""
from classeur.store import add_file, get_document
from classeur.worker import handle_next, process_fallback_job, sweep_ocr_queue
from tests.helpers import make_pdf, process_all


def age(admin, doc_id, seconds):  # through the superuser: jobs have row rules
    admin.execute("update jobs set updated_at = now() - make_interval(secs => %s) where document_id = %s",
                  [seconds, doc_id])


def queued_stages(conn, doc_id):
    return [r["stage"] for r in conn.execute(
        "select stage from jobs where document_id = %s and status = 'queued' order by id", [doc_id])]


def _gpu_pdf(conn, monkeypatch, pages, *, on=None):
    monkeypatch.setenv("GPU_AUTOSCALE", "on")
    doc_id, _ = add_file(on or conn, make_pdf(pages), "lease.pdf")
    process_all(conn)
    return doc_id


def test_a_text_pdf_waiting_ten_minutes_goes_to_the_fallback(conn, admin, data_dir, monkeypatch):
    doc_id = _gpu_pdf(conn, monkeypatch, ["Rent 4,200 EUR"])
    age(admin, doc_id, 590)
    assert sweep_ocr_queue(conn) == 0
    age(admin, doc_id, 600)
    assert sweep_ocr_queue(conn) == 1
    assert queued_stages(conn, doc_id) == ["fallback"]


def test_the_fallback_reads_text_pages_and_leaves_scans_to_the_gpu(conn, admin, data_dir, monkeypatch):
    mixed = _gpu_pdf(conn, monkeypatch, ["Rent 4,200 EUR", None])
    text = _gpu_pdf(conn, monkeypatch, ["Rent 4,200 EUR", "Term 9 years"])
    for doc_id in (mixed, text):
        age(admin, doc_id, 600)
    while sweep_ocr_queue(conn):
        assert handle_next(conn, "fallback", process_fallback_job, "t")
    doc = get_document(conn, mixed)
    assert doc["status"] == "ocr" and doc["parsed"]["fallback_done"] is True and doc["parsed"]["ocr_pages"] == [2]
    assert queued_stages(conn, mixed) == ["ocr"]
    methods = {r["method"] for r in conn.execute("select method from elements where document_id = %s", [mixed])}
    assert methods == {"docling"}  # the first glance's text is replaced
    assert get_document(conn, text)["status"] == "extracting"


def test_a_mixed_pdf_is_never_handed_over_twice_and_never_gives_up(conn, admin, data_dir, monkeypatch):
    # Since 2026-11-27 the OCR worker keeps renting GPUs instead of failing scans after an hour without one.
    doc_id = _gpu_pdf(conn, monkeypatch, ["Rent 4,200 EUR", None])
    age(admin, doc_id, 600)
    sweep_ocr_queue(conn)
    assert handle_next(conn, "fallback", process_fallback_job, "t")
    age(admin, doc_id, 6 * 3600)
    assert sweep_ocr_queue(conn) == 0
    assert get_document(conn, doc_id)["status"] == "ocr" and queued_stages(conn, doc_id) == ["ocr"]



def test_the_sweep_sees_every_team(conn, conn2, admin, data_dir, monkeypatch):
    doc_id = _gpu_pdf(conn, monkeypatch, ["Rent 4,200 EUR"], on=conn2)
    age(admin, doc_id, 600)
    assert sweep_ocr_queue(conn) == 1


def test_the_fallback_takes_one_pdf_at_a_time(conn, admin, data_dir, monkeypatch):
    # Review, 2026-11-25: moving every waiting PDF at once left a GPU that came up a minute later with nothing to read.
    first = _gpu_pdf(conn, monkeypatch, ["Rent 4,200 EUR"])
    second = _gpu_pdf(conn, monkeypatch, ["Term 9 years"])
    admin.execute("update jobs set attempts = 2")  # e.g. two GPU attempts that found no GPU
    for doc_id in (first, second):
        age(admin, doc_id, 600)
    assert sweep_ocr_queue(conn) == 1
    assert sweep_ocr_queue(conn) == 0  # the fallback has one already
    assert queued_stages(conn, first) == ["fallback"] and queued_stages(conn, second) == ["ocr"]
    assert admin.execute("select attempts from jobs where stage = 'fallback'").fetchone()["attempts"] == 0
    assert handle_next(conn, "fallback", process_fallback_job, "t")
    assert sweep_ocr_queue(conn) == 1
    assert queued_stages(conn, second) == ["fallback"]
