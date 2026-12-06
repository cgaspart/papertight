import asyncio
import json
from functools import partial
from uuid import uuid4

import httpx
import openai
import pytest

from classeur import telemetry, telemetry_store
from classeur.agent import answer
from classeur.app import COOKIE
from classeur.extract_worker import process_extract_job
from classeur.extraction import openrouter_complete
from classeur.http import HTTPStatusError
from classeur.worker import handle_next
from tests.helpers import process_all
from tests.test_agent import StubLLM, reply
from tests.test_extract_worker import FIXTURES


@pytest.fixture
def capture(data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")
    return lambda: list(telemetry_store.history())


def test_every_chat_round_correlates_with_the_transcript(client, capture, monkeypatch):
    llm = StubLLM([
        reply(calls=[("missing_tool", {"id": 1})]),
        reply("There are no unpaid invoices."),
    ])
    monkeypatch.setattr("classeur.app.answer", partial(answer, llm=llm))
    conversation = str(uuid4())
    response = client.post("/api/chat", json={
        "question": "Which invoices are unpaid?",
        "model": "deepseek",
        "history": [{"question": "Which month?", "answer": "September"}],
        "conversation_id": conversation,
    })
    assert response.status_code == 200
    trace = [event for event in capture() if event.get("request_id") == response.headers["x-request-id"]]
    assert [event["event"] for event in trace] == [
        "chat.started", "chat.model_started", "chat.model_finished", "chat.step",
        "chat.model_started", "chat.model_finished", "chat.answer", "http.request",
    ]
    assert {event["conversation_id"] for event in trace} == {conversation}
    assert {event["team_id"] for event in trace} == {1}
    assert trace[0]["question"] == "Which invoices are unpaid?"
    assert trace[0]["history"] == [{"question": "Which month?", "answer": "September"}]
    assert trace[2]["tokens"] == {"prompt": 10, "completion": 5}
    assert trace[2]["cost"] == 0.001
    assert trace[3]["args"] == {"id": 1} and trace[3]["failed"] is True
    assert "missing_tool" in trace[3]["result"]
    assert trace[6]["text"] == "There are no unpaid invoices." and trace[6]["ending"] == "answered"
    assert "html" not in trace[6]
    assert trace[7]["status"] == 200 and trace[7]["completed"] is True


def test_provider_failure_is_visible_even_when_http_is_200(client, capture, monkeypatch):
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    response = httpx.Response(429, request=request)
    llm = StubLLM(raises=openai.RateLimitError("Provider is busy", response=response, body=None))
    monkeypatch.setattr("classeur.app.answer", partial(answer, llm=llm))
    result = client.post("/api/chat", json={"question": "Which invoices are late?", "model": "deepseek"})
    assert result.status_code == 200 and json.loads(result.text)["type"] == "error"
    failure = next(event for event in capture() if event["event"] == "chat.model_error")
    assert failure["status"] == 429 and failure["error_type"] == "RateLimitError" and failure["stack"]
    assert failure["request_id"] == result.headers["x-request-id"]
    terminal = next(event for event in capture() if event["event"] == "chat.error")
    assert terminal["ending"] == "transport"


def test_stream_error_has_a_stack_and_a_failed_request(client, capture, monkeypatch):
    async def broken(*args, **kwargs):
        yield {"type": "step", "tool": "search", "args": {}, "summary": "Searching"}
        raise RuntimeError("stream stopped")

    monkeypatch.setattr("classeur.app.answer", broken)
    with pytest.raises(RuntimeError, match="stream stopped"):
        client.post("/api/chat", json={"question": "q", "model": "deepseek"})
    events = capture()
    error = next(event for event in events if event["event"] == "http.error")
    assert error["message"] == "stream stopped" and "broken" in error["stack"]
    assert events[-1]["request_id"] == error["request_id"]
    assert events[-1]["status"] == 200 and events[-1]["completed"] is False and events[-1]["level"] == "error"


@pytest.mark.parametrize("interrupted", [False, True])
def test_real_asgi_stream_distinguishes_dropped_connections(client, capture, monkeypatch, interrupted):
    from classeur.app import app

    async def stream(*args, **kwargs):
        yield {"type": "step", "summary": "Searching"}
        if interrupted:
            await asyncio.Future()
        yield {"type": "answer", "text": "Done"}

    monkeypatch.setattr("classeur.app.answer", stream)
    cookie = f"{COOKIE}={client.cookies[COOKIE]}".encode()

    async def request():
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "scheme": "http", "method": "POST", "path": "/api/chat", "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"localhost"), (b"content-type", b"application/json"), (b"cookie", cookie)],
        }
        disconnected = asyncio.Event()
        request_received = False

        async def receive():
            nonlocal request_received
            if not request_received:
                request_received = True
                return {"type": "http.request", "body": b'{"question":"q","model":"deepseek"}'}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("more_body", False) == interrupted:
                disconnected.set()
                await asyncio.sleep(0)

        await asyncio.wait_for(app(scope, receive, send), timeout=3)

    asyncio.run(request())
    result = capture()[-1]
    assert result["event"] == "http.request"
    assert (result["completed"], result["disconnected"]) == (not interrupted, interrupted)
    assert result["level"] == ("warning" if interrupted else "info")


