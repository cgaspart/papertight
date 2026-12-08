"""The landing page's sign-up: anyone gets an account from the link it emails. People who asked for an invite before
sign-up was open stay on the owner's waiting list until invited."""
import re

import psycopg
import pytest

from classeur import accounts, emails

PEOPLE = {"tab": "people"}


@pytest.fixture
def mails(monkeypatch):
    monkeypatch.setenv("ALLOW_SIGNUPS", "on")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("ADMIN_EMAIL", "owner@example.com")
    monkeypatch.delenv("PUBLIC_HOSTS", raising=False)
    calls = []
    monkeypatch.setattr(emails, "deliver", lambda *a, **k: calls.append((a, k)) or "sent")
    monkeypatch.setattr(emails, "can_send", lambda to, kind: True)
    return calls


def test_signups_are_invite_only_by_default(anon, admin, monkeypatch):
    monkeypatch.delenv("ALLOW_SIGNUPS", raising=False)
    cfg = anon.get("/api/auth/config")
    assert cfg.status_code == 200 and cfg.json()["signups_enabled"] is False
    r = anon.post("/api/signup", json={"email": "ana@hotel.example"})
    assert r.status_code == 403 and "invite-only" in r.json()["detail"].lower()
    assert admin.execute("select count(*) as n from users").fetchone()["n"] == 0


def _token(call) -> str:
    return call[1]["link"].rsplit("/", 1)[1]


def test_a_new_address_gets_an_account_it_opens_from_the_email(anon, admin, mails):
    assert anon.post("/api/signup?lang=fr", json={"email": " Ana@Hotel.example "}).status_code == 204
    (access, alert) = mails
    assert access[0] == ("access", "ana@hotel.example", "fr")
    assert alert[0] == ("signup_alert", "owner@example.com", "en") and alert[1]["email"] == "ana@hotel.example"
    token = _token(access)
    assert anon.get(f"/api/invite/{token}").json() == {"name": "", "email": "ana@hotel.example", "reset": False}
    # A password manager taking the name field for the username puts the address there: refused, the link stays good.
    filled = anon.post(f"/api/invite/{token}", json={"password": "correct horse battery", "name": "ana@hotel.example"})
    assert filled.status_code == 422 and filled.json()["detail"] == "Your name, not your email address."
    signed = anon.post(f"/api/invite/{token}", json={"password": "correct horse battery", "name": "Ana Morel"})
    assert signed.status_code == 200 and signed.json()["team"]["name"] == "Ana Morel"


def test_an_address_with_an_account_gets_a_reset_link_and_the_same_answer(anon, admin, mails):
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'C', 'c@example.com', 'x')")
    assert anon.post("/api/signup", json={"email": "C@example.com"}).status_code == 204
    assert [m[0] for m in mails] == [("reset", "c@example.com", "en")]
    assert admin.execute("select count(*) as n from users").fetchone()["n"] == 1


def test_signing_up_twice_makes_one_account(anon, admin, mails):
    for _ in range(2):
        anon.post("/api/signup", json={"email": "ana@hotel.example"})
    assert admin.execute("select count(*) as n from users where email = 'ana@hotel.example'").fetchone()["n"] == 1
    assert [m[0][0] for m in mails] == ["access", "signup_alert", "reset"]
    assert anon.get(f"/api/invite/{_token(mails[0])}").status_code == 404  # only the newest link works
    assert anon.get(f"/api/invite/{_token(mails[2])}").json()["reset"] is False


@pytest.mark.parametrize("bad", ["", "ana", "ana@hotel", "a b@hotel.example", "x" * 250 + "@hotel.example"])
def test_what_is_not_an_address_is_refused_in_a_sentence(anon, admin, mails, bad):
    answer = anon.post("/api/signup", json={"email": bad})
    assert answer.status_code == 422 and "email address" in answer.json()["detail"]
    assert mails == [] and admin.execute("select count(*) as n from users").fetchone()["n"] == 0


def test_no_account_is_made_when_no_email_can_go(anon, admin, mails, monkeypatch):
    monkeypatch.setattr(emails, "can_send", lambda to, kind: False)
    assert anon.post("/api/signup", json={"email": "ana@hotel.example"}).status_code == 204
    monkeypatch.delenv("RESEND_API_KEY")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setattr(emails, "can_send", lambda to, kind: True)
    assert anon.post("/api/signup", json={"email": "bo@hotel.example"}).status_code == 204
    assert mails == [] and admin.execute("select count(*) as n from users").fetchone()["n"] == 0


def test_a_flood_stops_at_the_hourly_cap(anon, admin, mails, monkeypatch):
    monkeypatch.setattr(accounts, "SIGNUPS_PER_HOUR", 2)
    for n in range(2):
        assert anon.post("/api/signup", json={"email": f"bot{n}@example.com"}).status_code == 204
    late = anon.post("/api/signup", json={"email": "ana@hotel.example"})
    assert late.status_code == 429 and "Try again" in late.json()["detail"]
    assert admin.execute("select count(*) as n from users").fetchone()["n"] == 2
    # An hour on, sign-up opens again.
    admin.execute("update users set created_at = now() - interval '61 minutes'")
    assert anon.post("/api/signup", json={"email": "ana@hotel.example"}).status_code == 204


@pytest.fixture(autouse=True)
def _fresh_window():
    from classeur import app as app_module
    app_module._net_signups.clear()


