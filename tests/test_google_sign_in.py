"""Continue with Google: the ID token Google sends back, and who it signs in, links or makes."""
import base64
import json

import pytest

from classeur import accounts, emails, google

GOOD = {"iss": "https://accounts.google.com", "aud": "cid", "exp": 2e9, "sub": "g1", "email": "Ana@Gmail.com",
        "email_verified": True, "name": "Ana"}


def _id_token(**claims) -> str:
    """An ID token as Google's token endpoint returns it; the signature part is never read."""
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"x.{payload}.x"


@pytest.fixture(autouse=True)
def _google_client(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "sec")


@pytest.fixture
def mails(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("ADMIN_EMAIL", "owner@example.com")
    monkeypatch.delenv("PUBLIC_HOSTS", raising=False)
    calls = []
    monkeypatch.setattr(emails, "deliver", lambda *a, **k: calls.append((a, k)) or "sent")
    monkeypatch.setattr(emails, "can_send", lambda to, kind: True)
    return calls


def test_claims_are_read_from_the_token_google_sent():
    assert google.claims({"id_token": _id_token(**GOOD)}) == {"sub": "g1", "email": "ana@gmail.com", "name": "Ana",
                                                               "hd": ""}
    assert google.claims({"id_token": _id_token(**GOOD, hd="hotel.example")})["hd"] == "hotel.example"


@pytest.mark.parametrize("email, hd, owns", [("ana@gmail.com", "", True), ("ana@googlemail.com", "", True),
                                             ("ana@hotel.example", "hotel.example", True),
                                             ("ana@hotel.example", "", False), ("ana@gmail.com.evil.example", "", False)])
def test_google_proves_an_address_only_for_gmail_and_workspace(email, hd, owns):
    # A Google account made on someone else's address stays "verified" after the mailbox changes hands.
    assert google.owns_address({"email": email, "hd": hd}) is owns


def test_a_token_without_a_name_gives_an_empty_one():
    assert google.claims({"id_token": _id_token(**{**GOOD, "name": None})})["name"] == ""


@pytest.mark.parametrize("bad, reason", [({"aud": "other"}, "failed"), ({"iss": "evil"}, "failed"),
                                         ({"exp": 1}, "failed"), ({"email_verified": False}, "unverified")])
def test_a_token_that_is_not_for_us_is_refused(bad, reason):
    with pytest.raises(google.Refused) as e:
        google.claims({"id_token": _id_token(**{**GOOD, **bad})})
    assert e.value.reason == reason


@pytest.mark.parametrize("answer", [{}, {"id_token": "garbage"}, {"id_token": "x.!!!.x"}])
def test_an_answer_with_no_readable_token_is_refused(answer):
    with pytest.raises(google.Refused) as e:
        google.claims(answer)
    assert e.value.reason == "failed"


def test_the_link_to_google_asks_for_name_and_address_only():
    url = google.auth_url("st4te", "http://localhost:8000/auth/google/callback")
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    for part in ("client_id=cid", "response_type=code", "scope=openid+email+profile", "state=st4te",
                 "redirect_uri=http%3A%2F%2Flocalhost%3A8000%2Fauth%2Fgoogle%2Fcallback"):
        assert part in url


def test_a_known_google_id_finds_its_person(admin):
    uid = admin.execute("insert into users (team_id, name, email, google_sub) values (1, 'A', 'old@gmail.com', 'g1') "
                        "returning id").fetchone()["id"]
    assert accounts.google_user(admin, "g1", "new@gmail.com") == uid


def test_an_address_with_an_account_gets_google_added(admin):
    uid = admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'C', 'c@gmail.com', 'x') "
                        "returning id").fetchone()["id"]
    assert accounts.google_user(admin, "g1", "c@gmail.com") == uid
    assert admin.execute("select google_sub from users where id = %s", [uid]).fetchone()["google_sub"] == "g1"


def test_an_unknown_person_is_none(admin):
    assert accounts.google_user(admin, "g9", "nobody@gmail.com") is None


def test_an_unopened_account_is_opened_by_google(admin):
    token = accounts.sign_up(admin, "ana@gmail.com")
    uid = accounts.google_user(admin, "g1", "ana@gmail.com", "Ana Morel")
    assert uid is not None
    assert accounts.invite_for(admin, token) is None  # the emailed link is used up
    assert admin.execute("select count(*) as n from users").fetchone()["n"] == 1
    # The link would have asked for a name: Google's is taken instead, for the person and their team.
    row = admin.execute("select u.name, t.name as team from users u join teams t on t.id = u.team_id where u.id = %s",
                        [uid]).fetchone()
    assert row == {"name": "Ana Morel", "team": "Ana Morel"}


def test_a_name_already_given_is_kept(admin):
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'Ana', 'ana@gmail.com', 'x')")
    accounts.google_user(admin, "g1", "ana@gmail.com", "Ana Google")
    assert admin.execute("select name from users").fetchone()["name"] == "Ana"


