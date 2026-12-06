"""The Mac app's sign-in through the browser: /auth/app, the consent page and POST /api/login/app
(classeur/app_sign_in.py).
Browser-level: Starlette's TestClient plays the browser and Google is a stand-in. The macOS hand-off of the app's
address to the app, a real system browser and real Google are not covered here."""
import re
import threading
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient

from classeur import app_sign_in, emails, google, telemetry_store
from classeur.app import COOKIE, app
from tests.test_signin import camille, login  # noqa: F401 (camille is a fixture)

# RFC 7636 appendix B.
RFC_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
RFC_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
STATE = "st4te"
ENDED = {"detail": "That sign-in has expired. Start again from the app."}
CODE = re.compile(r"app\.papertight\.mac:/auth\?code=([A-Za-z0-9_-]{43})&state=(.*)")
CSP = ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self' app.papertight.mac:; frame-ancestors 'none'; "
       "base-uri 'none'")


@pytest.fixture(autouse=True)
def _fresh_limits():
    app_sign_in._starts.clear()


def start(browser, challenge=RFC_CHALLENGE, state=STATE, **extra):
    return browser.get("/auth/app", params={"challenge": challenge, "state": state, **extra}, follow_redirects=False)


def fields(page) -> dict:
    """The consent form's hidden fields."""
    assert page.status_code == 200, page.text
    return dict(re.findall(r'name="(csrf|account)" value="([^"]*)"', page.text))


def asked(browser, **kw) -> dict:
    """Starts a flow in this signed-in browser and reads the question's form."""
    assert start(browser, **kw).headers["location"] == "/auth/app/consent"
    return fields(browser.get("/auth/app/consent", follow_redirects=False))


def choose(browser, action: str, form: dict, **headers):
    return browser.post("/auth/app/consent", data={**form, "action": action}, headers=headers, follow_redirects=False)


def code_from(response) -> str:
    assert response.status_code == 303, response.text
    return CODE.fullmatch(response.headers["location"])[1]


def trade(code: str, verifier: str = RFC_VERIFIER):
    """The Mac app, which has no browser cookies, trades its code."""
    return TestClient(app, base_url="http://localhost").post("/api/login/app", json={"code": code, "verifier": verifier})


def rows(admin) -> list[dict]:
    return admin.execute("select user_id, code_hash is not null as coded from app_sign_ins").fetchall()


def test_the_rfc_7636_s256_vector():
    assert app_sign_in.s256(RFC_VERIFIER) == RFC_CHALLENGE
    assert app_sign_in.valid_challenge(RFC_CHALLENGE)
    for bad in (RFC_CHALLENGE[:-1], RFC_CHALLENGE + "A", RFC_CHALLENGE[:-1] + "=", RFC_CHALLENGE[:-1] + "+",
                RFC_CHALLENGE[:-1] + "N", RFC_VERIFIER + "!", ""):  # N: bits past the 32 bytes, not as s256 writes it
        assert not app_sign_in.valid_challenge(bad), bad


def test_a_signed_in_browser_goes_straight_to_the_question_and_the_app_gets_a_session(client, admin):
    r = start(client)
    assert (r.status_code, r.headers["location"]) == (303, "/auth/app/consent")
    cookie = r.headers["set-cookie"].lower()
    assert "app_sign_in=" in cookie and all(a in cookie for a in ("httponly", "samesite=lax", "path=/", "max-age=600"))
    page = client.get("/auth/app/consent", follow_redirects=False)
    assert "Sign in to papertight for Mac as camille@example.com?" in page.text
    assert page.headers["content-security-policy"] == CSP and page.headers["x-frame-options"] == "DENY"
    assert page.headers["cache-control"] == "no-store" and '<form method="post" action="/auth/app/consent">' in page.text
    assert "<script" not in page.text
    assert rows(admin) == [{"user_id": None, "coded": False}]  # nothing for the app yet

    approved = choose(client, "approve", fields(page))

    code = code_from(approved)
    assert approved.headers["location"] == f"app.papertight.mac:/auth?code={code}&state=st4te"
    assert 'app_sign_in=""' in approved.headers["set-cookie"] and "max-age=0" in approved.headers["set-cookie"].lower()
    session = trade(code)
    assert session.status_code == 200 and session.json()["user"]["email"] == "camille@example.com"
    app_cookie = session.cookies[COOKIE]
    mac = TestClient(app, base_url="http://localhost", cookies={COOKIE: app_cookie})
    assert mac.get("/api/session").json()["user"]["email"] == "camille@example.com"  # the app's APIs take it
    assert mac.get("/api/documents").status_code == 200 and mac.get("/api/documents/1").status_code == 404
    assert (trade(code).status_code, trade(code).json()) == (401, ENDED)  # used once
    assert rows(admin) == []


