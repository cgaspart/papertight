from datetime import timedelta
import pytest
from classeur import accounts, emails

@pytest.fixture
def mails(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    calls = []
    monkeypatch.setattr(emails, "deliver", lambda *a, **k: calls.append((a, k)) or "sent")
    monkeypatch.setattr(emails, "can_send", lambda to, kind: True)
    return calls

def token_of(call):
    return call[1]["link"].rsplit("/", 1)[1]

def test_forgot_answers_the_same_for_unknown_and_known(anon, admin, mails):
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'C', 'c@example.com', 'x')")
    assert anon.post("/api/password/forgot", json={"email": "nobody@example.com"}).status_code == 204
    assert mails == []
    r = anon.post("/api/password/forgot", json={"email": " C@Example.com "}, headers={"Accept-Language": "fr"})
    assert r.status_code == 204 and mails[0][0] == ("reset", "c@example.com", "fr")

def test_reset_link_lasts_an_hour_and_only_the_newest_works(anon, admin, mails):
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'C', 'c@example.com', 'x')")
    for _ in range(2):
        anon.post("/api/password/forgot", json={"email": "c@example.com"})
    first, second = token_of(mails[0]), token_of(mails[1])
    assert anon.get(f"/api/invite/{first}").status_code == 404
    assert anon.get(f"/api/invite/{second}").json()["reset"] is True
    left = admin.execute("select expires_at - now() as d from invites").fetchone()["d"]
    assert timedelta(minutes=55) < left <= timedelta(hours=1)

def test_a_limited_address_keeps_its_last_link(anon, admin, mails, monkeypatch):
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'C', 'c@example.com', 'x')")
    anon.post("/api/password/forgot", json={"email": "c@example.com"})
    monkeypatch.setattr(emails, "can_send", lambda to, kind: False)
    anon.post("/api/password/forgot", json={"email": "c@example.com"})
    assert len(mails) == 1 and anon.get(f"/api/invite/{token_of(mails[0])}").status_code == 200

def test_a_stack_that_cannot_send_keeps_the_working_link(anon, admin, mails, monkeypatch):
    uid = admin.execute("insert into users (team_id, name, email) values (1, 'C', 'c@example.com') returning id").fetchone()["id"]
    token = accounts._new_invite(admin, uid)
    monkeypatch.delenv("RESEND_API_KEY")
    anon.post("/api/password/forgot", json={"email": "c@example.com"})
    assert mails == [] and anon.get(f"/api/invite/{token}").status_code == 200


def test_a_never_activated_person_keeps_the_14_day_link(anon, admin, mails):
    admin.execute("insert into users (team_id, name, email) values (1, 'C', 'c@example.com')")
    anon.post("/api/password/forgot", json={"email": "c@example.com"})
    left = admin.execute("select expires_at - now() as d from invites").fetchone()["d"]
    assert timedelta(days=13) < left <= timedelta(days=14)


def test_using_the_reset_link_sets_the_password_and_signs_in(anon, admin, mails):
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'C', 'c@example.com', 'x')")
    anon.post("/api/password/forgot", json={"email": "c@example.com"})
    r = anon.post(f"/api/invite/{token_of(mails[0])}", json={"password": "a new long password"})
    assert r.status_code == 200
    assert anon.post("/api/login", json={"email": "c@example.com", "password": "a new long password"}).status_code == 200

def test_forgot_refuses_what_is_not_an_address(anon, mails):
    assert anon.post("/api/password/forgot", json={"email": "nope"}).status_code == 422
