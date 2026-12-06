"""Quick actions (dismiss, ended, done) in the app API and overview integration."""
from datetime import date, timedelta

from classeur import app as app_mod
from classeur.identity import save_me
from classeur.resolve import resolve_all
from tests.helpers import ME, extracted, invoice_answer

US = {"name": "Atelier Exemple SARL"}
HOSTING = {"name": "Hosting Co GmbH", "identifiers": {"vat": ["DE123456789"]}}
TODAY = date(2026, 11, 29)


class _FrozenDate(date):
    @classmethod
    def today(cls) -> date:
        return TODAY


def _seed_hosting(conn):
    save_me(conn, ME)
    for m in (2, 3, 4, 5, 8, 9, 10):
        inv = invoice_answer(HOSTING, US, gross=61.92, number=f"H-{m}", when=f"2026-{m:02d}-02")
        inv["facts"] = []
        extracted(conn, inv, filename=f"h{m}.pdf")
    resolve_all(conn)


def test_overview_lists_missing(client, conn, monkeypatch):
    _seed_hosting(conn)
    monkeypatch.setattr(app_mod, "date", _FrozenDate)
    overview = client.get("/api/overview").json()
    assert len(overview["missing"]) == 1
    assert overview["missing"][0]["name"] == "Hosting Co GmbH"
    assert overview["missing"][0]["months"] == ["2026-06", "2026-07"]


def test_there_wasnt_one(client, conn, monkeypatch):
    _seed_hosting(conn)
    monkeypatch.setattr(app_mod, "date", _FrozenDate)
    [gap] = client.get("/api/overview").json()["missing"]
    r = client.post("/api/missing/dismiss", json={"series": gap["series"], "months": ["2026-06"]})
    assert r.status_code == 200 and r.json() == {"ok": True}
    [after] = client.get("/api/overview").json()["missing"]
    assert after["months"] == ["2026-07"]


def test_no_longer_a_supplier_is_an_undoable_correction(client, conn, monkeypatch):
    _seed_hosting(conn)
    monkeypatch.setattr(app_mod, "date", _FrozenDate)
    [gap] = client.get("/api/overview").json()["missing"]
    r = client.post("/api/missing/ended", json={"series": gap["series"]})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert client.get("/api/overview").json()["missing"] == []

    corr = conn.execute(
        "select id, kind, payload from corrections where kind = 'state_fact'"
    ).fetchone()
    assert corr is not None and corr["payload"]["predicate"] == "relationship_ended"

    undo = client.post(f"/api/corrections/{corr['id']}/undo")
    assert undo.status_code == 200
    [restored] = client.get("/api/overview").json()["missing"]
    assert restored["months"] == ["2026-06", "2026-07"]


def test_done_hides_a_coming_up_fact(client, conn):
    save_me(conn, ME)
    due = date.today() + timedelta(days=5)
    inv = invoice_answer(HOSTING, US, gross=61.92, number="H-99", when=date.today().isoformat())
    inv["facts"][0]["happens_at"] = due.isoformat()
    extracted(conn, inv, filename="h99.pdf")
    resolve_all(conn)

    [row] = client.get("/api/overview").json()["upcoming"]
    assert row["stable_key"]
    r = client.post("/api/coming/done", json={"fact_key": row["stable_key"]})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert client.get("/api/overview").json()["upcoming"] == []


def test_another_teams_series_is_404(client, conn2, monkeypatch):
    _seed_hosting(conn2)
    monkeypatch.setattr(app_mod, "date", _FrozenDate)
    from classeur.missing import find_missing
    [team2_gap] = find_missing(conn2, TODAY)
    assert client.post("/api/missing/dismiss", json={"series": team2_gap["series"], "months": ["2026-06"]}).status_code == 404
    assert client.post("/api/missing/ended", json={"series": team2_gap["series"]}).status_code == 404


def _make_user(admin, email="camille@example.com", lang="en") -> int:
    return admin.execute(
        "insert into users (team_id, name, email, lang, password_hash) values (1, 'Camille', %s, %s, 'x') returning id",
        [email, lang],
    ).fetchone()["id"]


def test_get_never_acts(anon, admin, conn, monkeypatch):
    from classeur import weekly_actions
    _seed_hosting(conn)
    monkeypatch.setattr(app_mod, "date", _FrozenDate)
    user_id = _make_user(admin)
    from classeur.missing import find_missing
    [gap] = find_missing(conn, TODAY)
    token = weekly_actions.new_action(
        admin, user_id, {"do": "dismiss", "series": gap["series"], "months": ["2026-06"], "name": gap["name"]},
    )
    for _ in range(2):
        r = anon.get(f"/api/w/{token}")
        assert r.status_code == 200 and r.json()["do"] == "dismiss" and r.json()["what"]
    [still] = find_missing(conn, TODAY)
    assert still["months"] == ["2026-06", "2026-07"]


