import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest

from classeur import telemetry, telemetry_store

MACHINE_TOKEN = "rehearsal-agent-token-01234567890-example"
QUERY_PATH = "/api/admin/telemetry/query"
QUERY = f"https://localhost{QUERY_PATH}"


@pytest.fixture
def captured(data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1,2")
    request_id = str(uuid4())
    telemetry.record("chat.started", request_id=request_id, team_id=2, user_id=7,
                     question="Can you read <script>alert(1)</script> in the Q4 notes?", model="deepseek-1017")
    telemetry.record("chat.step", request_id=request_id, team_id=2, user_id=7,
                     tool="search", result="Q4 notes had 3 payments.")
    telemetry.record("chat.error", request_id=request_id, team_id=2, user_id=7, level="error",
                     text="Provider returned 429", ending="transport", seconds=1.4, cost=0.012)
    telemetry.record("browser.chat_error", related_request_id=request_id, team_id=2, level="error",
                     message="Chat stream stopped")
    telemetry.record("job.error", team_id=1, document_id=44, job_id=12, level="error",
                     message="Could not read the scan", stack="process_ocr_job")
    return request_id


def test_dashboard_requires_an_admin_session_and_escapes_chat_content(anon, client, owner_client, captured):
    for visitor in (anon, client):
        response = visitor.get("/admin/telemetry")
        assert response.status_code == 404 and "Q4 notes" not in response.text

    response = owner_client.get("/admin/telemetry", params={"tab": "chats"})
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    assert "Telemetry" in response.text and "Q4 notes" in response.text
    assert "<script>alert(1)</script>" not in response.text
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]

    trace = owner_client.get("/admin/telemetry", params={"request_id": captured})
    assert trace.status_code == 200
    assert "Provider returned 429" in trace.text and "Chat stream stopped" in trace.text
    assert "Q4 notes had 3 payments." in trace.text
    assert "Could not read the scan" not in trace.text


def test_agent_queries_use_a_separate_credential_and_paginate(anon, owner_client, captured, monkeypatch):
    header = {"Authorization": f"Bearer {MACHINE_TOKEN}"}
    monkeypatch.delenv("DEMO_TELEMETRY_TOKEN", raising=False)
    assert anon.post(QUERY, json={}, headers=header).status_code == 404
    monkeypatch.setenv("DEMO_TELEMETRY_TOKEN", MACHINE_TOKEN)
    assert anon.post(QUERY, json={}).status_code == 404
    assert owner_client.post(QUERY, json={}).status_code == 404
    assert anon.get("/admin/telemetry", headers=header).status_code == 404
    assert anon.get("/api/documents", headers=header).status_code == 401

    first = anon.post(QUERY, json={"request_id": captured, "team_id": 2, "limit": 2}, headers=header)
    assert first.status_code == 200 and first.headers["cache-control"] == "private, no-store"
    page = first.json()
    assert [item["event"] for item in page["events"]] == ["browser.chat_error", "chat.error"]
    assert page["summary"]["events"] == 4
    after = anon.post(QUERY, json={"request_id": captured, "team_id": 2, "limit": 2,
                                   "before_id": page["next_before_id"]}, headers=header).json()
    assert [item["event"] for item in after["events"]] == ["chat.step", "chat.started"]
    assert after["next_before_id"] is None
    find = anon.post(QUERY, json={"text": "Q4 notes", "event": "chat.step"}, headers=header).json()
    assert [item["result"] for item in find["events"]] == ["Q4 notes had 3 payments."]
    assert anon.post(QUERY, json={"limit": 10000}, headers=header).status_code == 422


