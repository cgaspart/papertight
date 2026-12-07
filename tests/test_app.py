from fastapi.testclient import TestClient

from classeur.identity import save_me
from classeur.resolve import resolve_all
from classeur.store import add_file
from tests.helpers import ME, extracted, invoice_answer


def upload(client, name="a.txt", data=b"hello", **kw):
    return client.post("/api/documents", files=[("files", (name, data, "text/plain"))], **kw)


def test_the_app_brings_the_schema_up_to_date_when_it_starts(conn, admin):
    from classeur.app import app

    admin.execute("drop function ocr_queue()")
    admin.execute("delete from schema_applied")  # as when schema.sql has changed since the last start
    with TestClient(app, base_url="http://localhost"):  # runs the app's start-up
        assert conn.execute("select queued from ocr_queue()").fetchone() == {"queued": 0}


def test_upload_stores_file_and_queues_parse(client, conn, data_dir):
    r = upload(client)
    doc = conn.execute("select * from documents").fetchone()
    assert r.status_code == 200 and r.json() == {"documents": [{"id": doc["id"], "filename": "a.txt", "created": True, "held": False}]}
    assert (doc["filename"], doc["mime"], doc["status"]) == ("a.txt", "text/plain", "queued")
    assert (data_dir / "files" / doc["sha256"]).read_bytes() == b"hello"
    assert conn.execute("select stage, status from jobs").fetchone() == {"stage": "parse", "status": "queued"}


def test_same_bytes_twice_is_one_document(client, conn):
    answers = [upload(client, name, b"same").json()["documents"][0] for name in ("a.txt", "copy.txt")]
    assert [a["created"] for a in answers] == [True, False] and answers[0]["id"] == answers[1]["id"]
    assert conn.execute("select count(*) as n from documents").fetchone()["n"] == 1
    assert conn.execute("select count(*) as n from jobs").fetchone()["n"] == 1


def test_the_list_shows_top_level_documents_and_says_while_any_is_unfinished(client, conn, data_dir):
    parent, _ = add_file(conn, b"p", "mail.eml")
    add_file(conn, b"c", "attachment.pdf", parent_id=parent)
    page = client.get("/api/documents").json()
    assert [d["filename"] for d in page["documents"]] == ["mail.eml"] and page["busy"] is True
    assert (page["total"], page["read"]) == (1, 0)
    assert set(page["documents"][0]) == {"id", "filename", "kind", "status", "method", "error", "created_at", "elements",
                                         "type", "direction", "occurred_at", "amount_gross", "currency",
                                         "counterparty_name", "stage", "steps", "progress", "stage_since"}
    conn.execute("update documents set status = 'done', kind = 'pdf'")
    page = client.get("/api/documents").json()
    assert page["busy"] is False and page["kinds"] == ["pdf"] and (page["total"], page["read"]) == (1, 1)
    by_kind = client.get("/api/documents?kind=pdf").json()
    assert {d["filename"] for d in by_kind["documents"]} == {"mail.eml", "attachment.pdf"} and by_kind["kind"] == "pdf"


def test_the_list_says_what_each_document_is_from_its_main_record(client, conn, data_dir):
    save_me(conn, ME)
    unread, _ = add_file(conn, b"new", "IMG_2041.jpg")
    invoice = extracted(conn, invoice_answer({"name": "Lumen Studio SAS"}, ME[0]))
    statement = extracted(conn, {
        "type": "Bank statement", "occurred_at": "2026-11-30", "summary": "November.", "parties": [], "amounts": None,
        "fields": {}, "facts": [], "links": [],
        "bank_lines": [{"date": "2026-11-25", "amount": -1234.56, "currency": "EUR", "label": "VIR LUMEN", "ref": None}]})
    resolve_all(conn)
    page = client.get("/api/documents").json()
    assert {d["id"]: (d["type"], d["direction"]) for d in page["documents"]} == {
        unread: (None, None),                # not read yet
        invoice: ("invoice", "received"),
        statement: ("bank_statement", None)}  # the statement itself, never one of its bank lines
    assert page["types"] == ["bank_statement", "invoice"]
    # The same record gives the row its own date, its total and who it is with; a statement has no total and nobody.
    rows = {d["id"]: (d["occurred_at"] and d["occurred_at"][:10], d["amount_gross"], d["currency"], d["counterparty_name"])
            for d in page["documents"]}
    assert rows == {unread: (None, None, None, None),
                    invoice: ("2026-11-20", 1234.56, "EUR", "Lumen Studio SAS"),
                    statement: ("2026-11-30", None, None, None)}