def test_signed_out_the_password_sign_in_comes_back_to_the_question(camille, admin):  # noqa: F811
    assert start(camille).headers["location"] == "/auth/app/consent"
    r = camille.get("/auth/app/consent", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/sign-in")

    web = login(camille)

    assert web.status_code == 200 and web.json()["next"] == "/auth/app/consent"
    assert rows(admin) == [{"user_id": None, "coded": False}]  # signing in on the web gives the app nothing
    code = code_from(choose(camille, "approve", fields(camille.get("/auth/app/consent"))))
    mac = trade(code)
    assert mac.status_code == 200
    assert mac.json() == {k: v for k, v in web.json().items() if k != "next"}  # the body /api/login gives
    same = re.compile(r"classeur_session=[^;]+")
    assert same.sub("", mac.headers["set-cookie"]) == same.sub("", web.headers["set-cookie"])  # and its cookie


def test_web_sign_in_without_a_flow_is_as_before(camille, admin):  # noqa: F811
    r = login(camille)
    assert r.status_code == 200 and "next" not in r.json()
    assert rows(admin) == []


@pytest.fixture
def from_google(monkeypatch):
    """A stand-in for Google that vouches for Bo; no call leaves the test."""
    monkeypatch.setenv("ALLOW_SIGNUPS", "on")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "sec")
    monkeypatch.delenv("PUBLIC_HOSTS", raising=False)
    monkeypatch.setattr(emails, "deliver", lambda *a, **k: "sent")
    monkeypatch.setattr(google, "exchange", lambda code, redirect_uri: {"sub": "g2", "email": "bo@gmail.com",
                                                                        "name": "Bo Lin", "hd": ""})


def test_google_sign_in_comes_back_to_the_question_and_keeps_its_own_state(anon, admin, from_google):
    assert start(anon).status_code == 303
    assert anon.get("/auth/app/consent", follow_redirects=False).headers["location"] == "/sign-in"
    to_google = anon.get("/auth/google", follow_redirects=False)
    google_state = anon.cookies["google_state"]
    assert f"state={google_state}" in to_google.headers["location"] and STATE not in to_google.headers["location"]

    back = anon.get("/auth/google/callback", params={"code": "c0de", "state": google_state}, follow_redirects=False)

    assert (back.status_code, back.headers["location"]) == (303, "/auth/app/consent")
    assert "google_state" not in anon.cookies and "app_sign_in" in anon.cookies
    page = anon.get("/auth/app/consent")
    assert "Sign in to papertight for Mac as bo@gmail.com?" in page.text
    code = code_from(choose(anon, "approve", fields(page)))
    assert trade(code).json()["user"]["email"] == "bo@gmail.com"

    again = TestClient(app, base_url="http://localhost")  # no flow in this browser: Google lands on Home as before
    again.get("/auth/google", follow_redirects=False)
    r = again.get("/auth/google/callback", params={"code": "c0de", "state": again.cookies["google_state"]},
                  follow_redirects=False)
    assert r.headers["location"] in ("/home", "/welcome")


def test_cancel_tells_the_app_and_makes_no_code(client, admin):
    form = asked(client)

    r = choose(client, "cancel", form)

    assert (r.status_code, r.headers["location"]) == (303, "app.papertight.mac:/auth?error=cancelled&state=st4te")
    assert rows(admin) == []
    assert choose(client, "approve", form).status_code == 400  # nothing left to approve


