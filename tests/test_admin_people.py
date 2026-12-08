"""The admin page's People tab: invite, a fresh link, remove, and what each person costs."""
from datetime import timedelta

import pytest

from classeur import admin_people, telemetry, telemetry_store

PEOPLE = {"tab": "people"}


def _csrf(client) -> dict[str, str]:
    return {"csrf": admin_people.csrf_token_for(client.cookies.get("classeur_session"))}


def test_people_tab_is_the_owners_only(anon, client, owner_client):
    for visitor in (anon, client):
        for path in ("/admin/people/invite", "/admin/people/link", "/admin/people/remove"):
            assert visitor.post(path, data={"name": "X", "email": "x@example.com"}).status_code == 404
        assert visitor.get("/admin/telemetry", params=PEOPLE).status_code == 404
    assert "owner@example.com" in owner_client.get("/admin/telemetry", params=PEOPLE).text
    # Missing or wrong CSRF token on privileged admin people forms is refused.
    assert owner_client.post("/admin/people/invite", data={"name": "X", "email": "x@example.com"}).status_code == 403
    assert owner_client.post("/admin/people/link", data={"email": "owner@example.com", "csrf": "wrong"}).status_code == 403


def test_invite_shows_the_link_once_and_lists_the_person(owner_client, admin, monkeypatch):
    monkeypatch.setenv("PUBLIC_HOSTS", "example.test")
    page = owner_client.post("/admin/people/invite", data={**_csrf(owner_client), "name": "Ana", "email": "Ana@Hotel.example"})
    assert page.status_code == 200 and "https://example.test/invite/" in page.text and "ana@hotel.example" in page.text
    assert admin.execute("select is_admin from users where email = 'ana@hotel.example'").fetchone() == {"is_admin": False}
    assert "/invite/" not in owner_client.get("/admin/telemetry", params=PEOPLE).text


def test_an_admin_invite_joins_the_owners_team(owner_client, admin):
    owner_client.post("/admin/people/invite", data={**_csrf(owner_client), "name": "Bo", "email": "bo@example.com", "admin": "on"})
    assert admin.execute("select team_id, is_admin from users where email = 'bo@example.com'").fetchone() == \
        {"team_id": 1, "is_admin": True}


def test_a_fresh_link(owner_client, client):
    page = owner_client.post("/admin/people/link", data={**_csrf(owner_client), "email": "camille@example.com"})
    assert page.status_code == 200 and "/invite/" in page.text
    assert "Nobody has the address" in owner_client.post("/admin/people/link", data={**_csrf(owner_client), "email": "no@example.com"}).text


def test_an_address_that_already_has_an_account_is_a_sentence(owner_client):
    page = owner_client.post("/admin/people/invite", data={**_csrf(owner_client), "name": "Owner", "email": "owner@example.com"})
    assert page.status_code == 200 and "already has an account" in page.text


def test_remove_needs_the_name_and_never_the_owners_team(owner_client, admin, conn2):
    assert "own team" in owner_client.post("/admin/people/remove", data={**_csrf(owner_client), "team": 1, "typed_name": "Team 1"}).text
    assert "does not match" in owner_client.post("/admin/people/remove", data={**_csrf(owner_client), "team": 2, "typed_name": "Tem 2"}).text
    assert admin.execute("select count(*) as n from teams where id = 2").fetchone()["n"] == 1
    assert "Removed Team 2" in owner_client.post("/admin/people/remove", data={**_csrf(owner_client), "team": 2, "typed_name": "Team 2"}).text
    assert admin.execute("select count(*) as n from teams where id = 2").fetchone()["n"] == 0


