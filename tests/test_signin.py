"""Getting in: an invite link and a chosen password, then an email address and that password."""
import re

import pytest

from classeur import accounts
from classeur.app import COOKIE, app

PASSWORD = "correct horse battery"
# The only routes that answer without a session.
OPEN = {("GET", "/api/auth/config"), ("POST", "/api/login"), ("POST", "/api/login/app"), ("POST", "/api/logout"),
        ("GET", "/api/invite/{token}"), ("POST", "/api/invite/{token}"),
        ("POST", "/api/signup"),              # optional self-service sign-up: tests/test_signup.py
        ("GET", "/api/founding"),             # Founding seats left when billing is enabled
        ("GET", "/api/w/{token}"), ("POST", "/api/w/{token}"),  # one-use weekly email action links
        ("POST", "/api/password/forgot"),     # "Forgot your password?": tests/test_password_reset.py
        ("POST", "/api/telemetry/browser")}   # signed-out client error reports: tests/test_admin_telemetry.py
MACHINE = {("POST", "/api/admin/telemetry/query")}
WEBHOOK = {("POST", "/api/webhooks/polar"), ("POST", "/api/webhooks/resend")}  # HMAC-verified webhooks


def api_routes() -> list[tuple[str, str]]:
    return sorted((method, route.path) for route in app.routes if getattr(route, "path", "").startswith("/api")
                  for method in route.methods - {"HEAD", "OPTIONS"})


@pytest.fixture
def camille(admin, anon):
    """Camille was invited and chose her password."""
    token = accounts.invite(admin, "Camille", "camille@example.com")
    assert anon.post(f"/api/invite/{token}", json={"password": PASSWORD}).status_code == 200
    anon.cookies.clear()
    return anon


REFUSED = {"detail": "Wrong email or password. After several wrong tries, wait 15 minutes."}


def login(browser, password=PASSWORD, email="camille@example.com"):
    return browser.post("/api/login", json={"email": email, "password": password})


def test_api_routes_require_their_expected_credential(anon):
    routes = api_routes()
    assert OPEN | MACHINE | WEBHOOK <= set(routes) and len(routes) > 15
    for method, path in routes:
        if (method, path) in OPEN:
            continue
        url = path.replace("{doc_id}", "1").replace("{entity_id}", "1").replace("{proposal_id}", "1") \
                  .replace("{correction_id}", "1")
        r = anon.request(method, url)
        if (method, path) in WEBHOOK:
            assert r.status_code in (403, 503), (method, path, r.status_code)
            continue
        expected = (404, {"detail": "Not Found"}) if (method, path) in MACHINE else (401, {"detail": "Not signed in"})
        assert (r.status_code, r.json()) == expected, (method, path)


def test_an_invite_greets_its_person_and_a_password_signs_them_in(admin, anon):
    token = accounts.invite(admin, "Camille", "Camille@Example.com")
    assert anon.get(f"/api/invite/{token}").json() == {"name": "Camille", "email": "camille@example.com",
                                                       "reset": False}
    r = anon.post(f"/api/invite/{token}", json={"password": PASSWORD})
    user = admin.execute("select id, team_id from users").fetchone()
    assert r.status_code == 200 and r.json() == {
        "user": {"id": user["id"], "name": "Camille", "email": "camille@example.com", "is_admin": False,
                 "first_visit_done": False, "has_password": True},
        "team": {"id": user["team_id"], "name": "Camille"},
        "weekly_email": True, "digest_every": "month",
        "corrections_enabled": True,
        "models": {"deepseek-1017": "DeepSeek-V4.1-Flash-1017", "deepseek": "DeepSeek-V4.1-Flash",
                   "qwen": "Qwen3.8-27B"},
        "default_model": "deepseek-1017"}
    assert anon.get("/api/session").json() == r.json()  # the cookie it set is a session
    assert user["team_id"] == 2  # a team of her own, beside the owner's team 1