def test_the_state_goes_back_exactly_percent_encoded(client):
    state = "a b+c&d=e/f?g#h%i~j.k_l-m é"
    encoded = "a%20b%2Bc%26d%3De%2Ff%3Fg%23h%25i~j.k_l-m%20%C3%A9"
    code = code_from(approved := choose(client, "approve", asked(client, state=state)))
    location = approved.headers["location"]
    assert location == f"app.papertight.mac:/auth?code={code}&state={encoded}"
    parts = urlsplit(location)
    assert (parts.scheme, parts.netloc, parts.path) == ("app.papertight.mac", "", "/auth")  # one slash
    assert parse_qs(parts.query)["state"] == [state] and unquote(location.rsplit("state=", 1)[1]) == state
    cancelled = choose(client, "cancel", asked(client, state=state)).headers["location"]
    assert cancelled == f"app.papertight.mac:/auth?error=cancelled&state={encoded}"


def test_no_address_from_the_request_is_ever_followed(client, admin):
    evil = {"redirect_uri": "https://evil.example/x", "callback": "evil:/steal", "next": "//evil.example",
            "return_to": "https://evil.example"}
    r = start(client, **evil)
    assert r.headers["location"] == "/auth/app/consent"
    page = client.get("/auth/app/consent", params=evil)
    assert "evil" not in page.text
    location = choose(client, "approve", fields(page)).headers["location"]
    assert location.startswith("app.papertight.mac:/auth?code=") and "evil" not in location


def test_approval_takes_this_browsers_form_and_nothing_else(client, client2, admin, anon):
    form = asked(client)
    for path in ("/auth/app/consent?action=approve&csrf=" + form["csrf"], "/auth/app?approve=1&challenge=x"):
        client.get(path, follow_redirects=False)  # a link someone follows approves nothing
    assert all(not r["coded"] for r in rows(admin))
    assert choose(client, "approve", {**form, "csrf": "guess"}).status_code == 400
    assert choose(client, "approve", {"account": form["account"]}).status_code == 400
    assert choose(client, "nod", form).status_code == 400
    assert choose(client, "approve", form, origin="https://evil.example").status_code == 403  # another site's page
    without_flow = TestClient(app, base_url="http://localhost", cookies={COOKIE: client.cookies[COOKIE]})
    assert choose(without_flow, "approve", form).status_code == 400  # the form, without this browser's flow
    as_sam = TestClient(app, base_url="http://localhost",
                        cookies={COOKIE: client2.cookies[COOKIE], "app_sign_in": client.cookies["app_sign_in"]})
    r = choose(as_sam, "approve", form)  # the question named Camille; Sam is signed in now
    assert (r.status_code, r.headers["location"]) == (303, "/auth/app/consent")
    assert "as sam@example.com?" in as_sam.get("/auth/app/consent").text  # asked again, as Sam
    assert all(not r["coded"] for r in rows(admin))
    assert code_from(choose(client, "approve", form))  # Camille's own click still works


@pytest.mark.parametrize("query", [
    {"challenge": RFC_CHALLENGE},                               # no state
    {"state": STATE},                                           # no challenge
    {"challenge": RFC_CHALLENGE[:42], "state": STATE},
    {"challenge": RFC_CHALLENGE + "x", "state": STATE},
    {"challenge": RFC_VERIFIER[:42] + "N", "state": STATE},     # not a SHA-256 as s256 writes it
    {"challenge": RFC_CHALLENGE, "state": ""},
    {"challenge": RFC_CHALLENGE, "state": "s" * 513},
    {"challenge": RFC_CHALLENGE, "state": "a\x00b"},
    {"challenge": [RFC_CHALLENGE, RFC_CHALLENGE], "state": STATE},
    {"challenge": RFC_CHALLENGE, "state": [STATE, "other"]},
])
def test_an_incomplete_link_starts_nothing(anon, admin, query):
    r = anon.get("/auth/app", params=query, follow_redirects=False)
    assert r.status_code == 400 and "This sign-in link is not complete. Start again from the app." in r.text
    assert "set-cookie" not in r.headers and rows(admin) == []