def test_an_upload_cut_midway_is_recorded_as_cut(client, capture):
    from classeur.app import app
    cookie = f"{COOKIE}={client.cookies[COOKIE]}".encode()
    part = b'--b\r\nContent-Disposition: form-data; name="files"; filename="a.pdf"\r\nContent-Type: application/pdf\r\n\r\n%PDF-1.4 '

    async def request():
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "scheme": "http", "method": "POST", "path": "/api/documents", "root_path": "",
            "query_string": b"", "headers": [(b"host", b"localhost"), (b"cookie", cookie),
                                             (b"content-type", b"multipart/form-data; boundary=b")],
        }
        messages = [{"type": "http.request", "body": part, "more_body": True}, {"type": "http.disconnect"}]

        async def receive():
            return messages.pop(0) if messages else {"type": "http.disconnect"}

        async def send(message):
            pass

        await asyncio.wait_for(app(scope, receive, send), timeout=3)

    asyncio.run(request())
    rejected = [e for e in capture() if e["event"] == "http.rejected"][-1]
    assert rejected["route"] == "/api/documents" and rejected["status"] == 400 and rejected["cut"] is True
    assert rejected["reason"].startswith("cut:")


def test_browser_events_are_bounded_and_keep_credentials_out(client, capture):
    related = str(uuid4())
    body = {
        "kind": "error",
        "page": "/invite/private-invite-token?email=someone@example.com",
        "message": "Browser crashed",
        "stack": ("at https://example.com/invite/private-invite-token and Bearer private-api-token\n"
                  "https://example.com/?access_token=oauth-secret\n"
                  "HTTP 400: {'api_key': 'provider-secret', 'password': 'private-password'}"),
        "related_request_id": related,
    }
    response = client.post("/api/telemetry/browser", json=body)
    assert response.status_code == 204
    event = next(event for event in capture() if event["event"] == "browser.error")
    assert event["page"] == "/invite/{token}" and event["related_request_id"] == related
    assert event["level"] == "error" and event["message"] == "Browser crashed"
    assert all(secret not in json.dumps(event) for secret in (
        "someone@example.com", "private-invite-token", "private-api-token", "oauth-secret",
        "provider-secret", "private-password",
    ))
    assert client.post("/api/telemetry/browser", json={**body, "kind": "unknown"}).status_code == 422
    assert client.post("/api/telemetry/browser", content=b" " * 32769,
                       headers={"content-type": "application/json"}).status_code == 413
    assert client.get("/api/telemetry/browser").status_code == 404


def test_validation_logs_reason_without_input(client, capture):
    response = client.post("/api/chat?invite=private-secret", json={
        "question": "q", "model": "private-secret",
    })
    assert response.status_code == 422
    failure = next(event for event in capture() if event["event"] == "http.validation_error")
    assert failure["issues"] == [{"field": ["body", "model"], "type": "value_error"}]
    assert "private-secret" not in json.dumps(capture())


