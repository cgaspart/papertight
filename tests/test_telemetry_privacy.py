import json
import sqlite3
from contextlib import closing

import pytest

from classeur import telemetry, telemetry_store


@pytest.fixture(autouse=True)
def _on(data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.delenv("TELEMETRY_FULL_TEAMS", raising=False)


def test_other_teams_keep_plain_fields_only():
    entry = {"time": "t", "event": "chat.started", "level": "info", "team_id": 5, "user_id": 9,
             "question": "When can I leave my lease?", "history": [{"role": "user", "content": "x"}],
             "filename": "Divorce.pdf", "message": "bad value 'ACME'", "reason": "field 'x' invalid: secret",
             "email": "a@b.c", "model": "qwen", "elapsed_ms": 812, "status": 200, "route": "/api/chat",
             "page": "/chat?q=when+can+I+leave", "path": "/documents/12?x=1",
             "error_type": "ValueError", "stack": "  File \"classeur/app.py\", line 9"}
    assert telemetry.plain(entry) == {
        "time": "t", "event": "chat.started", "level": "info", "team_id": 5, "user_id": 9,
        "model": "qwen", "elapsed_ms": 812, "status": 200, "route": "/api/chat",
        "page": "/chat", "path": "/documents/12", "error_type": "ValueError",
        "stack": "  File \"classeur/app.py\", line 9"}


def test_full_teams_reads_the_env(monkeypatch):
    assert telemetry.full_teams() == set()
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "")
    assert telemetry.full_teams() == set()
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1, 4 7")
    assert telemetry.full_teams() == {1, 4, 7}


def _questions():
    return {e.get("team_id"): e.get("question") for e in telemetry_store.history()}


def test_owner_team_and_anonymous_events_keep_everything(monkeypatch):
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")
    telemetry.record("chat.started", team_id=1, question="mine")
    telemetry.record("chat.started", team_id=5, question="theirs")
    telemetry.record("chat.started", question="anonymous")
    assert _questions() == {1: "mine", 5: None, None: "anonymous"}


def test_scrub_existing_rewrites_old_rows_once(monkeypatch):
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1,5")  # write both rows with content
    telemetry.record("chat.started", team_id=5, question="theirs")
    telemetry.record("chat.started", team_id=1, question="mine")
    assert telemetry_store.scrub_existing({1}) == 1
    assert _questions() == {5: None, 1: "mine"}
    with closing(sqlite3.connect(telemetry_store.database_path())) as db:
        assert "theirs" not in json.dumps(db.execute("select payload from events").fetchall())
    assert telemetry_store.scrub_existing({1}) == 0


def test_admin_jobs_view_hides_other_teams_filenames(owner_client, admin, monkeypatch):
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")
    team2 = admin.execute("insert into teams (name) values ('T2') returning id").fetchone()["id"]
    d1 = admin.execute("insert into documents (sha256, filename, team_id) values ('a', 'Mine.pdf', 1) returning id").fetchone()["id"]
    d2 = admin.execute("insert into documents (sha256, filename, team_id) values ('b', 'Divorce.pdf', %s) returning id", [team2]).fetchone()["id"]
    admin.execute("insert into jobs (document_id, team_id, stage, status, attempts, error) values (%s, 1, 'extract', 'failed', 1, 'mine broke')", [d1])
    admin.execute("insert into jobs (document_id, team_id, stage, status, attempts, error) values (%s, %s, 'extract', 'failed', 1, 'secret ACME')", [d2, team2])
    page = owner_client.get("/admin/telemetry", params={"tab": "jobs"}).text
    assert "Mine.pdf" in page and "mine broke" in page
    assert f"document #{d2}" in page and "error (hidden)" in page
    assert "Divorce" not in page and "ACME" not in page
    assert f"document #{d2}" not in owner_client.get("/admin/telemetry", params={"tab": "jobs", "q": "Divorce"}).text
    assert f"document #{d2}" not in owner_client.get("/admin/telemetry", params={"tab": "jobs", "q": "ACME"}).text


def test_access_log_drops_the_query_string():
    import logging

    from classeur.app import _NoQuery
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", "/api/archive?q=divorce", "1.1", 200), None)
    _NoQuery().filter(record)
    assert "divorce" not in record.getMessage() and "/api/archive " in record.getMessage()


def test_plain_keeps_every_indexed_id_and_status_labels():
    entry = {"event": "e", "related_request_id": "r", "turn_id": "t", "ending": "transport", "tool": "search"}
    assert telemetry.plain(entry) == entry


def _scrubbed() -> bool:
    with closing(sqlite3.connect(telemetry_store.database_path())) as db:
        return bool(db.execute("select 1 from meta where key = 'scrubbed_v1'").fetchone())


def test_scrub_leaves_an_odd_payload_as_it_is_and_finishes(monkeypatch):
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1,5")
    for _ in range(3):
        telemetry.record("chat.started", team_id=5, question="theirs")
    with closing(sqlite3.connect(telemetry_store.database_path())) as db, db:
        db.execute("update events set payload = '{broken' where id = 1")
        db.execute("update events set payload = '[1, 2]' where id = 2")
    assert telemetry_store.scrub_existing({1}) == 1
    with closing(sqlite3.connect(telemetry_store.database_path())) as db:
        payloads = [p for p, in db.execute("select payload from events order by id")]
    assert payloads[:2] == ["{broken", "[1, 2]"] and "theirs" not in payloads[2]
    assert _scrubbed()


def test_scrub_keeps_each_finished_batch_when_it_stops_halfway(monkeypatch):
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1,5")
    for _ in range(600):
        telemetry.record("chat.started", team_id=5, question="theirs")
    real, calls = telemetry.plain, []

    def dies_in_the_second_batch(entry):
        calls.append(1)
        if len(calls) > 500:
            raise RuntimeError("stopped")
        return real(entry)

    monkeypatch.setattr(telemetry, "plain", dies_in_the_second_batch)
    with pytest.raises(RuntimeError):
        telemetry_store.scrub_existing({1})
    with closing(sqlite3.connect(telemetry_store.database_path())) as db:
        left = db.execute("select count(*) from events where payload like '%theirs%'").fetchone()[0]
    assert left == 100 and not _scrubbed()  # the first 500 stay rewritten; the marker waits for a whole pass
    monkeypatch.setattr(telemetry, "plain", real)
    assert telemetry_store.scrub_existing({1}) == 100 and _scrubbed()


def test_the_app_serves_while_the_scrub_runs_and_survives_its_error(monkeypatch, capfd):
    import threading
    import time

    from fastapi.testclient import TestClient

    from classeur.app import app
    release, finished = threading.Event(), threading.Event()

    def slow_and_broken(full):
        release.wait(3)
        finished.set()
        raise AttributeError("'list' object has no attribute 'get'")

    monkeypatch.setattr(telemetry_store, "scrub_existing", slow_and_broken)
    with TestClient(app, base_url="http://localhost") as client:
        assert not finished.is_set()  # started without waiting for it
        release.set()
        assert finished.wait(2)
        time.sleep(0.2)
        assert client.get("/api/session").status_code == 401  # still answering (signed out)
    assert "telemetry scrub failed: AttributeError" in capfd.readouterr().out