def test_costs_per_person_split_the_gpu_by_pages(data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_TELEMETRY", "on")
    telemetry.record("chat.model_finished", team_id=2, user_id=5, cost=0.012)
    telemetry.record("extract.model_finished", team_id=2, cost=0.03)
    telemetry.record("ocr.read", team_id=2, pages=30)
    telemetry.record("ocr.read", team_id=1, pages=10)
    telemetry.record("auth.signed_in", team_id=2, user_id=5)
    usage = telemetry_store.usage_by_team(telemetry_store.now() - timedelta(days=1))
    assert usage[2]["chat"] == pytest.approx(0.012) and usage[2]["gpu_pages"] == 30 and usage[2]["last_sign_in"]
    people = [{"team": 1, "user_id": 1, "name": "Owner"}, {"team": 2, "user_id": 5, "name": "Ana"},
              {"team": 2, "user_id": 6, "name": "Ana's colleague"}]
    rows = admin_people.rows(people, usage, gpu_cost=0.40)
    assert rows[1]["gpu"] == pytest.approx(0.30) and rows[1]["total"] == pytest.approx(0.342)
    assert rows[0]["gpu"] == pytest.approx(0.10) and rows[0]["total"] == pytest.approx(0.10)
    assert rows[2].get("total") is None  # a team's costs show once, on its first person


def test_no_telemetry_yet_costs_nothing(data_dir):
    assert telemetry_store.usage_by_team(telemetry_store.now() - timedelta(days=1)) == {}
    assert admin_people.rows([{"team": 1, "user_id": 1, "name": "Owner"}], {}, gpu_cost=0.0)[0]["total"] == 0


def test_the_people_forms_post_with_their_origin(owner_client):
    # With Referrer-Policy: no-referrer a browser posts the page's forms with "Origin: null", which the cross-site
    # guard refuses (seen in Chromium on 2026-11-25). same-origin still sends no referrer to any other site.
    page = owner_client.get("/admin/telemetry", params=PEOPLE)
    assert page.headers["referrer-policy"] == "same-origin"
    posted = owner_client.post("/admin/people/link", data={**_csrf(owner_client), "email": "owner@example.com"},
                               headers={"origin": "http://localhost", "sec-fetch-site": "same-origin"})
    assert posted.status_code == 200 and "/invite/" in posted.text


def test_invite_emails_the_link_and_still_shows_it(owner_client, monkeypatch):
    calls = []
    monkeypatch.setattr("classeur.emails.deliver", lambda *a, **k: calls.append((a, k)) or "sent")
    page = owner_client.post("/admin/people/invite", data={**_csrf(owner_client), "name": "Sam", "email": "Sam@Example.com", "lang": "en"}).text
    (kind, to, lang), values = calls[0]
    assert (kind, to, lang, values["name"]) == ("access", "sam@example.com", "en", "Sam")
    assert "Emailed to sam@example.com" in page and values["link"] in page


def test_invite_email_links_to_the_first_public_host(owner_client, monkeypatch):
    monkeypatch.setenv("PUBLIC_HOSTS", "stage.example,other.example")
    calls = []
    monkeypatch.setattr("classeur.emails.deliver", lambda *a, **k: calls.append(k) or "sent")
    owner_client.post("/admin/people/invite", data={**_csrf(owner_client), "name": "Sam", "email": "sam@example.com"})
    assert calls[0]["link"].startswith("https://stage.example/invite/")


def test_unsent_invite_says_why(owner_client, monkeypatch):
    monkeypatch.setattr("classeur.emails.deliver", lambda *a, **k: "off")
    page = owner_client.post("/admin/people/invite", data={**_csrf(owner_client), "name": "Sam", "email": "sam@example.com"}).text
    assert "Not emailed: RESEND_API_KEY is not set" in page and "/invite/" in page


def test_waiting_list_invite_and_new_link_use_the_chosen_language(owner_client, admin, monkeypatch):
    calls = []
    monkeypatch.setattr("classeur.emails.deliver", lambda *a, **k: calls.append(a) or "sent")
    owner_client.post("/admin/people/invite", data={**_csrf(owner_client), "email": "w@b.co", "ask_name": "true", "lang": "fr"})
    owner_client.post("/admin/people/link", data={**_csrf(owner_client), "email": "w@b.co", "lang": "en"})
    assert [a[2] for a in calls] == ["fr", "en"]
