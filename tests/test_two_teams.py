"""A second team on every endpoint: it gets 404 or an empty list for anything of the first team's, and what it does
changes nothing there. Team 1 is Camille (client, conn); team 2 is Sam (client2, conn2)."""
from datetime import date

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from classeur import billing, oauth
from classeur.accounts import hash_password
from classeur.corrections import (CorrectionError, NotFoundError, apply_proposal, dismiss_proposal, propose_correct_record,
                                  undo_correction)
from classeur.db import current_team
from classeur.identity import load_me, save_me
from classeur.resolve import resolve_all
from classeur.store import add_file
from tests.helpers import ME, extracted, invoice_answer
from tests.test_oauth import fresh_limits  # noqa: F401 (autouse)
from tests.test_oauth_routes import connect_app, start
from tests.test_signin import MACHINE, OPEN, WEBHOOK, api_routes

LUMEN = {"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}}
US = {"name": "Atelier Exemple SARL"}
# Every route that reads or writes a team's rows, each with a test below. A new /api route must be added here, with
# its own test of the second team.
TEAM_ROUTES = {
    ("GET", "/api/session"), ("POST", "/api/session/first-visit"), ("GET", "/api/usage"),
    ("GET", "/api/archive"), ("GET", "/api/documents"), ("POST", "/api/documents"), ("GET", "/api/documents/{doc_id}"),
    ("POST", "/api/documents/{doc_id}/retry"), ("DELETE", "/api/documents/{doc_id}"), ("GET", "/api/files/{doc_id}"),
    ("GET", "/api/identity"), ("PUT", "/api/identity"), ("GET", "/api/overview"),
    ("POST", "/api/missing/dismiss"), ("POST", "/api/missing/ended"), ("POST", "/api/coming/done"),
    ("GET", "/api/entities"), ("GET", "/api/entities/{entity_id}"), ("DELETE", "/api/entities/{entity_id}"),
    ("GET", "/api/records/{invoice_id}/payments"), ("GET", "/api/records/{invoice_id}/payment-candidates"),
    ("POST", "/api/records/{invoice_id}/payments"), ("DELETE", "/api/records/{invoice_id}/payments/{confirmation_id}"),
    ("POST", "/api/payments/suggestions/dismiss"),
    ("POST", "/api/chat"),
    ("GET", "/api/corrections"), ("POST", "/api/corrections/proposals/{proposal_id}/apply"),
    ("POST", "/api/corrections/proposals/{proposal_id}/dismiss"), ("POST", "/api/corrections/{correction_id}/undo"),
    ("POST", "/api/account/delete"), ("PUT", "/api/account/weekly-email"),
    ("POST", "/api/billing/checkout"), ("POST", "/api/billing/portal"), ("POST", "/api/billing/sync"),
    ("GET", "/api/oauth/requests/{req}"), ("POST", "/api/oauth/requests/{req}/approve"),
    ("POST", "/api/oauth/requests/{req}/deny"), ("GET", "/api/oauth/grants"),
    ("PATCH", "/api/oauth/grants/{grant_id}"), ("DELETE", "/api/oauth/grants/{grant_id}"),
    ("GET", "/api/exports"), ("GET", "/api/exports/{export_id}"), ("GET", "/api/exports/{export_id}/documents.zip"),
}


@pytest.fixture
def one(conn, data_dir):
    """Team 1's things: a file, an invoice read from it, who they are, a company, a proposal and a correction."""
    save_me(conn, ME)
    file, _ = add_file(conn, b"%PDF-1.4 team one's invoice", "one.pdf")
    invoice = extracted(conn, invoice_answer(LUMEN, US))
    resolve_all(conn)
    record = conn.execute("select id from records where document_id = %s", [invoice]).fetchone()["id"]
    applied = propose_correct_record(conn, record_id=record, evidence="in dollars", currency="USD")
    correction = apply_proposal(conn, applied["id"])["correction_id"]
    pending = propose_correct_record(conn, record_id=record, evidence="in pounds", currency="GBP")
    lumen = conn.execute("select id from entities where name = 'Lumen Studio SAS'").fetchone()["id"]
    return {"file": file, "invoice": invoice, "record": record, "correction": correction, "pending": pending["id"],
            "applied": applied["id"], "lumen": lumen}


def snapshot(conn) -> dict:
    """Everything a team holds, to show that nothing moved."""
    tables = ("documents", "elements", "jobs", "entities", "records", "facts", "links", "corrections",
              "correction_proposals", "correction_conflicts", "translations")
    return {t: conn.execute(f"select to_jsonb(x) as row from {t} x order by 1").fetchall() for t in tables}


def test_every_api_route_is_either_open_or_has_its_second_team_test_here():
    assert set(api_routes()) == OPEN | TEAM_ROUTES | MACHINE | WEBHOOK


def test_payment_routes_require_an_invoice_in_the_callers_team(one, client, client2):
    path = f"/api/records/{one['record']}"
    assert client.get(path + "/payments").status_code == 200
    assert client2.get(path + "/payments").status_code == 404
    assert client2.get(path + "/payment-candidates").status_code == 404
    assert client2.post(path + "/payments", json={"bank_line_id": 1, "amount": "1.00"}).status_code == 404
    assert client2.delete(path + "/payments/1").status_code == 404


def test_a_dismissed_payment_suggestion_stays_in_the_callers_team(client, client2, conn, admin):
    assert client2.post("/api/payments/suggestions/dismiss", json={"key": "pay:team-two"}).status_code == 200
    assert conn.execute("select 1 from dismissals where fact_key = 'pay:team-two'").fetchone() is None
    rows = admin.execute("select team_id from dismissals where fact_key = 'pay:team-two'").fetchall()
    assert [r["team_id"] for r in rows] == [2]


def test_the_session_is_each_persons_own(client, client2):
    assert client.get("/api/session").json()["team"] == {"id": 1, "name": "Team 1"}
    mine = client2.get("/api/session").json()
    assert mine["team"] == {"id": 2, "name": "Team 2"} and mine["user"]["name"] == "Sam"
    client2.post("/api/session/first-visit")
    assert client2.get("/api/session").json()["user"]["first_visit_done"] is True
    assert client.get("/api/session").json()["user"]["first_visit_done"] is False
    assert client2.put("/api/account/weekly-email", json={"on": False}).json()["weekly_email"] is False
    assert client.get("/api/session").json()["weekly_email"] is True


def test_each_team_counts_its_own_month(one, client, client2, admin):
    admin.execute("insert into questions (team_id) values (1)")
    mine, theirs = client.get("/api/usage").json(), client2.get("/api/usage").json()
    assert mine["questions"]["used"] == 1 and theirs["questions"]["used"] == 0
    assert theirs["documents"]["used"] == 0 and theirs["held"] == 0


def test_the_lists_are_empty_for_the_second_team(one, client, client2):
    assert client.get("/api/documents").json()["total"] == 2  # team 1 does have things
    archive = client2.get("/api/archive").json()
    assert archive["total"] == 0 and not any(archive["folders"].values()) and archive["periods"] == []
    assert client2.get("/api/documents").json() == {
        "documents": [], "kinds": [], "types": [], "kind": None, "busy": False, "total": 0, "read": 0,
        "waiting_for_gpu": False, "waiting_for_llm": False}
    assert client2.get("/api/documents?kind=pdf").json()["documents"] == []
    assert client2.get("/api/entities").json() == {"entities": [], "kinds": [], "kind": None}
    assert client2.get("/api/entities?kind=company").json()["entities"] == []
    assert client2.get("/api/identity").json()["entities"] == []
    assert client2.get("/api/corrections").json() == {"conflicts": [], "entries": [], "from_email": []}


def test_home_adds_up_ones_own_team_only(one, client, client2, conn):
    extracted(conn, invoice_answer(US, LUMEN, gross=500, number="A-2", when=date.today().isoformat()))
    resolve_all(conn)
    mine = client.get("/api/overview").json()
    assert mine["totals"] == [{"currency": "EUR", "invoiced": 500.0, "paid": 0}] and len(mine["waiting"]) == 1
    theirs = client2.get("/api/overview").json()
    assert (theirs["totals"], theirs["waiting"], theirs["upcoming"], theirs["statements"]) == ([], [], [], False)
    assert all(m["invoiced"] == 0 for m in theirs["months"])


def test_another_teams_document_file_and_entity_are_404_like_ones_that_do_not_exist(one, client, client2, conn):
    for path in (f"/api/documents/{one['invoice']}", f"/api/documents/{one['file']}", f"/api/files/{one['file']}",
                 f"/api/entities/{one['lumen']}"):
        assert client.get(path).status_code == 200, path
        theirs, missing = client2.get(path), client2.get(path.rsplit("/", 1)[0] + "/999999")
        assert theirs.status_code == 404 and theirs.json() == missing.json() == {"detail": "Not Found"}, path
    conn.execute("update documents set status = 'failed', error = 'boom' where id = %s", [one["file"]])
    before = snapshot(conn)
    assert client2.post(f"/api/documents/{one['file']}/retry").status_code == 404
    for doc in (one["invoice"], one["file"]):
        theirs = client2.delete(f"/api/documents/{doc}")
        assert theirs.status_code == 404 and theirs.json() == client2.delete("/api/documents/999999").json()
    gone = client2.delete(f"/api/entities/{one['lumen']}")
    assert gone.status_code == 404 and gone.json() == client2.delete("/api/entities/999999").json() | {
        "detail": f"Entity {one['lumen']} does not exist."}
    assert snapshot(conn) == before


def test_the_same_file_uploaded_by_the_second_team_is_a_new_document_of_its_own(one, client, client2, conn, conn2):
    before = snapshot(conn)
    r = client2.post("/api/documents", files=[("files", ("copy.pdf", b"%PDF-1.4 team one's invoice", "application/pdf"))])
    [added] = r.json()["documents"]
    assert added["created"] is True and added["id"] != one["file"]  # not told that someone already has this file
    assert [d["filename"] for d in client2.get("/api/documents").json()["documents"]] == ["copy.pdf"]
    assert client2.get(f"/api/files/{added['id']}").content == b"%PDF-1.4 team one's invoice"
    assert conn2.execute("select count(*) as n from jobs").fetchone()["n"] == 1
    assert snapshot(conn) == before


def test_saving_who_i_am_changes_only_ones_own_team(one, client, client2, conn, conn2):
    before = snapshot(conn)
    r = client2.put("/api/identity", json={"entities": [{"name": "Sam Electric Ltd"}, {"name": "Sam Holding Ltd"}]})
    assert r.status_code == 200 and [e["name"] for e in load_me(conn2)] == ["Sam Electric Ltd", "Sam Holding Ltd"]
    assert snapshot(conn) == before and [e["name"] for e in load_me(conn)] == ["Atelier Exemple SARL"]
    # Saving the list without one of the own companies removes it, for that team only.
    r = client2.put("/api/identity", json={"entities": [{"name": "Sam Electric Ltd"}]})
    assert [e["name"] for e in r.json()["entities"]] == ["Sam Electric Ltd"] == [e["name"] for e in load_me(conn2)]
    assert snapshot(conn) == before
    # And team 1 leaving out its own company does not touch team 2's.
    client.put("/api/identity", json={"entities": []})
    assert load_me(conn) == [] and [e["name"] for e in load_me(conn2)] == ["Sam Electric Ltd"]


def test_the_chat_works_inside_the_askers_team(one, client, client2, monkeypatch):
    seen = []

    async def fake(question, *, model, history, conn, **kw):
        seen.append((current_team(conn), conn.execute("select count(*) as n from documents").fetchone()["n"],
                     conn.info.user))
        yield {"type": "answer", "text": "ok", "html": "ok", "cut": False, "seconds": 0.1}

    monkeypatch.setattr("classeur.app.answer", fake)
    for browser in (client, client2):
        assert browser.post("/api/chat", json={"question": "How many documents?"}).status_code == 200
    assert seen == [(1, 2, "classeur_app"), (2, 0, "classeur_app")]


def test_another_teams_excel_file_and_its_documents_are_404(one, client, client2, conn):
    from classeur import exports

    card, _ = exports.make(conn, team_id=1, user_id=None, kind="pnl", date_from="2026-01-01", date_to="2026-12-31")
    for path in (f"/api/exports/{card['id']}", f"/api/exports/{card['id']}/documents.zip"):
        assert client.get(path).status_code == 200
        assert client2.get(path).status_code == 404
    assert [f["id"] for f in client.get("/api/exports").json()["files"]] == [card["id"]]
    assert client2.get("/api/exports").json()["files"] == []


def test_the_second_team_cannot_apply_dismiss_or_undo_anything_of_the_first(one, client2, conn, conn2):
    before = snapshot(conn)
    for path in (f"/api/corrections/proposals/{one['pending']}/apply",
                 f"/api/corrections/proposals/{one['pending']}/dismiss",
                 f"/api/corrections/proposals/{one['applied']}/dismiss",
                 f"/api/corrections/{one['correction']}/undo"):
        assert client2.post(path).status_code == 404, path
    for change, target in ((apply_proposal, one["pending"]), (dismiss_proposal, one["pending"]),
                           (undo_correction, one["correction"])):
        with pytest.raises(NotFoundError):  # and not through the functions the routes call either
            change(conn2, target)
    with pytest.raises(CorrectionError, match="There is no record"):  # nor propose one about a record of theirs
        propose_correct_record(conn2, record_id=one["record"], evidence="x", currency="CHF")
    assert snapshot(conn) == before


def test_a_correction_changes_and_is_replayed_in_its_own_team_only(conn, conn2):
    # Both teams hold the very same file, so their records have the same stable key (it is made from the file's hash).
    for c in (conn, conn2):
        save_me(c, ME)
        doc = extracted(c, invoice_answer(LUMEN, US))
        c.execute("update documents set sha256 = 'the-same-file' where id = %s", [doc])
        resolve_all(c)

    def currency(c) -> str:
        return c.execute("select currency from records where type = 'invoice'").fetchone()["currency"]
    assert conn.execute("select stable_key from records").fetchall() == conn2.execute(
        "select stable_key from records").fetchall()
    record = conn.execute("select id from records").fetchone()["id"]
    apply_proposal(conn, propose_correct_record(conn, record_id=record, evidence="in dollars", currency="USD")["id"])
    assert (currency(conn), currency(conn2)) == ("USD", "EUR")
    resolve_all(conn2)  # team 2's re-read replays team 2's ledger, which is empty
    resolve_all(conn)   # team 1's correction survives its own re-read, as it does today
    assert (currency(conn), currency(conn2)) == ("USD", "EUR")
    assert conn2.execute("select count(*) as n from corrections").fetchone()["n"] == 0


def test_closing_the_second_teams_account_leaves_the_first_team_as_it_was(one, client, client2, conn, admin):
    # The route works as the superuser (it removes a whole team), so the row rules don't guard it: only its own team
    # may go. Sam is team 2's only member, so his whole workspace is erased.
    admin.execute("update users set password_hash = %s where email = 'sam@example.com'",
                  [hash_password("correct horse battery")])
    before = snapshot(conn)
    r = client2.post("/api/account/delete", json={"password": "correct horse battery"})
    assert r.status_code == 200 and r.json()["scope"] == "team"
    assert admin.execute("select count(*) as n from teams where id = 2").fetchone()["n"] == 0
    assert snapshot(conn) == before
    assert client.get("/api/session").json()["team"] == {"id": 1, "name": "Team 1"}
    assert client.get(f"/api/files/{one['file']}").status_code == 200


def test_billing_routes_only_touch_the_callers_team(client, client2, admin, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    monkeypatch.setenv("POLAR_PRODUCT_ESSENTIAL_MONTHLY", "prod_ess_m")
    monkeypatch.setenv("POLAR_PRODUCT_ESSENTIAL_YEARLY", "prod_ess_y")
    monkeypatch.setenv("POLAR_PRODUCT_PRO_MONTHLY", "prod_pro_m")
    monkeypatch.setenv("POLAR_PRODUCT_PRO_YEARLY", "prod_pro_y")
    admin.execute(
        """insert into team_billing (team_id, polar_customer_id, polar_subscription_id, polar_product_id, plan, interval, status)
           values (1, 'cust_1', 'sub_1', 'prod_ess_m', 'essential', 'month', 'active')"""
    )
    polar = MagicMock()
    polar.__enter__.return_value = polar
    polar.__exit__.return_value = False
    polar.checkouts.create.return_value = SimpleNamespace(id="chk_2", url="https://sandbox.polar.sh/chk_2")
    polar.checkouts.get.return_value = SimpleNamespace(id="chk_1", external_customer_id="team_1", customer_id="cust_1", metadata={})
    monkeypatch.setattr(billing, "_make_client", lambda: polar)

    assert client.get("/api/session").json()["billing"]["plan"] == "essential"
    assert client2.get("/api/session").json()["billing"] | {"plan": "free", "has_portal": False} == client2.get("/api/session").json()["billing"]
    # Team 2 cannot open Team 1's portal or sync Team 1's checkout.
    assert client2.post("/api/billing/portal").status_code == 409
    assert client2.post("/api/billing/sync", json={"checkout_id": "chk_1"}).status_code == 403
    # Team 2's checkout targets team_2 only and leaves Team 1's billing row untouched.
    assert client2.post("/api/billing/checkout", json={"plan": "essential", "interval": "month"}).status_code == 200
    assert polar.checkouts.create.call_args.kwargs["external_customer_id"] == "team_2"
    assert admin.execute("select plan, status from team_billing where team_id = 1").fetchone() == {"plan": "essential", "status": "active"}


def test_another_teams_connected_app_cannot_be_listed_narrowed_or_revoked(client, client2, anon, admin, monkeypatch):
    monkeypatch.setenv("MCP_ENABLED", "on")
    tokens = connect_app(client, anon, scope="mcp:read mcp:write", write=True)
    [grant] = client.get("/api/oauth/grants").json()["grants"]
    assert client2.get("/api/oauth/grants").json() == {"grants": []}
    for r in (client2.patch(f"/api/oauth/grants/{grant['id']}", json={"write": False}),
              client2.delete(f"/api/oauth/grants/{grant['id']}")):
        assert (r.status_code, r.json()) == (404, {"detail": "Not Found"})
    assert oauth.verify(admin, tokens["access_token"])["scopes"] == ["mcp:read", "mcp:write"]


def test_a_request_approved_by_the_second_team_connects_the_app_there(client, client2, anon, admin, monkeypatch):
    monkeypatch.setenv("MCP_ENABLED", "on")
    _, _, req = start(client2, anon)
    assert client2.get(f"/api/oauth/requests/{req}").json()["email"] == "sam@example.com"
    assert client2.post(f"/api/oauth/requests/{req}/approve", json={"write": False}).status_code == 200
    assert admin.execute("select g.team_id, u.email from oauth_grants g join users u on u.id = g.user_id").fetchall() \
        == [{"team_id": 2, "email": "sam@example.com"}]
    assert client.get("/api/oauth/grants").json() == {"grants": []}
    assert len(client2.get("/api/oauth/grants").json()["grants"]) == 1