def test_another_google_account_never_takes_over_a_linked_one(admin):
    admin.execute("insert into users (team_id, name, email, google_sub) values (1, 'C', 'c@gmail.com', 'g-old')")
    with pytest.raises(accounts.GoogleLinkRefused):
        accounts.google_user(admin, "g-new", "c@gmail.com")
    assert admin.execute("select google_sub from users").fetchone()["google_sub"] == "g-old"


def test_an_address_google_cannot_vouch_for_is_not_linked(admin):
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'C', 'c@hotel.example', 'x')")
    with pytest.raises(accounts.GoogleLinkRefused):
        accounts.google_user(admin, "g1", "c@hotel.example", may_link=False)
    assert admin.execute("select google_sub from users").fetchone()["google_sub"] is None


def test_a_new_address_gets_a_named_team(admin):
    uid = accounts.google_sign_up(admin, "g2", "bo@gmail.com", "Bo Lin")
    row = admin.execute("select u.name, u.google_sub, t.name as team from users u join teams t on t.id = u.team_id "
                        "where u.id = %s", [uid]).fetchone()
    assert row == {"name": "Bo Lin", "google_sub": "g2", "team": "Bo Lin"}
    assert admin.execute("select used_at is not null as used from invites where user_id = %s", [uid]).fetchone()["used"]


def test_google_without_a_name_leaves_it_for_later(admin):
    uid = accounts.google_sign_up(admin, "g2", "bo@gmail.com", "")
    row = admin.execute("select u.name, t.name as team from users u join teams t on t.id = u.team_id where u.id = %s",
                        [uid]).fetchone()
    assert row == {"name": "", "team": "bo@gmail.com"}


def test_the_session_says_whether_the_person_has_a_password(admin):
    uid = accounts.google_sign_up(admin, "g2", "bo@gmail.com", "Bo")
    assert accounts.session_user(admin, uid)["has_password"] is False


# The two routes: /auth/google and the callback Google sends the browser back to.

def _start(browser) -> str:
    """Presses the button; returns the state Google will hand back."""
    r = browser.get("/auth/google", follow_redirects=False)
    assert r.status_code == 303
    return browser.cookies["google_state"]


def _back(browser, state: str, **query):
    params = "&".join(f"{k}={v}" for k, v in {"code": "c0de", "state": state, **query}.items())
    return browser.get(f"/auth/google/callback?{params}", follow_redirects=False)


@pytest.fixture
def from_google(monkeypatch):
    """What Google says about whoever signs in: set `.person`, or `.refused` to a reason."""
    class Google:
        person = {"sub": "g2", "email": "bo@gmail.com", "name": "Bo Lin", "hd": ""}
        refused = None
        calls = 0

    def exchange(code, redirect_uri):
        Google.calls += 1
        assert code == "c0de" and redirect_uri == "http://localhost:8000/auth/google/callback"
        if Google.refused:
            raise google.Refused(Google.refused)
        return Google.person

    monkeypatch.setenv("ALLOW_SIGNUPS", "on")
    monkeypatch.delenv("PUBLIC_HOSTS", raising=False)
    monkeypatch.setattr(google, "exchange", exchange)
    return Google