def test_failed_upload_keeps_each_job_attempt(client, conn, capture):
    response = client.post("/api/documents", files={"files": ("bad.json", b"{nope")})
    assert response.status_code == 200
    process_all(conn)
    events = capture()
    uploaded = next(event for event in events if event["event"] == "document.uploaded")
    assert uploaded["request_id"] == response.headers["x-request-id"]
    assert uploaded["filename"] == "bad.json"
    errors = [event for event in events if event["event"] == "job.error"]
    assert [event["attempt"] for event in errors] == [1, 2, 3]
    assert {event["document_id"] for event in errors} == {uploaded["document_id"]}
    assert {event["error_type"] for event in errors} == {"JSONDecodeError"}
    assert all("process_parse_job" in event["stack"] for event in errors)
    assert [event["status"] for event in events if event["event"] == "job.finished"] == [
        "retry", "retry", "failed",
    ]


def test_extraction_records_a_transient_provider_error_and_recovery(client, conn, capture):
    ok = json.loads((FIXTURES / "qwen_extraction_reply.json").read_text())
    attempts = iter([HTTPStatusError(429, "Provider is busy"), ok])

    def http(*args):
        result = next(attempts)
        if isinstance(result, Exception):
            raise result
        return result

    assert client.post("/api/documents", files={"files": ("invoice.txt", b"Invoice F-123 total 1234.56 EUR")}).status_code == 200
    process_all(conn)
    complete = openrouter_complete(api_key="test-only", http=http, pause=0)
    assert handle_next(conn, "extract", partial(process_extract_job, complete=complete), "extract")
    events = capture()
    parsed = next(event for event in events if event["event"] == "document.parsed")
    assert parsed["kind"] == "txt" and parsed["elements"] >= 1 and parsed["ocr_pages"] == 0
    attempt_error = next(event for event in events if event["event"] == "extract.model_error")
    attempt_success = next(event for event in events if event["event"] == "extract.model_finished")
    extracted = next(event for event in events if event["event"] == "document.extracted")
    assert extracted["doc_type"] and extracted["records"] >= 1 and extracted["truncated"] is False
    assert attempt_error["provider_attempt"] == 1 and attempt_error["status"] == 429
    assert attempt_success["provider_attempt"] == 2 and attempt_success["finish_reason"] == "stop"
    assert attempt_error["job_id"] == attempt_success["job_id"] == events[-1]["job_id"]
    assert attempt_success["document_id"] == events[-1]["document_id"]
    assert events[-1]["status"] == "done"


def test_auth_identity_and_entity_lifecycle_events_are_recorded(admin, anon, client, conn, capture):
    from classeur import accounts

    token = accounts.invite(admin, "Demo Tester", "tester@example.com")
    assert anon.post(f"/api/invite/{token}", json={"password": "correct horse battery"}).status_code == 200
    assert anon.post("/api/login", json={"email": "tester@example.com", "password": "wrong-secret-password"}).status_code == 401
    assert client.put("/api/identity", json={"entities": [{"name": "Acme", "identifiers": "siren: 12"}]}).status_code == 422
    assert client.put("/api/identity", json={"entities": [{"name": "Acme", "identifiers": "siren: 123456789"}]}).status_code == 200
    entity_id = conn.execute("insert into entities (kind, name) values ('company', 'Temp Co') returning id").fetchone()["id"]
    assert client.delete(f"/api/entities/{entity_id}").status_code == 200

    events = capture()
    names = [event["event"] for event in events]
    assert {"auth.invite_accepted", "auth.login_failed", "identity.validation_error",
            "identity.saved", "entity.removed"} <= set(names)
    failed = next(event for event in events if event["event"] == "auth.login_failed")
    assert failed["reason"] == "wrong_password" and failed["locked"] is False
    assert "wrong-secret-password" not in json.dumps(events)


def test_embed_errors_are_throttled_and_recovery_is_recorded(conn, capture, monkeypatch):
    from classeur import search

    monkeypatch.setattr(search, "_last_embed_error", None)
    calls = iter([
        httpx.ConnectError("embed down"),
        httpx.ConnectError("embed down"),
        0,
    ])

    def fake_backfill(_conn):
        val = next(calls)
        if isinstance(val, Exception):
            raise val
        return val

    monkeypatch.setattr(search, "backfill_teams", fake_backfill)
    assert search.embed_new(conn) == search.RETRY_S
    assert search.embed_new(conn) == search.RETRY_S  # throttled identical error
    assert search.embed_new(conn) == 1               # recovered
    assert [e["event"] for e in capture()] == ["embed.error", "embed.recovered"]