def test_scans_waiting_for_a_gpu_do_not_keep_the_list_refreshing(client, conn, data_dir, monkeypatch):
    monkeypatch.delenv("GPU_AUTOSCALE", raising=False)
    add_file(conn, b"\x89PNG\r\n\x1a\n", "receipt.png")
    conn.execute("update documents set status = 'ocr'")
    page = client.get("/api/documents").json()
    assert page["busy"] is False and page["waiting_for_gpu"] is True
    monkeypatch.setenv("GPU_AUTOSCALE", "on")
    page = client.get("/api/documents").json()
    assert page["busy"] is True and page["waiting_for_gpu"] is False


def test_extracting_documents_wait_on_openrouter_key(client, conn, data_dir, monkeypatch):
    add_file(conn, b"hello", "a.txt")
    conn.execute("update documents set status = 'extracting'")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    page = client.get("/api/documents").json()
    assert page["busy"] is False and page["waiting_for_llm"] is True
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    page = client.get("/api/documents").json()
    assert page["busy"] is True and page["waiting_for_llm"] is False
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:11434/v1")
    page = client.get("/api/documents").json()
    assert page["busy"] is False and page["waiting_for_llm"] is True  # off OpenRouter, CHAT_MODEL is required
    monkeypatch.setenv("CHAT_MODEL", "qwen3:14b")
    page = client.get("/api/documents").json()
    assert page["busy"] is True and page["waiting_for_llm"] is False


def test_a_guest_never_gets_the_raw_error_and_the_owner_does(client, owner_client, conn, data_dir):
    doc, _ = add_file(conn, b"x", "broken.pdf")
    conn.execute("update documents set status = 'failed', error = 'RuntimeError: /app/data/files/ab12 is not a PDF'")
    for browser, error in ((client, None), (owner_client, "RuntimeError: /app/data/files/ab12 is not a PDF")):
        listed = browser.get("/api/documents").json()["documents"][0]
        assert (listed["status"], listed["error"]) == ("failed", error)
        assert browser.get(f"/api/documents/{doc}").json()["document"]["error"] == error


def test_try_again_reads_a_failed_document_from_the_start(client, conn, data_dir):
    doc, _ = add_file(conn, b"x", "broken.pdf")
    assert client.post(f"/api/documents/{doc}/retry").status_code == 409  # it has not failed
    conn.execute("update documents set status = 'failed', error = 'boom'")
    conn.execute("update jobs set status = 'failed'")
    assert client.post(f"/api/documents/{doc}/retry").json() == {"id": doc, "status": "queued"}
    assert conn.execute("select status, error from documents").fetchone() == {"status": "queued", "error": None}
    assert [r["status"] for r in conn.execute("select status from jobs order by id")] == ["failed", "queued"]
    assert client.post("/api/documents/999/retry").status_code == 404


def test_unknown_host_is_refused(client):
    # DNS rebinding: a website whose name points at 127.0.0.1 must not read your documents.
    assert client.get("/api/documents", headers={"host": "evil.example"}).status_code == 400


