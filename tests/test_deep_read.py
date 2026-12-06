"""The GPU's deep read: 8 pages in flight, its page count saved as it goes, and a text PDF it can't read handed on."""
import threading
import time
from functools import partial

from classeur import telemetry_store
from classeur.ocr.gpu_engine import gpu_ocr
from classeur.ocr_worker import process_ocr_job
from classeur.readers import Element
from classeur.store import add_file, get_document
from classeur.worker import handle_next
from tests.helpers import make_pdf, process_all


def queued_stages(conn, doc_id):
    return [r["stage"] for r in conn.execute(
        "select stage from jobs where document_id = %s and status = 'queued' order by id", [doc_id])]


def events(name):
    return telemetry_store.page({"event": name}, limit=50)["events"]


def test_pages_are_read_eight_at_a_time_in_order_with_progress():
    seen, lock, running, peak = [], threading.Lock(), [0], [0]

    def slow_page(png, page, base_url):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05)
        with lock:
            running[0] -= 1
        return [Element("paragraph", f"p{page}", page=page)]

    ocr = gpu_ocr("paddleocr-vl", "http://gpu", readers={"paddleocr-vl": (slow_page, 200)})
    out = ocr(make_pdf(["a"] * 12), "application/pdf", list(range(1, 13)), on_page=lambda d, t: seen.append((d, t)))
    assert [e.page for e in out] == list(range(1, 13))
    assert seen == [(n, 12) for n in range(1, 13)] and peak[0] == 8


def _gpu_pdf(conn, monkeypatch, pages):
    monkeypatch.setenv("GPU_AUTOSCALE", "on")
    doc_id, _ = add_file(conn, make_pdf(pages), "lease.pdf")
    process_all(conn)  # first glance: every page waits for the GPU
    return doc_id


def test_deep_read_saves_progress_and_records_pages(conn, data_dir, monkeypatch):
    doc_id = _gpu_pdf(conn, monkeypatch, ["Rent", "Term", None])

    def engine(data, mime, pages, on_page=None):
        for n in pages:
            on_page(n, len(pages))
        return [Element("paragraph", f"page {n}", page=n, method="ocr:paddleocr-vl") for n in pages]

    assert handle_next(conn, "ocr", partial(process_ocr_job, engine=engine), "t")
    doc = get_document(conn, doc_id)
    assert doc["progress"] == {"done": 3, "total": 3} and doc["status"] == "extracting"
    assert [e["pages"] for e in events("ocr.read")] == [3]
    assert events("ocr.read")[0]["team_id"] == 1


def _broken(data, mime, pages, on_page=None):
    raise RuntimeError("HTTP 500: the VLM does not answer")


def test_a_text_pdf_the_gpu_keeps_failing_goes_to_the_fallback(conn, data_dir, monkeypatch):
    doc_id = _gpu_pdf(conn, monkeypatch, ["Rent 4,200 EUR", None])
    while handle_next(conn, "ocr", partial(process_ocr_job, engine=_broken), "t"):
        pass
    assert get_document(conn, doc_id)["status"] == "ocr"
    assert queued_stages(conn, doc_id) == ["fallback"]
    assert len(events("ocr.handed_to_fallback")) == 1


def test_a_scan_the_gpu_keeps_failing_still_fails(conn, data_dir, monkeypatch):
    doc_id = _gpu_pdf(conn, monkeypatch, [None])
    while handle_next(conn, "ocr", partial(process_ocr_job, engine=_broken), "t"):
        pass
    assert get_document(conn, doc_id)["status"] == "failed" and queued_stages(conn, doc_id) == []


def test_a_removed_team_does_not_stop_the_ocr_worker(conn, admin, data_dir, monkeypatch):
    doc_id = _gpu_pdf(conn, monkeypatch, ["Rent", None])

    def removed_meanwhile(data, mime, pages, on_page=None):
        admin.execute("delete from documents where id = %s", [doc_id])  # as accounts.remove does
        raise RuntimeError("HTTP 500")

    admin.execute("update jobs set attempts = 2 where document_id = %s", [doc_id])  # its last attempt
    assert handle_next(conn, "ocr", partial(process_ocr_job, engine=removed_meanwhile), "t")
    assert get_document(conn, doc_id) is None


def test_a_new_attempt_starts_its_page_count_over(conn, admin, data_dir, monkeypatch):
    doc_id = _gpu_pdf(conn, monkeypatch, ["Rent", "Term"])
    admin.execute("""update documents set progress = '{"done": 1, "total": 2}' where id = %s""", [doc_id])
    seen = []

    def engine(data, mime, pages, on_page=None):
        seen.append(get_document(conn, doc_id)["progress"])
        return []

    assert handle_next(conn, "ocr", partial(process_ocr_job, engine=engine), "t")
    assert seen == [None]