def test_post_acts_once(anon, admin, conn, monkeypatch):
    from classeur import weekly_actions
    _seed_hosting(conn)
    monkeypatch.setattr(app_mod, "date", _FrozenDate)
    user_id = _make_user(admin)
    from classeur.missing import find_missing
    [gap] = find_missing(conn, TODAY)
    token = weekly_actions.new_action(
        admin, user_id, {"do": "dismiss", "series": gap["series"], "months": ["2026-06"], "name": gap["name"]},
    )
    r1 = anon.post(f"/api/w/{token}")
    assert r1.status_code == 200 and r1.json() == {"status": "done"}
    r2 = anon.post(f"/api/w/{token}")
    assert r2.status_code == 200 and r2.json() == {"status": "used"}
    [after] = find_missing(conn, TODAY)
    assert after["months"] == ["2026-07"]


def test_expired_is_404(anon, admin):
    from classeur import accounts, weekly_actions
    user_id = _make_user(admin)
    token = weekly_actions.new_action(admin, user_id, {"do": "unsubscribe"})
    admin.execute(
        "update action_tokens set expires_at = now() - interval '1 hour' where token_hash = %s",
        [accounts.token_hash(token)],
    )
    assert anon.get(f"/api/w/{token}").status_code == 404
    assert anon.post(f"/api/w/{token}").status_code == 404


def test_one_click_unsubscribe_twice(anon, admin):
    from classeur import weekly_actions
    user_id = _make_user(admin)
    token = weekly_actions.new_action(admin, user_id, {"do": "unsubscribe"})
    for _ in range(2):
        r = anon.post(f"/api/w/{token}", data={"List-Unsubscribe": "One-Click"},
                      headers={"Origin": "https://mail.google.com", "Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 200
    assert admin.execute("select weekly_email from users where id = %s", [user_id]).fetchone()["weekly_email"] is False


def test_supplier_gone_since_the_email(anon, admin, conn, monkeypatch):
    from classeur import weekly_actions
    _seed_hosting(conn)
    monkeypatch.setattr(app_mod, "date", _FrozenDate)
    user_id = _make_user(admin)
    from classeur.missing import find_missing
    [gap] = find_missing(conn, TODAY)
    token = weekly_actions.new_action(
        admin, user_id, {"do": "ended", "series": gap["series"], "name": gap["name"]},
    )
    conn.execute("delete from entities where name = 'Hosting Co GmbH'")
    r = anon.post(f"/api/w/{token}")
    assert r.status_code == 200 and r.json() == {"status": "gone"}


def test_undo_link(anon, admin, conn, monkeypatch):
    from classeur import weekly_actions
    _seed_hosting(conn)
    monkeypatch.setattr(app_mod, "date", _FrozenDate)
    user_id = _make_user(admin)
    from classeur.missing import find_missing
    [gap] = find_missing(conn, TODAY)
    res = weekly_actions.end_relationship(conn, gap["series"], TODAY)
    assert find_missing(conn, TODAY) == []

    token = weekly_actions.new_action(
        admin, user_id, {"do": "undo", "correction_id": res["correction_id"]},
    )
    r = anon.post(f"/api/w/{token}")
    assert r.status_code == 200 and r.json() == {"status": "done"}
    [restored] = find_missing(conn, TODAY)
    assert restored["months"] == ["2026-06", "2026-07"]


def test_unsubscribe_token_lives_past_14_days(anon, admin):
    from classeur import accounts, weekly_actions
    user_id = _make_user(admin)
    unsub_tok = weekly_actions.new_action(admin, user_id, {"do": "unsubscribe"})
    dismiss_tok = weekly_actions.new_action(admin, user_id, {"do": "done", "fact_key": "k1"})
    unsub_row = admin.execute(
        "select extract(epoch from (expires_at - now())) / 86400.0 as days from action_tokens where token_hash = %s",
        [accounts.token_hash(unsub_tok)],
    ).fetchone()
    dismiss_row = admin.execute(
        "select extract(epoch from (expires_at - now())) / 86400.0 as days from action_tokens where token_hash = %s",
        [accounts.token_hash(dismiss_tok)],
    ).fetchone()
    assert unsub_row["days"] > 360 and 13 < dismiss_row["days"] < 15
    # Simulate 30 days passing: unsubscribe still works!
    admin.execute(
        "update action_tokens set expires_at = expires_at - interval '30 days' where token_hash = %s",
        [accounts.token_hash(unsub_tok)],
    )
    assert anon.get(f"/api/w/{unsub_tok}").status_code == 200
    assert anon.post(f"/api/w/{unsub_tok}").status_code == 200


def test_dismiss_normalizes_series_and_rejects_oversized_fact_key(client, conn):
    _seed_hosting(conn)
    from classeur.missing import find_missing
    [gap] = find_missing(conn, TODAY)
    noisy = {**gap["series"], "extra_client_junk": "should-be-dropped"}
    assert client.post("/api/missing/dismiss", json={"series": noisy, "months": ["2026-06"]}).status_code == 200
    stored = conn.execute("select series from dismissals where kind = 'gap'").fetchone()["series"]
    assert "extra_client_junk" not in stored
    assert client.post("/api/coming/done", json={"fact_key": "x" * 201}).status_code == 422