def test_the_cookie_is_not_readable_by_scripts_and_is_secure_everywhere_but_localhost(camille, monkeypatch):
    cookie = login(camille).headers["set-cookie"].lower()
    assert cookie.startswith(f"{COOKIE}=") and "httponly" in cookie and "samesite=lax" in cookie
    assert "max-age=2592000" in cookie and "path=/" in cookie and "secure" not in cookie
    monkeypatch.setenv("PUBLIC_HOSTS", "docs.example.test")
    camille.cookies.clear()
    origin = "https://docs.example.test"
    r = camille.post(f"{origin}/api/login", json={"email": "camille@example.com", "password": PASSWORD},
                     headers={"origin": origin})
    assert r.status_code == 200 and "secure" in r.headers["set-cookie"].lower()


def test_an_invite_works_once_and_refuses_a_short_password(admin, anon):
    token = accounts.invite(admin, "Camille", "camille@example.com")
    short = anon.post(f"/api/invite/{token}", json={"password": "too short"})
    assert (short.status_code, short.json()) == (422, {"detail": "A password is at least 10 characters."})
    assert anon.get(f"/api/invite/{token}").status_code == 200  # still good after a refused password
    assert anon.post(f"/api/invite/{token}", json={"password": PASSWORD}).status_code == 200
    gone = {"detail": "Ask for a new one below."}
    assert (anon.get(f"/api/invite/{token}").status_code, anon.get(f"/api/invite/{token}").json()) == (404, gone)
    again = anon.post(f"/api/invite/{token}", json={"password": "another long password"})
    assert (again.status_code, again.json()) == (404, gone)
    assert login(anon).status_code == 200  # the first password stands


def test_an_invite_expires_after_14_days_and_an_unknown_one_is_404(admin, anon):
    token = accounts.invite(admin, "Camille", "camille@example.com")
    left = admin.execute("select expires_at - now() as left from invites").fetchone()["left"]
    assert 13 <= left.days <= 14
    admin.execute("update invites set expires_at = now() - interval '1 minute'")
    assert anon.get(f"/api/invite/{token}").status_code == 404
    assert anon.post(f"/api/invite/{token}", json={"password": PASSWORD}).status_code == 404
    assert anon.get("/api/invite/not-a-token").status_code == 404


def test_only_hashes_of_tokens_and_passwords_are_stored(admin, anon):
    token = accounts.invite(admin, "Camille", "camille@example.com")
    anon.post(f"/api/invite/{token}", json={"password": PASSWORD})
    stored = admin.execute("""select i.token_hash as invite, s.token_hash as session, u.password_hash
                              from users u join invites i on i.user_id = u.id join sessions s on s.user_id = u.id"""
                           ).fetchone()
    assert stored["invite"] == accounts.token_hash(token) != token
    assert stored["session"] == accounts.token_hash(anon.cookies[COOKIE]) != anon.cookies[COOKIE]
    assert stored["password_hash"].startswith("scrypt$") and PASSWORD not in stored["password_hash"]
    assert len(token) >= 43 and len(anon.cookies[COOKIE]) >= 43  # secrets.token_urlsafe(32)


def test_signing_in_takes_the_address_in_any_case_and_the_right_password(camille):
    assert login(camille, email="  Camille@Example.COM ").status_code == 200
    assert camille.get("/api/session").json()["user"]["name"] == "Camille"


def test_a_wrong_password_and_an_unknown_address_get_the_same_answer(camille, admin):
    accounts.invite(admin, "Sam", "sam@example.com")  # invited, no password yet
    answers = [login(camille, "wrong password!"), login(camille, PASSWORD, "nobody@example.com"),
               login(camille, PASSWORD, "sam@example.com")]
    assert [(r.status_code, r.json()) for r in answers] == [(401, REFUSED)] * 3
    assert all("set-cookie" not in r.headers for r in answers)


