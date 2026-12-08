"""Self-serve account deletion: POST /api/account/delete."""
import threading

from fastapi.testclient import TestClient

from classeur import accounts, telemetry, telemetry_store
from classeur.app import COOKIE, app
from classeur.db import agent_role, connect, connect_admin
from classeur.store import add_file
from tests.conftest import TEST_URL

DATABASE = TEST_URL.rsplit("/", 1)[1]
PASSWORD = "correct horse battery"


def _model_login_exists(admin, team: int) -> bool:
    return bool(admin.execute("select 1 from pg_roles where rolname = %s", [agent_role(DATABASE, team)]).fetchone())


def _signed_in_user(admin, name: str, email: str, *, password: str = PASSWORD,
                    team: int | None = None, is_admin: bool = False) -> tuple[TestClient, dict]:
    token = accounts.invite(admin, name, email, admin=is_admin, team=team)
    browser = TestClient(app, base_url="http://localhost")
    r = browser.post(f"/api/invite/{token}", json={"password": password})
    assert r.status_code == 200
    return browser, r.json()


def test_solo_user_deletes_their_account_and_erases_their_workspace(admin, conn, data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")  # team 1's rows keep their question, to check they survive
    # Put Camille on the waitlist before inviting her, so we verify waitlist cleanup too.
    admin.execute("insert into waitlist (email) values ('camille@example.com')")
    camille, info = _signed_in_user(admin, "Camille", "camille@example.com")
    team_id = info["team"]["id"]
    user_id = info["user"]["id"]
    mail_in = admin.execute("select mail_in from users where id = %s", [user_id]).fetchone()["mail_in"]

    # Open a second session on another device and a fresh reinvite link.
    other_device = TestClient(app, base_url="http://localhost")
    assert other_device.post("/api/login", json={"email": "camille@example.com", "password": PASSWORD}).status_code == 200
    accounts.reinvite(admin, "camille@example.com")

    # Add one shared file (also held by team 1) and one exclusive file, plus an entity and telemetry events.
    shared_doc, _ = add_file(conn, b"shared bytes", "shared.txt")
    with connect(team=team_id) as team_conn:
        add_file(team_conn, b"shared bytes", "shared.txt")
        add_file(team_conn, b"only camille bytes", "private.txt")
        exclusive_sha = team_conn.execute(
            "select sha256 from documents where filename = 'private.txt'"
        ).fetchone()["sha256"]
        shared_sha = team_conn.execute(
            "select sha256 from documents where filename = 'shared.txt'"
        ).fetchone()["sha256"]
        team_conn.execute("insert into entities (kind, name) values ('company', 'Camille Corp')")

    telemetry.record("chat.started", team_id=team_id, user_id=user_id, question="secret question")
    telemetry.record("chat.started", team_id=1, question="team 1 question")

    r = camille.post("/api/account/delete", json={"password": PASSWORD})
    assert r.status_code == 200
    assert r.json() == {"status": "deleted", "scope": "team", "documents": 2, "files_deleted": 1}
    assert "max-age=0" in r.headers["set-cookie"].lower()

    # Team, user, sessions, invites, waitlist, documents, entities, model login, exclusive file, and telemetry are gone.
    assert admin.execute("select count(*) as n from teams where id = %s", [team_id]).fetchone()["n"] == 0
    for table in ("users", "documents", "elements", "jobs", "entities", "records", "facts", "links", "corrections"):
        assert admin.execute(f"select count(*) as n from {table} where team_id = %s", [team_id]).fetchone()["n"] == 0
    assert admin.execute("select count(*) as n from sessions where user_id = %s", [user_id]).fetchone()["n"] == 0
    assert admin.execute("select count(*) as n from invites where user_id = %s", [user_id]).fetchone()["n"] == 0
    assert admin.execute("select count(*) as n from waitlist where email = 'camille@example.com'").fetchone()["n"] == 0
    assert not _model_login_exists(admin, team_id)
    assert not (data_dir / "files" / exclusive_sha).exists()
    assert (data_dir / "files" / shared_sha).read_bytes() == b"shared bytes"
    assert accounts.user_for_mail_in(conn, mail_in) is None

    # Every session and login stops working immediately.
    assert camille.get("/api/session").status_code == 401
    assert other_device.get("/api/session").status_code == 401
    assert other_device.post("/api/login", json={"email": "camille@example.com", "password": PASSWORD}).status_code == 401

    # Telemetry rows for the deleted team/user are gone, and Team 1's rows remain intact.
    deleted_events = telemetry_store.export_rows({"team_id": team_id})
    deleted_user_events = telemetry_store.export_rows({"user_id": user_id})
    assert deleted_events == [] and deleted_user_events == []
    team1_events = telemetry_store.export_rows({"team_id": 1})
    assert any(e.get("question") == "team 1 question" for e in team1_events)
    assert conn.execute("select id from documents").fetchall() == [{"id": shared_doc}]


def test_wrong_password_refuses_and_locks_after_five_tries(admin):
    camille, _ = _signed_in_user(admin, "Camille", "camille@example.com")
    for _ in range(4):
        r = camille.post("/api/account/delete", json={"password": "wrong password!"})
        assert r.status_code == 403
        assert r.json() == {"detail": "Wrong password. After several wrong tries, wait 15 minutes."}
    # Session stays active after a wrong password.
    assert camille.get("/api/session").status_code == 200
    # Fifth wrong password locks the account, refusing even the right password.
    assert camille.post("/api/account/delete", json={"password": "wrong password!"}).status_code == 403
    assert camille.post("/api/account/delete", json={"password": PASSWORD}).status_code == 403
    assert admin.execute("select count(*) as n from users where email = 'camille@example.com'").fetchone()["n"] == 1


def test_shared_team_removes_only_leaving_user_until_last_member_leaves(admin, data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1,2,3,4,5,6,7,8,9")
    alice, alice_info = _signed_in_user(admin, "Alice", "alice@example.com")
    team_id = alice_info["team"]["id"]
    bob, bob_info = _signed_in_user(admin, "Bob", "bob@example.com", team=team_id)

    assert alice.get("/api/session").json().get("shared_team") is True
    assert bob.get("/api/session").json().get("shared_team") is True

    with connect(team=team_id) as team_conn:
        add_file(team_conn, b"shared team doc", "contract.pdf")
        sha = team_conn.execute("select sha256 from documents").fetchone()["sha256"]

    telemetry.record("chat.started", team_id=team_id, user_id=alice_info["user"]["id"], question="alice q")
    telemetry.record("chat.started", team_id=team_id, user_id=bob_info["user"]["id"], question="bob q")

    # Alice leaves: only her user is deleted; Bob and the team's documents stay intact.
    r = alice.post("/api/account/delete", json={"password": PASSWORD})
    assert r.status_code == 200
    assert r.json() == {"status": "deleted", "scope": "user", "documents": 0, "files_deleted": 0}
    assert alice.get("/api/session").status_code == 401
    bob_session = bob.get("/api/session").json()
    assert "shared_team" not in bob_session
    assert _model_login_exists(admin, team_id)
    assert (data_dir / "files" / sha).read_bytes() == b"shared team doc"
    assert telemetry_store.export_rows({"user_id": alice_info["user"]["id"]}) == []
    assert any(e.get("question") == "bob q" for e in telemetry_store.export_rows({"user_id": bob_info["user"]["id"]}))

    # Bob is now the last member: when he deletes his account, the whole team and file go.
    r2 = bob.post("/api/account/delete", json={"password": PASSWORD})
    assert r2.status_code == 200
    assert r2.json() == {"status": "deleted", "scope": "team", "documents": 1, "files_deleted": 1}
    assert admin.execute("select count(*) as n from teams where id = %s", [team_id]).fetchone()["n"] == 0
    assert not _model_login_exists(admin, team_id)
    assert not (data_dir / "files" / sha).exists()


def test_sole_admin_cannot_lock_out_instance_until_another_admin_exists(admin):
    owner1, _ = _signed_in_user(admin, "Owner 1", "owner1@example.com", team=1, is_admin=True)
    r = owner1.post("/api/account/delete", json={"password": PASSWORD})
    assert r.status_code == 409
    assert r.json() == {"detail": "You are the only admin. Add another admin before closing this account."}
    assert owner1.get("/api/session").status_code == 200

    # Adding a second admin lets the first admin close their account cleanly.
    owner2, _ = _signed_in_user(admin, "Owner 2", "owner2@example.com", team=1, is_admin=True)
    assert owner1.post("/api/account/delete", json={"password": PASSWORD}).status_code == 200
    assert owner1.get("/api/session").status_code == 401
    assert owner2.get("/api/session").status_code == 200


def test_cross_site_account_delete_is_refused(admin):
    camille, _ = _signed_in_user(admin, "Camille", "camille@example.com")
    r = camille.post("/api/account/delete", json={"password": PASSWORD}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    assert camille.get("/api/session").status_code == 200


def test_account_delete_never_unlinks_a_file_another_team_is_uploading(admin, conn, data_dir):
    camille, info = _signed_in_user(admin, "Camille", "camille@example.com")
    team_id = info["team"]["id"]
    with connect(team=team_id) as team_conn:
        add_file(team_conn, b"concurrent upload bytes", "same.pdf")
        sha = team_conn.execute("select sha256 from documents").fetchone()["sha256"]

    result = {}

    def close_camille():
        with connect_admin() as other_admin:
            result["done"] = accounts.delete_own_account(other_admin, info["user"]["id"], password=PASSWORD)

    with conn.transaction():
        add_file(conn, b"concurrent upload bytes", "same.pdf")
        t = threading.Thread(target=close_camille)
        t.start()
        t.join(timeout=2)  # waits on FILE_LOCK until team 1's upload commits
    t.join()

    assert result["done"] == {"status": "deleted", "scope": "team", "documents": 1, "files_deleted": 0}
    assert (data_dir / "files" / sha).read_bytes() == b"concurrent upload bytes"


def test_deleting_sends_a_receipt(admin, monkeypatch):
    calls = []
    monkeypatch.setattr("classeur.emails.deliver", lambda *a, **k: calls.append((a, k)))
    camille, _ = _signed_in_user(admin, "Camille", "camille@example.com")
    calls.clear()
    assert camille.post("/api/account/delete", json={"password": PASSWORD}).status_code == 200
    assert calls[0][0] == ("deleted", "camille@example.com", "en") and calls[0][1]["scope"] in ("team", "user")


def test_a_wrong_password_sends_nothing(admin, monkeypatch):
    calls = []
    monkeypatch.setattr("classeur.emails.deliver", lambda *a, **k: calls.append(a))
    camille, _ = _signed_in_user(admin, "Camille", "camille@example.com")
    calls.clear()
    assert camille.post("/api/account/delete", json={"password": "wrong wrong wrong"}).status_code == 403
    assert calls == []