def test_the_button_sends_people_to_google_with_a_state(anon):
    r = anon.get("/auth/google", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("https://accounts.google.com/")
    state = anon.cookies["google_state"]
    assert len(state) >= 24 and f"state={state}" in r.headers["location"]
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/auth/google" in cookie and "max-age=600" in cookie


def test_a_new_google_person_lands_signed_in_on_welcome(anon, admin, mails, from_google):
    r = _back(anon, _start(anon))
    assert r.status_code == 303 and r.headers["location"] == "/welcome"
    session = anon.get("/api/session").json()
    assert session["user"]["email"] == "bo@gmail.com" and session["user"]["has_password"] is False
    assert session["team"]["name"] == "Bo Lin"
    assert [m[0] for m in mails] == [("signup_alert", "owner@example.com", "en")]
    assert "google_state" not in anon.cookies  # used once


def test_a_known_person_lands_on_home(anon, admin, mails, from_google):
    admin.execute("insert into users (team_id, name, email, password_hash, first_visit_done) "
                  "values (1, 'Bo', 'bo@gmail.com', 'x', true)")
    r = _back(anon, _start(anon))
    assert r.headers["location"] == "/home"
    assert anon.get("/api/session").json()["user"]["has_password"] is True
    assert mails == []  # no sign-up alert for someone who already had an account


def test_cancel_on_google_comes_back_to_sign_in(anon, from_google):
    r = _back(anon, _start(anon), error="access_denied")
    assert r.headers["location"] == "/sign-in?google=cancelled" and from_google.calls == 0


@pytest.mark.parametrize("cookie", [None, "other"])
def test_a_state_that_does_not_match_is_refused(anon, admin, from_google, cookie):
    if cookie:
        anon.cookies.set("google_state", cookie, path="/auth/google")
    r = _back(anon, "replayed")
    assert r.headers["location"] == "/sign-in?google=failed" and from_google.calls == 0
    assert admin.execute("select count(*) as n from users").fetchone()["n"] == 0
    assert anon.get("/api/session").status_code == 401


def test_an_unverified_address_is_refused(anon, admin, from_google):
    from_google.refused = "unverified"
    assert _back(anon, _start(anon)).headers["location"] == "/sign-in?google=unverified"
    assert admin.execute("select count(*) as n from users").fetchone()["n"] == 0


def test_the_hourly_cap_stops_new_accounts_only(anon, admin, mails, from_google):
    for i in range(accounts.SIGNUPS_PER_HOUR):
        admin.execute("insert into users (team_id, name, email) values (1, 'x', %s)", [f"p{i}@example.com"])
    assert _back(anon, _start(anon)).headers["location"] == "/sign-in?google=full"
    assert admin.execute("select count(*) as n from users where email = 'bo@gmail.com'").fetchone()["n"] == 0
    admin.execute("insert into users (team_id, name, email, google_sub, first_visit_done) "
                  "values (1, 'Bo', 'bo@gmail.com', 'g2', true)")
    assert _back(anon, _start(anon)).headers["location"] == "/home"


def test_unconfigured_google_refuses_plainly(anon, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")
    r = anon.get("/auth/google", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/sign-in?google=failed"


# People with no password: they close their account by typing their address, and count as signed up.

def test_a_google_only_person_deletes_by_typing_their_address(anon, admin, mails, from_google):
    _back(anon, _start(anon))
    r = anon.post("/api/account/delete", json={"email": " Bo@Gmail.com "})
    assert r.status_code == 200 and r.json()["scope"] == "team"
    assert admin.execute("select count(*) as n from users where email = 'bo@gmail.com'").fetchone()["n"] == 0


def test_a_wrong_address_deletes_nothing(anon, admin, mails, from_google):
    _back(anon, _start(anon))
    for body in ({"email": "x@y.z"}, {"email": ""}, {"password": "anything at all"}):
        r = anon.post("/api/account/delete", json=body)
        assert r.status_code == 403 and r.json()["detail"] == "That is not your account’s address."
    assert admin.execute("select count(*) as n from users where email = 'bo@gmail.com'").fetchone()["n"] == 1


def test_someone_with_a_password_still_confirms_with_it(anon, admin, mails, from_google):
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'Bo', 'bo@gmail.com', %s)",
                  [accounts.hash_password("correct horse battery")])
    admin.execute("insert into users (team_id, name, email, is_admin) values (1, 'Owner', 'o@example.com', true)")
    _back(anon, _start(anon))
    assert anon.post("/api/account/delete", json={"email": "bo@gmail.com"}).status_code == 403  # the address is not enough
    assert anon.post("/api/account/delete", json={"password": "correct horse battery"}).status_code == 200


def test_a_google_person_counts_as_active_and_signed_up(admin, data_dir):
    from classeur import admin_business

    accounts.google_sign_up(admin, "g2", "bo@gmail.com", "Bo")
    assert {r["email"]: r["state"] for r in accounts.list_accounts(admin)}["bo@gmail.com"] == "active"
    teams = admin_business.workspaces(admin, own_team=1)
    assert [(t["name"], t["signed_up"], t["signed_up_at"] is not None) for t in teams] == [("Bo", True, True)]


def test_linking_refused_comes_back_to_sign_in_with_its_reason(anon, admin, from_google):
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'C', 'c@hotel.example', 'x')")
    from_google.person = {"sub": "g1", "email": "c@hotel.example", "name": "C", "hd": ""}
    assert _back(anon, _start(anon)).headers["location"] == "/sign-in?google=link"
    assert anon.get("/api/session").status_code == 401
    from_google.person = {**from_google.person, "hd": "hotel.example"}  # a Workspace account vouches for its domain
    assert _back(anon, _start(anon)).headers["location"] == "/welcome"


def test_google_signup_is_closed_by_default_while_existing_users_sign_in(anon, admin, from_google, monkeypatch):
    monkeypatch.delenv("ALLOW_SIGNUPS", raising=False)
    assert _back(anon, _start(anon)).headers["location"] == "/sign-in?google=closed"
    assert admin.execute("select count(*) as n from users").fetchone()["n"] == 0
    admin.execute("insert into users (team_id, name, email, google_sub, first_visit_done) "
                  "values (1, 'Bo', 'bo@gmail.com', 'g2', true)")
    assert _back(anon, _start(anon)).headers["location"] == "/home"