def test_unexpected_provider_usage_does_not_block_extraction(capture):
    response = {"choices": [{"finish_reason": "stop"}], "usage": "provider sent incomplete metadata"}
    complete = openrouter_complete(api_key="test-only", http=lambda *args: response)
    with telemetry.bind({"job_id": 1}):
        assert complete({}) == response
    assert capture()[-1]["event"] == "extract.model_finished"


def test_disabled_capture_does_not_write_a_store(client, data_dir, monkeypatch):
    monkeypatch.delenv("DEMO_TELEMETRY", raising=False)
    assert telemetry.enabled() is False
    assert client.get("/api/documents").status_code == 200
    assert client.post("/api/telemetry/browser", json={"kind": "error", "page": "/chat", "message": "test"}).status_code == 204
    assert not (data_dir / "telemetry").exists()


def test_an_unwritable_capture_directory_does_not_break_chat(client, capture, data_dir, monkeypatch):
    (data_dir / "telemetry").write_text("Blocks directory creation")
    monkeypatch.setattr("classeur.app.answer", partial(answer, llm=StubLLM([reply("Still working.")])))
    response = client.post("/api/chat", json={"question": "q", "model": "deepseek"})
    assert response.status_code == 200 and json.loads(response.text)["text"] == "Still working."


def test_public_page_visits_are_counted_by_page_and_source_without_the_visitor(anon, client, capture, monkeypatch,
                                                                              tmp_path):
    dist = tmp_path / "dist"
    (dist / "demo").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")
    (dist / "landing.html").write_text("<!doctype html><h1>Landing</h1>")
    (dist / "demo" / "index.html").write_text("<!doctype html><h1>Demo</h1>")
    monkeypatch.setenv("WEB_DIST", str(dist))
    anon.get("/?utm_source=linkedin&utm_medium=email&utm_campaign=feedback-fr&utm_content=first&utm_term=" + "x" * 60
             + "&lang=fr", headers={"referer": "https://www.linkedin.com/feed/?ana=1"})
    anon.get("/demo", headers={"referer": "http://localhost/", "user-agent": "Googlebot/2.1"})
    anon.get("/documents/3")  # an app screen is not a public page
    client.get("/")  # a member gets the app, not the landing
    views = [e for e in capture() if e["event"] == "page.viewed"]
    assert [(v["page"], v["lang"], v.get("referrer"), v.get("utm_source"), v["bot"]) for v in views] == [
        ("/", "fr", "www.linkedin.com", "linkedin", False), ("/demo", "en", None, None, True)]
    assert {key: views[0][key] for key in ("utm_medium", "utm_campaign", "utm_content", "utm_term")} == {
        "utm_medium": "email", "utm_campaign": "feedback-fr", "utm_content": "first", "utm_term": "x" * 50}
    assert views[1]["utm_medium"] is None
    assert "ana=1" not in json.dumps(views)


def test_a_sign_up_is_counted_with_its_outcome_and_not_the_address(anon, capture, monkeypatch):
    from classeur import emails
    monkeypatch.setenv("ALLOW_SIGNUPS", "on")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setattr(emails, "deliver", lambda *a, **k: "sent")
    monkeypatch.setattr(emails, "can_send", lambda to, kind: True)
    for _ in range(2):
        assert anon.post("/api/signup", json={"email": "ana@hotel.example"}).status_code == 204
    asked = [e for e in capture() if e["event"] == "access.requested"]
    assert [e["result"] for e in asked] == ["added", "known"]
    assert "ana@hotel.example" not in json.dumps(asked)


def test_an_opened_citation_keeps_the_document_and_where_and_nothing_else(anon, client, capture):
    body = {"kind": "citation_opened", "page": "/chat", "conversation_id": str(uuid4()),
            "details": {"document_id": 12, "where": "card", "text": "the answer's words"}}
    assert client.post("/api/telemetry/browser", json=body).status_code == 204
    opened = next(e for e in capture() if e["event"] == "browser.citation_opened")
    assert opened["level"] == "info" and opened["details"] == {"document_id": 12, "where": "card"}
    assert anon.post("/api/telemetry/browser", json=body).status_code == 401  # signed-in people only
