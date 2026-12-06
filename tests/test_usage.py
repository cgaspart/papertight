"""The caps of each 30-day period: documents over them are kept and read later, questions over them are refused."""
from datetime import timedelta

import pytest

from classeur import billing, usage


@pytest.fixture
def capped(monkeypatch):
    """Billing on, and a Free plan small enough to fill in a test."""
    monkeypatch.setenv("BILLING_ENABLED", "on")
    plans = {k: dict(v) for k, v in billing.PLANS.items()}
    plans["free"].update(documents_per_month=2, questions_per_month=1)
    plans["pro"].update(documents_per_month=3, archive_free=2)
    monkeypatch.setattr(billing, "PLANS", plans)


def drop(client, *names):
    files = [("files", (n, f"Invoice {n} total 12.00 EUR".encode(), "text/plain")) for n in names]
    return client.post("/api/documents", files=files)


def status(admin, name):
    return admin.execute("select status from documents where filename = %s", [name]).fetchone()["status"]


def test_nothing_is_capped_while_billing_is_off(client, admin, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "off")
    drop(client, *(f"{n}.txt" for n in range(35)))
    assert admin.execute("select count(*) as n from documents where status = 'held'").fetchone()["n"] == 0
    assert client.get("/api/usage").json()["documents"] == {"used": 35, "limit": None}


def test_over_the_cap_a_document_is_kept_and_read_next_month(client, admin, capped):
    drop(client, "a.txt", "b.txt", "c.txt")
    assert [status(admin, n) for n in ("a.txt", "b.txt")] == ["queued", "queued"] and status(admin, "c.txt") == "held"
    held = admin.execute("select id from documents where filename = 'c.txt'").fetchone()["id"]
    assert admin.execute("select count(*) as n from jobs where document_id = %s", [held]).fetchone()["n"] == 0
    listed = {d["filename"]: d["stage"] for d in client.get("/api/documents").json()["documents"]}
    assert listed["c.txt"] == "held"
    use = client.get("/api/usage").json()
    assert use["documents"] == {"used": 2, "limit": 2} and use["held"] == 1
    # Dropping a counted file again counts nothing.
    drop(client, "a.txt")
    assert client.get("/api/usage").json()["documents"]["used"] == 2

    assert usage.release_held(admin) == 0  # still this period
    admin.execute("update documents set counted_at = counted_at - interval '32 days' where counted_at is not null")
    assert usage.release_held(admin) == 1 and status(admin, "c.txt") == "queued"
    assert admin.execute("select count(*) as n from jobs where document_id = %s", [held]).fetchone()["n"] == 1
    assert client.get("/api/usage").json()["documents"]["used"] == 1


def test_an_upgrade_reads_the_held_ones_and_the_archive_is_free(client, admin, capped):
    drop(client, "a.txt", "b.txt", "c.txt", "d.txt", "e.txt")
    assert client.get("/api/usage").json()["held"] == 3
    admin.execute("update teams set plan_override = 'pro' where id = 1")
    # Pro: the first 2 documents ever don't count, then 3 a month: all three held ones fit.
    assert usage.release_held(admin) == 3
    use = client.get("/api/usage").json()
    assert use["plan"] == "pro" and use["documents"] == {"used": 3, "limit": 3} and use["held"] == 0


def test_older_held_documents_go_first(client, admin, capped):
    drop(client, "a.txt", "b.txt", "c.txt")
    admin.execute("update documents set counted_at = counted_at - interval '32 days' where counted_at is not null")
    drop(client, "d.txt")  # room this month, but c waits longer
    assert status(admin, "d.txt") == "held"
    usage.release_held(admin)
    assert (status(admin, "c.txt"), status(admin, "d.txt")) == ("queued", "queued")


def test_files_found_inside_a_file_ride_along(conn, admin, capped, data_dir):
    from classeur.store import add_file
    parent, _ = add_file(conn, b"one", "a.txt")
    add_file(conn, b"two", "b.txt")
    child, _ = add_file(conn, b"three", "inside.txt", parent)
    assert status(admin, "inside.txt") == "queued"


def test_the_period_runs_30_days_from_the_accounts_creation(client, admin, capped):
    """Made 45 days ago: the second period started 15 days ago and ends in 15 days. What came before it is not counted."""
    admin.execute("update teams set created_at = now() - interval '45 days' where id = 1")
    drop(client, "a.txt", "b.txt")
    admin.execute("update documents set counted_at = now() - interval '20 days' where filename = 'a.txt'")
    admin.execute("insert into questions (team_id, asked_at) values (1, now() - interval '16 days'), (1, now() - interval '14 days')")
    use = client.get("/api/usage").json()
    assert use["documents"]["used"] == 1 and use["questions"]["used"] == 1
    starts = admin.execute("select created_at + interval '60 days' as t from teams where id = 1").fetchone()["t"]
    assert use["resets_at"] == starts.isoformat()


def test_a_subscribers_period_runs_from_the_subscriptions_start(client, admin, capped):
    admin.execute("update teams set created_at = now() - interval '45 days' where id = 1")
    drop(client, "a.txt", "b.txt", "c.txt")
    assert client.get("/api/usage").json()["held"] == 1
    admin.execute("""insert into team_billing (team_id, plan, interval, status, started_at)
                     values (1, 'essential', 'year', 'active', now())""")
    # Subscribing starts a fresh period: what was read before it does not count, the held one goes now.
    assert usage.release_held(admin) == 1
    use = client.get("/api/usage").json()
    assert use["plan"] == "essential" and use["held"] == 0
    starts = admin.execute("select started_at from team_billing where team_id = 1").fetchone()["started_at"]
    assert use["resets_at"] == (starts + timedelta(days=30)).isoformat()
    # Without a start date (a row from before it was kept), the account's creation is the anchor.
    admin.execute("update team_billing set started_at = null where team_id = 1")
    created = admin.execute("select created_at from teams where id = 1").fetchone()["created_at"]
    assert client.get("/api/usage").json()["resets_at"] == (created + timedelta(days=60)).isoformat()


def test_the_months_questions_then_a_402_with_a_sentence(client, admin, capped):
    assert usage.ask(admin, 1) is True
    refused = client.post("/api/chat", json={"question": "What did I spend?", "history": []})
    assert refused.status_code == 402 and refused.json()["detail"] == "Your questions are used up for now."
    assert client.get("/api/usage").json()["questions"] == {"used": 1, "limit": 1}