def test_an_ended_flow_asks_nothing_and_approves_nothing(client, admin):
    form = asked(client)
    admin.execute("update app_sign_ins set expires_at = now() - interval '1 second'")
    assert client.get("/auth/app/consent").status_code == 400
    r = choose(client, "approve", form)
    assert r.status_code == 400 and "That sign-in has expired. Start again from the app." in r.text
    start(client)  # a new flow sweeps the ended one
    assert rows(admin) == [{"user_id": None, "coded": False}]


def test_the_question_speaks_french(client):
    client.cookies.set("papertight_lang", "fr")
    assert start(client).status_code == 303
    page = client.get("/auth/app/consent")
    assert "Se connecter à papertight pour Mac en tant que camille@example.com ?" in page.text


def test_a_code_is_refused_alike_and_used_up_whatever_goes_wrong(client, admin):
    assert (trade("never-minted").status_code, trade("never-minted").json()) == (401, ENDED)
    assert trade("").json() == ENDED

    wrong = code_from(choose(client, "approve", asked(client)))
    assert (trade(wrong, "x" * 43).status_code, trade(wrong, "x" * 43).json()) == (401, ENDED)
    assert trade(wrong).status_code == 401  # the right verifier is too late: the first try used the code

    short = code_from(choose(client, "approve", asked(client)))
    assert trade(short, "too-short").status_code == 401 and trade(short).status_code == 401

    late = code_from(choose(client, "approve", asked(client)))
    admin.execute("update app_sign_ins set expires_at = now() - interval '1 second'")
    assert trade(late).status_code == 401 and rows(admin) == []

    other = code_from(choose(client, "approve", asked(client, challenge=app_sign_in.s256("v" * 43))))
    assert trade(other).status_code == 401  # the RFC verifier is not this challenge's

    odd = TestClient(app, base_url="http://localhost").post(
        "/api/login/app", content=b'{"code": "\\ud800", "verifier": "\\ud800"}',
        headers={"content-type": "application/json"})
    assert odd.status_code in (401, 422)  # refused either way, never a 500


def test_one_code_opens_one_session_even_asked_at_once(client, admin):
    code = code_from(choose(client, "approve", asked(client)))
    gate, answers = threading.Barrier(8), []

    def race():
        mac = TestClient(app, base_url="http://localhost")
        gate.wait()
        answers.append(mac.post("/api/login/app", json={"code": code, "verifier": RFC_VERIFIER}).status_code)

    threads = [threading.Thread(target=race) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(answers) == [200] + [401] * 7
    camille_id = admin.execute("select id from users where email = 'camille@example.com'").fetchone()["id"]
    sessions = admin.execute("select count(*) as n from sessions where user_id = %s", [camille_id]).fetchone()["n"]
    assert sessions == 2  # her browser's, and the app's one


def test_two_approvals_at_once_make_one_code(client, admin):
    form = asked(client)
    gate, answers = threading.Barrier(2), []
    cookies = dict(client.cookies)

    def click():
        browser = TestClient(app, base_url="http://localhost", cookies=cookies)
        gate.wait()
        answers.append(choose(browser, "approve", form).status_code)

    threads = [threading.Thread(target=click) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(answers) == [303, 400]
    assert [r["coded"] for r in rows(admin)] == [True]


def test_the_app_probe_finds_the_route(anon):
    for body in ({}, {"code": "c"}, {"verifier": RFC_VERIFIER}):
        r = anon.post("/api/login/app", json=body)
        assert r.status_code == 422, body  # the route is there: not 404, 405 or 501


def test_no_secret_reaches_telemetry(client, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    form = asked(client)
    flow = client.cookies["app_sign_in"]
    code = code_from(choose(client, "approve", form))
    assert trade(code).status_code == 200 and trade(code).status_code == 401
    store = telemetry_store.database_path()
    written = b"".join(p.read_bytes() for p in Path(store).parent.glob(store.name + "*"))
    assert b"auth.app_approved" in written and b"auth.app_refused" in written
    for secret in (code, RFC_VERIFIER, form["csrf"], flow):
        assert secret.encode() not in written
