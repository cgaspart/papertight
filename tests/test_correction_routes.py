from classeur.corrections import apply_proposal, propose_correct_record
from classeur.identity import save_me
from classeur.resolve import resolve_all
from tests.helpers import ME, extracted, invoice_answer


def test_chat_enables_corrections_unless_the_env_flag_is_off(client, monkeypatch):
    seen = []

    async def fake(question, *, model, history, conn, allow_corrections=False, **kw):
        seen.append(allow_corrections)
        yield {"type": "answer", "text": "ok", "html": "ok", "cut": False,
               "tokens": {"prompt": 1, "completion": 1}, "cost": 0.0, "seconds": 0.1}

    monkeypatch.setattr("classeur.app.answer", fake)
    monkeypatch.delenv("ALLOW_CORRECTIONS", raising=False)
    assert client.post("/api/chat", json={"question": "q", "model": "deepseek", "history": []}).status_code == 200
    monkeypatch.setenv("ALLOW_CORRECTIONS", "off")
    assert client.post("/api/chat", json={"question": "q", "model": "deepseek", "history": []}).status_code == 200
    assert seen == [True, False]


def test_apply_dismiss_and_undo_routes_status_codes_and_idempotency(client, conn):
    save_me(conn, ME)
    d = extracted(conn, invoice_answer({"name": "Lumen Studio SAS"}, {"name": "Autre Client SARL"}))
    resolve_all(conn)
    rec = conn.execute("select id from records where document_id = %s", [d]).fetchone()["id"]

    p1 = propose_correct_record(conn, record_id=rec, evidence="fix dir", direction="received")
    r1 = client.post(f"/api/corrections/proposals/{p1['id']}/apply")
    assert r1.status_code == 200 and r1.json()["status"] == "applied" and r1.json()["already_applied"] is False
    cid = r1.json()["correction_id"]

    # Idempotent repeat Apply.
    r2 = client.post(f"/api/corrections/proposals/{p1['id']}/apply")
    assert r2.status_code == 200 and r2.json()["already_applied"] is True and r2.json()["correction_id"] == cid

    # Cannot dismiss an applied proposal.
    assert client.post(f"/api/corrections/proposals/{p1['id']}/dismiss").status_code == 409

    # Missing proposal/correction -> 404.
    assert client.post("/api/corrections/proposals/999999/apply").status_code == 404
    assert client.post("/api/corrections/proposals/999999/dismiss").status_code == 404
    assert client.post("/api/corrections/999999/undo").status_code == 404

    # Stale proposal -> 409; Dismiss -> 200 idempotent; Apply dismissed -> 409.
    p2 = propose_correct_record(conn, record_id=rec, evidence="flip", direction="sent")
    conn.execute("update records set direction = null where id = %s", [rec])
    assert client.post(f"/api/corrections/proposals/{p2['id']}/apply").status_code == 409
    d1 = client.post(f"/api/corrections/proposals/{p2['id']}/dismiss")
    d2 = client.post(f"/api/corrections/proposals/{p2['id']}/dismiss")
    assert d1.status_code == 200 and d1.json()["already_dismissed"] is False
    assert d2.status_code == 200 and d2.json()["already_dismissed"] is True
    assert client.post(f"/api/corrections/proposals/{p2['id']}/apply").status_code == 409

    # Undo.
    u1 = client.post(f"/api/corrections/{cid}/undo")
    u2 = client.post(f"/api/corrections/{cid}/undo")
    assert u1.status_code == 200 and u1.json()["status"] == "revoked" and u1.json()["already_revoked"] is False
    assert u2.status_code == 200 and u2.json()["already_revoked"] is True


def test_cross_site_posts_refused_on_all_correction_routes(client):
    evil = {"origin": "https://evil.example"}
    for path in ("/api/corrections/proposals/1/apply", "/api/corrections/proposals/1/dismiss",
                 "/api/corrections/1/undo"):
        assert client.post(path, headers=evil).status_code == 403


def test_the_corrections_list_has_the_ledger_and_what_no_longer_fits(client, conn):
    assert client.get("/api/corrections").json() == {"conflicts": [], "entries": [], "from_email": []}

    save_me(conn, ME)
    d = extracted(conn, invoice_answer({"name": "Unknown Seller", "identifiers": {"siren": ["111222333"]}},
                                       {"name": "Unknown Buyer", "identifiers": {"siren": ["444555666"]}}))
    resolve_all(conn)
    rec = conn.execute("select id from records where document_id = %s", [d]).fetchone()["id"]
    p = propose_correct_record(conn, record_id=rec, evidence="bought from unknown seller", direction="received")
    cid = apply_proposal(conn, p["id"])["correction_id"]

    page = client.get("/api/corrections").json()
    [entry] = page["entries"]
    assert page["conflicts"] == [] and set(entry) == {
        "id", "kind", "summary", "evidence", "status", "created_at", "revoked_at", "conflict_code", "conflict_message"}
    assert (entry["id"], entry["kind"], entry["status"], entry["evidence"]) == \
        (cid, "correct_record", "active", "bought from unknown seller")

    # Who I am now claims Unknown Seller: the raw direction becomes 'sent', so the correction's prior no longer fits.
    r = client.put("/api/identity", json={"entities": [
        {"name": "Atelier Exemple SARL", "identifiers": "siren: 987654321\nvat: FR45987654321"},
        {"name": "Unknown Seller", "identifiers": "siren: 111222333"}]})
    assert r.status_code == 200 and r.json()["conflicts"] == 1  # the screen points to Corrections

    page = client.get("/api/corrections").json()
    [conflict] = page["conflicts"]
    assert (conflict["correction_id"], conflict["code"]) == (cid, "prior_mismatch")
    assert f"Correction #{cid}" in conflict["message"] and page["entries"][0]["status"] == "conflict"