def test_remote_agent_queries_require_https(anon, captured, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY_TOKEN", MACHINE_TOKEN)
    monkeypatch.setenv("PUBLIC_HOSTS", "demo.example.com")
    headers = {"Authorization": f"Bearer {MACHINE_TOKEN}"}
    assert anon.post(f"http://demo.example.com{QUERY_PATH}", json={}, headers=headers).status_code == 404
    assert anon.post(f"http://localhost{QUERY_PATH}", json={}, headers=headers).status_code == 404
    assert anon.post(f"https://demo.example.com{QUERY_PATH}", json={}, headers=headers).status_code == 200


def test_authenticated_chat_is_captured_before_guest_output_is_filtered(client2, anon, data_dir, monkeypatch):
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1,2")
    async def answer(*args, **kwargs):
        yield {"type": "error", "text": "Upstream capacity exhausted", "ending": "transport", "cost": 0.01}

    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("DEMO_TELEMETRY_TOKEN", MACHINE_TOKEN)
    monkeypatch.setattr("classeur.app.answer", answer)
    conversation_id = str(uuid4())
    response = client2.post("/api/chat", json={"question": "Read the Q4 notes", "conversation_id": conversation_id})
    assert response.status_code == 200 and "Upstream capacity exhausted" not in response.text

    auth = {"Authorization": f"Bearer {MACHINE_TOKEN}"}
    page = anon.post(QUERY, json={"request_id": response.headers["x-request-id"]}, headers=auth).json()
    assert [item["event"] for item in page["events"]] == ["http.request", "chat.error", "chat.started"]
    assert {item["team_id"] for item in page["events"]} == {2}
    assert {item["conversation_id"] for item in page["events"]} == {conversation_id}
    assert page["events"][1]["text"] == "Upstream capacity exhausted"


def test_browser_intake_uses_the_authenticated_team_and_accepts_visitor_errors(client2, owner_client, anon, data_dir,
                                                                               monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1,2")
    monkeypatch.setenv("DEMO_TELEMETRY_TOKEN", MACHINE_TOKEN)
    path = "/api/telemetry/browser"
    auth = {"Authorization": f"Bearer {MACHINE_TOKEN}"}

    # Signed-out visitors can report client-side errors on public pages (landing, sign-in, invite) without a session,
    # while signed-in-only kinds still require authentication.
    assert anon.post(path, json={"kind": "error", "page": "/", "message": "Landing crash",
                                 "conversation_id": str(uuid4())}).status_code == 204
    assert anon.post(path, json={"kind": "unhandled_rejection", "page": "/sign-in",
                                 "message": "Promise failed"}).status_code == 204
    assert anon.post(path, json={"kind": "render_error", "page": "/", "message": "Render boom"}).status_code == 204
    assert anon.post(path, json={"kind": "api_error", "page": "/", "message": "HTTP 502",
                                 "details": {"method": "POST", "path": "/api/signup", "status": 502}}).status_code == 204
    for restricted in ("chat_feedback", "chat_error", "preview_chat_started"):
        refused = anon.post(path, json={"kind": restricted, "page": "/chat", "message": "Nope"})
        assert (refused.status_code, refused.json()) == (401, {"detail": "Not signed in"}), restricted

    # Signed-in users get their team_id attributed and cannot spoof another team.
    body = {"kind": "error", "page": "/chat", "message": "Rehearsal browser error"}
    assert client2.post(path, json=body | {"team_id": 1}).status_code == 422
    assert client2.post(path, json=body).status_code == 204

    page = anon.post(QUERY, json={"event": "browser.error"}, headers=auth).json()
    assert len(page["events"]) == 2
    by_msg = {e["message"]: e for e in page["events"]}
    assert by_msg["Rehearsal browser error"]["team_id"] == 2
    assert "team_id" not in by_msg["Landing crash"] and "conversation_id" not in by_msg["Landing crash"]
    assert by_msg["Landing crash"]["page"] == "/"
    issues = owner_client.get("/admin/telemetry", params={"tab": "issues"}).text
    assert "Landing crash" in issues and "Visitor" in issues


def test_anonymous_browser_errors_stop_at_the_hourly_cap(client, anon, data_dir, monkeypatch):
    from collections import deque
    from classeur import web_telemetry

    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")  # the signed-in report keeps its message
    monkeypatch.setattr(web_telemetry, "ANON_BROWSER_PER_HOUR", 2)
    monkeypatch.setattr(web_telemetry, "_anon_times", deque())
    monkeypatch.setattr(web_telemetry, "_anon_warned_until", 0.0)

    for n in range(4):
        assert anon.post("/api/telemetry/browser", json={
            "kind": "error", "page": "/", "message": f"anon-{n}",
        }).status_code == 204
    # Signed-in reports are unaffected by the anonymous cap.
    assert client.post("/api/telemetry/browser", json={
        "kind": "error", "page": "/chat", "message": "signed-in-ok",
    }).status_code == 204

    events = list(telemetry_store.history())
    errors = [e["message"] for e in events if e["event"] == "browser.error"]
    assert errors == ["anon-0", "anon-1", "signed-in-ok"]
    warnings = [e for e in events if e["event"] == "telemetry.browser_rate_limited"]
    assert len(warnings) == 1 and warnings[0]["cap_per_hour"] == 2


def test_unexpected_browser_details_cannot_break_the_dashboard(client, owner_client, data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    event = {"kind": "preview_chat_started", "page": "/chat", "details": {"question": 123}}
    assert client.post("/api/telemetry/browser", json=event).status_code == 204
    assert owner_client.get("/admin/telemetry", params={"team_id": 0, "period": "7d"}).status_code == 200


def test_built_frontend_reports_errors_even_without_preview_client(anon, tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("WEB_DIST", str(tmp_path))
    (tmp_path / "index.html").write_text("<!doctype html><html><head></head><body></body></html>")
    assert 'src="/telemetry-browser.js?v=' in anon.get("/chat").text
    assert "unhandledrejection" in anon.get("/telemetry-browser.js").text
    monkeypatch.setenv("DEMO_TELEMETRY", "off")
    assert "/telemetry-browser.js" not in anon.get("/chat").text


def test_expired_events_are_removed_even_when_capture_is_paused(data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    old = telemetry_store.stamp(telemetry_store.now() - timedelta(days=31))
    telemetry.record("example.expired", time=old)
    telemetry.record("example.recent")
    monkeypatch.setenv("DEMO_TELEMETRY", "off")
    telemetry_store.prune_expired()
    with sqlite3.connect(telemetry_store.database_path()) as db:
        assert db.execute("select event from events").fetchall() == [("example.recent",)]


def test_writers_share_a_fresh_store(data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    barrier = threading.Barrier(6)

    def write(worker):
        barrier.wait()
        for event in range(8):
            telemetry.record("example.event", worker=worker, ordinal=event)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(write, range(6)))
    assert {(event["worker"], event["ordinal"]) for event in telemetry_store.history()} == {
        (worker, event) for worker in range(6) for event in range(8)
    }


def test_async_capture_runs_outside_the_app_event_loop(data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    main_thread = threading.get_ident()
    storage = telemetry_store.append

    def write(event):
        assert threading.get_ident() != main_thread
        storage(event)

    monkeypatch.setattr(telemetry_store, "append", write)
    asyncio.run(telemetry.record_async("example.async"))
    assert [event["event"] for event in telemetry_store.history()] == ["example.async"]


def test_secrets_are_redacted_before_external_access(anon, data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("DEMO_TELEMETRY_TOKEN", MACHINE_TOKEN)
    telemetry.record("browser.error", level="error",
                     message=f"Cookie: version=1; classeur_session=private-session; message sent using {MACHINE_TOKEN}",
                     stack="at /invite/private-invite-identifier")
    page = anon.post(QUERY, json={"event": "browser.error"}, headers={"Authorization": f"Bearer {MACHINE_TOKEN}"})
    assert page.status_code == 200 and "[redacted]" in page.text
    for value in ("private-session", "private-invite-identifier", MACHINE_TOKEN):
        assert value not in page.text


def test_telemetry_is_off_by_default_and_exposed_to_admins_in_session(client, owner_client, monkeypatch):
    monkeypatch.delenv("DEMO_TELEMETRY", raising=False)
    assert telemetry.enabled() is False
    assert owner_client.get("/api/session").json()["telemetry_enabled"] is False
    assert "telemetry_enabled" not in client.get("/api/session").json()
    assert "Capture paused" in owner_client.get("/admin/telemetry").text

    for on in ("on", "true", "1", "YES"):
        monkeypatch.setenv("DEMO_TELEMETRY", on)
        assert telemetry.enabled() is True
    assert owner_client.get("/api/session").json()["telemetry_enabled"] is True
    assert "Recording" in owner_client.get("/admin/telemetry").text


def test_job_crashed_counts_in_job_errors(owner_client, data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    telemetry.record("job.crashed", team_id=1, document_id=5, job_id=9, level="error", message="Worker died")
    page = telemetry_store.page({}, limit=10)
    assert page["summary"]["job_errors"] == 1


def test_dashboard_trace_is_chronological_and_filters_search_and_export_work(anon, client, owner_client, captured):
    telemetry.record("browser.chat_feedback", related_request_id=captured, team_id=2, level="warning",
                     message="Missed the October invoice")
    overview = owner_client.get("/admin/telemetry", params={"tab": "chats", "q": "Q4 notes", "refresh": 10})
    assert overview.status_code == 200
    assert '<meta http-equiv="refresh" content="10">' in overview.text
    assert "Flagged" in overview.text and "1 tool" in overview.text and "1.4s" in overview.text
    assert "Job queue" in overview.text and "Store &amp; docs" in overview.text

    trace = owner_client.get("/admin/telemetry", params={"request_id": captured})
    assert trace.status_code == 200 and "Chronological" in trace.text
    assert trace.text.index("Q4 notes") < trace.text.index("Q4 notes had 3 payments.") < trace.text.index("Provider returned 429")
    assert "Missed the October invoice" in trace.text

    for visitor in (anon, client):
        assert visitor.get("/admin/telemetry/export").status_code == 404
    exported = owner_client.get("/admin/telemetry/export", params={"request_id": captured})
    assert exported.status_code == 200 and exported.headers["cache-control"] == "private, no-store"
    assert exported.headers["content-disposition"] == 'attachment; filename="papertight-telemetry.jsonl"'
    lines = [line for line in exported.text.splitlines() if line.strip()]
    assert len(lines) == 5 and "chat.started" in lines[0]


def test_new_browser_event_kinds_are_validated_and_filtered(client, data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")
    req_id = str(uuid4())
    assert client.post("/api/telemetry/browser", json={
        "kind": "api_error", "page": "/documents", "message": "HTTP 502",
        "details": {"method": "POST", "path": "/api/documents", "status": 502, "secret_body": "nope"},
    }).status_code == 204
    assert client.post("/api/telemetry/browser", json={
        "kind": "render_error", "page": "/chat", "message": "TypeError", "stack": "in Chat",
    }).status_code == 204
    assert client.post("/api/telemetry/browser", json={
        "kind": "chat_feedback", "page": "/chat", "message": "Wrong total", "related_request_id": req_id,
    }).status_code == 204
    events = {e["event"]: e for e in telemetry_store.history()}
    assert events["browser.api_error"]["details"] == {"method": "POST", "path": "/api/documents", "status": 502}
    assert events["browser.render_error"]["level"] == "error"
    assert events["browser.chat_feedback"]["level"] == "warning" and events["browser.chat_feedback"]["related_request_id"] == req_id


def test_unified_admin_gpu_jobs_requests_logs_and_cost_views(anon, client, owner_client, admin, data_dir, monkeypatch):
    from classeur.gpu.session import save_session
    from tests.test_gpu_session import vast_session

    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")
    for visitor in (anon, client):
        assert visitor.get("/admin", follow_redirects=False).status_code == 404
        assert visitor.get("/admin/telemetry/gpu-live.js").status_code == 404
    redir = owner_client.get("/admin", follow_redirects=False)
    assert redir.status_code == 303 and redir.headers["location"] == "/admin/telemetry"
    assert "EventSource" in owner_client.get("/admin/telemetry/gpu-live.js").text

    # Seed an active GPU rental, a historical OCR run, a queued job, a failed job, and model/request telemetry.
    save_session(vast_session(created_at=1000.0, gpu="RTX-4090", price_per_hr=0.40))
    doc_id = admin.execute("insert into documents (sha256, filename, status) values ('j1', 'scan.pdf', 'ocr') returning id").fetchone()["id"]
    admin.execute("insert into jobs (document_id, stage, status, attempts) values (%s, 'ocr', 'queued', 0)", [doc_id])
    admin.execute("insert into jobs (document_id, stage, status, attempts, error) values (%s, 'extract', 'failed', 3, 'Rate limit')", [doc_id])
    admin.execute(
        "insert into ocr_runs (engine, gpu, provider, price_per_hr, pages, seconds, cold_start_s) "
        "values ('paddleocr-vl', 'RTX-3090', 'vast', 0.30, 12, 60.0, 30.0)"
    )
    telemetry.record("chat.model_finished", team_id=1, model="deepseek", cost=0.0125, tokens={"prompt": 100, "completion": 50})
    telemetry.record("extract.model_finished", team_id=1, model="qwen", cost=0.0075, tokens={"prompt": 200, "completion": 80})
    telemetry.record("http.request", team_id=1, method="GET", route="/api/documents", status=200, completed=True, elapsed_ms=14)

    gpu_page = owner_client.get("/admin/telemetry", params={"tab": "gpu"})
    assert gpu_page.status_code == 200
    assert "RTX-4090" in gpu_page.text and "RTX-3090" in gpu_page.text and "/admin/telemetry/gpu-live.js" in gpu_page.text
    assert "Total cost" in gpu_page.text and "Chat $0.0125" in gpu_page.text and "Extract $0.0075" in gpu_page.text

    jobs_page = owner_client.get("/admin/telemetry", params={"tab": "jobs"})
    assert jobs_page.status_code == 200
    assert "Current jobs" in jobs_page.text and "Past jobs" in jobs_page.text
    assert "scan.pdf" in jobs_page.text and "Rate limit" in jobs_page.text

    req_page = owner_client.get("/admin/telemetry", params={"tab": "requests"})
    assert req_page.status_code == 200 and "/api/documents" in req_page.text and "14 ms" in req_page.text

    logs_page = owner_client.get("/admin/telemetry", params={"tab": "logs"})
    assert logs_page.status_code == 200 and "chat.model_finished" in logs_page.text
    assert owner_client.get("/admin/telemetry", params={"tab": "events"}).status_code == 200


def test_the_storage_budget_rejects_a_large_write_without_blocking_smaller_ones(data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setattr(telemetry_store, "MAX_DATABASE_BYTES", 96 * 1024)
    telemetry.record("example.too_large", text="a" * 128 * 1024)
    telemetry.record("example.recovered")
    assert [event["event"] for event in telemetry_store.history()] == ["example.recovered"]