def test_one_network_cannot_fill_the_hour(anon, admin, mails, monkeypatch):
    from classeur import app as app_module
    monkeypatch.setattr(accounts, "SIGNUPS_PER_NET_HOUR", 2)
    monkeypatch.setattr(app_module, "_client_ip", lambda request: "203.0.113.7")
    for n in range(2):
        assert anon.post("/api/signup", json={"email": f"p{n}@example.com"}).status_code == 204
    assert anon.post("/api/signup", json={"email": "p3@example.com"}).status_code == 429
    monkeypatch.setattr(app_module, "_client_ip", lambda request: "198.51.100.4")  # another network is not held up
    assert anon.post("/api/signup", json={"email": "p4@example.com"}).status_code == 204


def test_ipv6_neighbours_share_one_limit_and_others_do_not(anon, admin, mails, monkeypatch):
    from classeur import app as app_module
    assert app_module._net_key("2001:db8:1:1::5") == app_module._net_key("2001:db8:1:1:ffff::9")
    assert app_module._net_key("2001:db8:1:2::5") != app_module._net_key("2001:db8:1:1::5")
    assert app_module._net_key("10.0.0.3") is None and app_module._net_key("testclient") is None


def test_the_global_cap_allows_a_launch_spike():
    assert accounts.SIGNUPS_PER_HOUR >= 300


def test_the_app_cannot_read_the_old_waiting_list(conn):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("select email from waitlist")


def _link(page: str) -> str:
    """The token of the invite link an admin page shows."""
    return re.search(r"/invite/([\w-]+)", page).group(1)


def _admin_csrf(owner_client) -> dict[str, str]:
    from classeur import admin_people
    return {"csrf": admin_people.csrf_token_for(owner_client.cookies.get("classeur_session"))}


def test_the_owner_sees_who_waits_until_they_are_invited(anon, owner_client, admin):
    for email in ("ana@hotel.example", "<b>x</b>@hotel.example"):
        admin.execute("insert into waitlist (email) values (%s)", [email])
    page = owner_client.get("/admin/telemetry", params=PEOPLE).text
    assert "Waiting for an invite" in page and 'data-waiting="ana@hotel.example"' in page
    assert "<b>x</b>" not in page  # an address is shown as text, whatever it holds
    invited = owner_client.post("/admin/people/invite", data={**_admin_csrf(owner_client), "email": "ana@hotel.example", "ask_name": "true"}).text
    assert "/invite/" in invited and 'data-waiting="ana@hotel.example"' not in invited
    assert [w["email"] for w in accounts.waiting(admin)] == ["<b>x</b>@hotel.example"]


def test_an_invite_from_the_list_asks_the_person_for_their_name(anon, owner_client, admin):
    admin.execute("insert into waitlist (email) values ('ana@hotel.example')")
    token = _link(owner_client.post("/admin/people/invite", data={**_admin_csrf(owner_client), "email": "ana@hotel.example", "ask_name": "true"}).text)
    assert anon.get(f"/api/invite/{token}").json() == {"name": "", "email": "ana@hotel.example", "reset": False}
    # Until then the owner's list shows them, and their team, by the address.
    assert admin.execute("select t.name from teams t join users u on u.team_id = t.id where u.email = 'ana@hotel.example'"
                         ).fetchone()["name"] == "ana@hotel.example"

    for name in (None, "   ", "x" * 121):
        body = {"password": "correct horse battery"} | ({} if name is None else {"name": name})
        refused = anon.post(f"/api/invite/{token}", json=body)
        assert refused.status_code == 422 and "name" in refused.json()["detail"].lower()
    assert anon.get(f"/api/invite/{token}").status_code == 200  # a refusal does not use the link up

    signed = anon.post(f"/api/invite/{token}", json={"password": "correct horse battery", "name": "  Ana   Morel "})
    assert signed.status_code == 200 and signed.json()["user"]["name"] == "Ana Morel"
    assert signed.json()["team"]["name"] == "Ana Morel"
    assert anon.get(f"/api/invite/{token}").status_code == 404


def test_a_name_the_owner_typed_is_not_the_persons_to_change(anon, owner_client, conn):
    token = _link(owner_client.post("/admin/people/invite", data={**_admin_csrf(owner_client), "name": "Bo", "email": "bo@example.com"}).text)
    assert anon.get(f"/api/invite/{token}").json()["name"] == "Bo"
    signed = anon.post(f"/api/invite/{token}", json={"password": "correct horse battery", "name": "Mallory"})
    assert signed.status_code == 200 and signed.json()["user"]["name"] == "Bo"
    # The app's login names only the nameless: not through the function, not by hand.
    conn.execute("select name_invited(%s, 'Mallory')", [signed.json()["user"]["id"]])
    assert conn.execute("select name from users where email = 'bo@example.com'").fetchone()["name"] == "Bo"
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update users set name = 'Mallory' where email = 'bo@example.com'")


def test_the_main_invite_form_still_needs_a_name(owner_client):
    assert "needs a name" in owner_client.post("/admin/people/invite", data={**_admin_csrf(owner_client), "name": "", "email": "x@example.com"}).text


def test_a_guest_never_sees_the_list(admin, client):
    admin.execute("insert into waitlist (email) values ('ana@hotel.example')")
    assert client.get("/admin/telemetry", params=PEOPLE).status_code == 404