def test_the_public_name_is_a_known_host_once_it_is_set(client, monkeypatch):
    assert client.get("/api/documents", headers={"host": "classeur.example.com"}).status_code == 400
    monkeypatch.setenv("PUBLIC_HOSTS", "classeur.example.com, www.classeur.example.com")
    assert client.get("/api/documents", headers={"host": "classeur.example.com"}).status_code == 200
    r = upload(client, headers={"host": "www.classeur.example.com", "origin": "https://classeur.example.com"})
    assert r.status_code == 200
    assert upload(client, headers={"host": "classeur.example.com", "origin": "https://evil.example"}).status_code == 403


def test_the_api_is_not_described_to_strangers(anon):
    # /openapi.json would list every route, the owner's GPU pages included.
    for path in ("/openapi.json", "/docs", "/redoc"):
        text = anon.get(path).text.lower()
        assert "openapi" not in text and "swagger" not in text and "/gpu" not in text


def test_another_program_on_this_computer_is_another_site(client, conn):
    assert upload(client, data=b"x", headers={"origin": "http://localhost:9999"}).status_code == 403
    assert upload(client, data=b"x", headers={"host": "localhost:5173", "origin": "http://localhost:9999"}).status_code == 403
    assert conn.execute("select count(*) as n from documents").fetchone()["n"] == 0
    assert upload(client, data=b"x", headers={"host": "localhost:5173", "origin": "http://localhost:5173"}).status_code == 200


def test_cross_site_upload_is_refused(client, conn):
    assert upload(client, data=b"x", headers={"origin": "https://evil.example"}).status_code == 403
    assert upload(client, data=b"x", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert conn.execute("select count(*) as n from documents").fetchone()["n"] == 0


def test_a_document_comes_with_what_was_read_from_it_and_nothing_internal(client, conn, data_dir):
    doc_id, _ = add_file(conn, b"x", "<script>alert(1)</script>.txt")
    conn.execute("update documents set parsed = '{\"raw\": 1}', extraction = '{\"output\": {}}' where id = %s", [doc_id])
    element = conn.execute(
        "insert into elements (document_id, kind, text, method, page) values (%s, 'paragraph', '<b>hi</b>', 'text', 2) "
        "returning id", [doc_id]).fetchone()["id"]
    page = client.get(f"/api/documents/{doc_id}").json()
    assert set(page) == {"document", "parent", "children", "linked", "elements", "elements_total", "records", "lines", "directed"}
    assert page["document"] | {"created_at": None, "stage_since": None} == {
        "id": doc_id, "parent_id": None, "filename": "<script>alert(1)</script>.txt", "mime": "text/plain",
        "kind": None, "method": None, "status": "queued", "error": None, "created_at": None, "is_pdf": False,
        "stage": "unboxing", "steps": ["unboxing", "connecting", "ready"], "progress": None, "stage_since": None}
    assert page["elements"] == [{"id": element, "kind": "paragraph", "page": 2, "locator": None, "method": "text",
                                 "text": "<b>hi</b>"}]  # as data: the screen shows it as text


def test_a_document_inside_another_names_its_parent_and_the_parent_lists_it(client, conn, data_dir):
    parent, _ = add_file(conn, b"p", "mail.eml")
    child, _ = add_file(conn, b"c", "attachment.pdf", parent_id=parent)
    assert client.get(f"/api/documents/{child}").json()["parent"] == {"id": parent, "filename": "mail.eml"}
    assert client.get(f"/api/documents/{parent}").json()["children"] == [
        {"id": child, "filename": "attachment.pdf", "status": "queued"}]


def test_files_inline_only_for_pdf_and_images(client, conn, data_dir):
    pdf, _ = add_file(conn, b"%PDF-1.4", "a.pdf")
    html, _ = add_file(conn, b"<script>x</script>", "a.html")
    r = client.get(f"/api/files/{pdf}")
    assert r.content == b"%PDF-1.4" and r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].startswith("inline")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert client.get(f"/api/files/{html}").headers["content-disposition"].startswith("attachment")


def test_unknown_document_is_404(client):
    assert client.get("/api/documents/999").status_code == 404
    assert client.get("/api/files/999").status_code == 404
