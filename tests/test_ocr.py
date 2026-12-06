from functools import partial

from classeur.gpu.session import Session
from classeur.ocr import markdown_blocks
from classeur.ocr_worker import engine_for, process_ocr_job
from classeur.readers import Element
from classeur.store import add_file, get_document
from classeur.worker import handle_next, step
from tests.helpers import make_pdf, process_all




def test_markdown_blocks():
    md = "# FACTURE F-1\n\nDate : 03/10/2026\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n![img-0.jpeg](img-0.jpeg)"
    assert markdown_blocks(md) == [("title", "FACTURE F-1"), ("paragraph", "Date : 03/10/2026"),
                                   ("table", "| A | B |\n|---|---|\n| 1 | 2 |")]






def test_ocr_job_adds_elements_and_finishes(conn, data_dir):
    doc_id, _ = add_file(conn, make_pdf(["Texte", None]), "mixed.pdf")
    process_all(conn)

    def fake(data, mime, pages, on_page=None):
        return [Element(kind="paragraph", text="Total 300,00 €", page=pages[0], method="ocr:olmocr")]

    assert handle_next(conn, "ocr", partial(process_ocr_job, engine=fake), "t")
    doc = get_document(conn, doc_id)
    assert (doc["status"], doc["method"]) == ("extracting", "docling+ocr:olmocr")
    assert conn.execute("select page from elements where method = 'ocr:olmocr'").fetchone() == {"page": 2}


def test_ocr_errors_retry_then_fail(conn, data_dir):
    doc_id, _ = add_file(conn, b"\x89PNG\r\n\x1a\n", "receipt.png")
    process_all(conn)

    def broken(data, mime, pages, on_page=None):
        raise RuntimeError("HTTP 429: rate limited")

    while handle_next(conn, "ocr", partial(process_ocr_job, engine=broken), "t"):
        pass
    doc = get_document(conn, doc_id)
    assert doc["status"] == "failed" and "429" in doc["error"]


GPU = Session(provider="vast", engine="olmocr", ssh_user="root", ssh_host="ssh5.vast.ai", ssh_port=31022,
              gpu="RTX-4090", price_per_hr=0.35, instance_id="7835610")


def test_a_rented_gpu_reads_documents():
    assert callable(engine_for(GPU, base_url=lambda s: "http://127.0.0.1:18080"))


def test_nothing_is_claimed_without_an_engine(conn, data_dir):
    add_file(conn, b"\x89PNG\r\n\x1a\n", "receipt.png")
    process_all(conn)
    assert step(conn, "ocr", process_ocr_job, "t", ready=lambda: False) is False
    assert conn.execute("select status from jobs where stage = 'ocr'").fetchone()["status"] == "queued"


def test_an_engine_that_fails_two_reads_in_a_row_gets_no_more_scans(monkeypatch):
    # Review, 2026-11-23: an engine whose health URL still answered failed every queued scan in turn.
    # Review, 2026-11-25: with 8 pages in flight, two pages timing out together must not end the rental; 16 failed
    # pages in a row (two whole batches, two attempts) do.
    import io
    import classeur.ocr_worker as worker
    from classeur.ocr import gpu_engine
    ready = Session(**{**vars(GPU), "instance_id": "broken-1", "engine_ready_at": 1.0})
    failing = {"now": True}

    def engine(png, page, base_url):
        if failing["now"]:
            raise RuntimeError("HTTP 500: the VLM does not answer")
        return []
    monkeypatch.setitem(gpu_engine.PAGE_READERS, "olmocr", (engine, 64))
    monkeypatch.setattr(worker, "tunnel_url", lambda s: "http://127.0.0.1:18080")
    monkeypatch.setattr(worker.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"{}"))  # /docs answers

    def read(pages: int, fail: bool):
        failing["now"] = fail
        ocr = engine_for(ready, base_url=lambda s: "http://x")
        try:
            ocr(make_pdf(["a"] * pages), "application/pdf", list(range(1, pages + 1)))
        except RuntimeError:
            pass
        worker._health.clear()  # else the 10 s cache answers
        return worker.gpu_healthy(ready)

    assert read(2, fail=True) is True     # two pages failing together: a blip
    assert read(1, fail=False) is True    # a page read resets the count
    assert read(8, fail=True) is True     # one whole failed batch
    assert read(8, fail=True) is False    # a second one in a row: broken


def test_pages_render_the_same_when_several_gpus_render_at_once():
    # Several GPUs read at once since 2026-11-27, and pdfium is not thread-safe.
    from concurrent.futures import ThreadPoolExecutor
    from classeur.ocr.pages import render_pages
    pdf = make_pdf([f"Page {n}" for n in range(1, 7)])
    alone = render_pages(pdf, "application/pdf", list(range(1, 7)), 800)
    with ThreadPoolExecutor(6) as pool:
        together = list(pool.map(lambda _: render_pages(pdf, "application/pdf", list(range(1, 7)), 800), range(12)))
    assert all(t == alone for t in together)