def test_five_wrong_passwords_lock_the_account_for_15_minutes(camille, admin):
    for _ in range(4):
        assert login(camille, "wrong password!").status_code == 401
    assert login(camille).status_code == 200  # the right one in time starts the count again
    for _ in range(5):
        assert login(camille, "wrong password!").status_code == 401
    locked = login(camille)  # even the right password now
    # The same answer as for an address nobody has, so a stranger cannot learn who has an account by locking it.
    unknown = [login(camille, "wrong password!", "nobody@example.com") for _ in range(6)][-1]
    assert (locked.status_code, locked.json()) == (unknown.status_code, unknown.json()) == (401, REFUSED)
    left = admin.execute("select locked_until - now() as left from users").fetchone()["left"]
    assert 14 * 60 < left.total_seconds() <= 15 * 60
    admin.execute("update users set locked_until = now() - interval '1 second'")
    assert login(camille, "wrong password!").status_code == 401  # 1 of 5 again, not locked at once
    assert login(camille).status_code == 200


def test_signing_out_ends_the_session_on_the_server(camille, admin):
    login(camille)
    cookie = camille.cookies[COOKIE]
    r = camille.post("/api/logout")
    assert r.status_code == 204 and r.content == b"" and "max-age=0" in r.headers["set-cookie"].lower()
    assert admin.execute("select count(*) as n from sessions where token_hash = %s", [accounts.token_hash(cookie)]
                         ).fetchone()["n"] == 0
    camille.cookies.set(COOKIE, cookie)  # a copy of the old cookie is worth nothing
    assert camille.get("/api/session").status_code == 401
    camille.cookies.clear()
    assert camille.post("/api/logout").status_code == 204  # and signing out twice is fine


def test_a_session_ends_after_30_days(camille, admin):
    login(camille)
    left = admin.execute("select expires_at - now() as left from sessions").fetchone()["left"]
    assert 29 <= left.days <= 30
    admin.execute("update sessions set expires_at = now() - interval '1 minute'")
    assert camille.get("/api/session").status_code == 401
    assert login(camille).status_code == 200  # signing in sweeps the expired ones away
    assert admin.execute("select count(*) as n from sessions where expires_at <= now()").fetchone()["n"] == 0


def test_a_reinvite_keeps_the_old_password_until_it_is_used_then_ends_the_old_sessions(camille, admin):
    login(camille)
    token = accounts.reinvite(admin, "camille@example.com")
    assert camille.get("/api/session").status_code == 200  # nothing changes until the link is used
    other = type(camille)(app, base_url="http://localhost")
    assert other.post(f"/api/invite/{token}", json={"password": "a brand new password"}).status_code == 200
    assert camille.get("/api/session").status_code == 401  # the old session is over
    assert login(camille).status_code == 401 and login(camille, "a brand new password").status_code == 200
    assert other.get("/api/session").status_code == 200


def test_the_first_visit_is_marked_once_seen(client):
    assert client.get("/api/session").json()["user"]["first_visit_done"] is False
    assert client.post("/api/session/first-visit").json()["user"]["first_visit_done"] is True
    assert client.get("/api/session").json()["user"]["first_visit_done"] is True


def test_a_request_that_cannot_be_read_gets_one_sentence(anon):
    r = anon.post("/api/login", json={"email": "camille@example.com"})
    assert r.status_code == 422 and r.json() == {"detail": "Field required"}
    assert anon.post("/api/login", content=b"not json").json()["detail"].__class__ is str


def test_cross_site_sign_in_and_sign_out_are_refused(camille):
    evil = {"origin": "https://evil.example"}
    assert camille.post("/api/login", json={"email": "camille@example.com", "password": PASSWORD},
                        headers=evil).status_code == 403
    assert camille.post("/api/logout", headers=evil).status_code == 403
    assert camille.put("/api/identity", json={"entities": []}, headers=evil).status_code == 403
    assert camille.delete("/api/entities/1", headers=evil).status_code == 403



def test_session_carries_the_mail_in_address_only_when_on(client, monkeypatch):
    assert "mail_in" not in client.get("/api/session").json()
    monkeypatch.setenv("MAIL_IN_DOMAIN", " In.Example.Test ")
    assert re.fullmatch(r"[0-9a-f]{16}@in\.example\.test", client.get("/api/session").json()["mail_in"])


def test_mail_in_can_be_limited_to_some_teams(client, client2, monkeypatch):
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example.test")
    monkeypatch.setenv("MAIL_IN_TEAMS", " 1, 7 ")
    assert "mail_in" in client.get("/api/session").json()
    assert "mail_in" not in client2.get("/api/session").json()
