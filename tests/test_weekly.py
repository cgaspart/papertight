"""Weekly email: saved language, opt-out switch, team isolation, content, rendering, and send loop."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from classeur import emails, mail_out
from classeur.identity import save_me
from classeur.resolve import resolve_all
from tests.helpers import ME, extracted, invoice_answer

PARIS = ZoneInfo("Europe/Paris")


def test_the_session_saves_the_language_cookie(client, admin):
    client.cookies.set("papertight_lang", "fr")
    client.get("/api/session")
    assert admin.execute("select lang from users where email = 'camille@example.com'").fetchone()["lang"] == "fr"


def test_the_weekly_email_switch(client, admin):
    assert client.get("/api/session").json()["weekly_email"] is True
    assert client.put("/api/account/weekly-email", json={"on": False}).json()["weekly_email"] is False
    assert admin.execute("select weekly_email from users where email = 'camille@example.com'").fetchone()["weekly_email"] is False


def test_the_summary_email_is_monthly_unless_weekly_is_picked(client, admin):
    assert client.get("/api/session").json()["digest_every"] == "month"
    fresh = client.put("/api/account/weekly-email", json={"on": True, "every": "week"}).json()
    assert (fresh["weekly_email"], fresh["digest_every"]) == (True, "week")
    fresh = client.put("/api/account/weekly-email", json={"on": False}).json()
    assert (fresh["weekly_email"], fresh["digest_every"]) == (False, "week")  # off keeps the rhythm for next time
    assert client.put("/api/account/weekly-email", json={"on": True, "every": "day"}).status_code == 422


def test_weekly_tables_keep_to_their_team(conn, conn2):
    conn.execute("insert into dismissals (kind, fact_key) values ('done', 'doc:x:fact:y:0')")
    assert conn2.execute("select count(*) as n from dismissals").fetchone()["n"] == 0


_SAMPLE = {
    "this_week": [{
        "line": 1, "key": "doc:abc:fact:1:0", "day": "2026-12-03",
        "title": "Notice deadline, hosting contract", "who": "Hosting Co GmbH", "document_id": 31,
    }],
    "missing": [{
        "line": 2,
        "series": {"kind": "invoice", "direction": "received", "own": None,
                   "party": {"kind": "company", "is_me": False, "match_keys": [], "names": ["hosting co"], "display_name": "Hosting Co GmbH"}},
        "name": "Hosting Co GmbH",
        "months": ["2026-06", "2026-07"],
    }],
    "missing_more": 0,
    "waiting": [],
    "waiting_more": 0,
}

_LINKS = {
    "app": "https://docs.example.test/home",
    "upload": "https://docs.example.test/home",
    "unlock": "https://docs.example.test/me?source=weekly_email",
    "unsubscribe": "https://docs.example.test/w/unsub-tok",
    "done:1": "https://docs.example.test/w/done-1",
    "wasnt:2": "https://docs.example.test/w/wasnt-2",
    "ended:2": "https://docs.example.test/w/ended-2",
}


def test_subject_counts_what_is_there():
    from classeur import weekly
    subject, text, html = weekly.render(_SAMPLE, "en", name="Camille", paid=True, links=_LINKS)
    assert subject == "Your week: 1 deadline, 2 missing invoices"
    assert "Hosting Co GmbH" in text and "June and July" in text and _LINKS["wasnt:2"] in html
    assert "Thu 3 Dec" in text and _LINKS["done:1"] in html and _LINKS["ended:2"] in html
    assert "\u2014" not in subject + text + html


def test_free_footer_offers_the_upgrade():
    from classeur import weekly
    _, text, html = weekly.render(_SAMPLE, "en", name="Camille", paid=False, links=_LINKS)
    assert ">Your week</h1>" in html and "Thu 3 Dec Notice deadline" in html  # the title, and the inbox preview line
    assert "On Essential, just reply to this email with the files" in text and _LINKS["unlock"] in html


def test_french():
    from classeur import weekly
    subject, text, html = weekly.render(_SAMPLE, "fr", name="Camille", paid=True, links=_LINKS)
    assert subject.startswith("Votre semaine") and "juin et juillet" in text
    assert "jeu. 3 déc." in text
    assert "\u2014" not in subject + text + html


def test_a_gap_is_asked_twice_at_most(conn, admin):
    from classeur import weekly
    save_me(conn, ME)
    us = {"name": "Atelier Exemple SARL"}
    hosting = {"name": "Hosting Co GmbH", "identifiers": {"vat": ["DE123456789"]}}
    for m in (2, 3, 4, 5, 8, 9, 10):
        inv = invoice_answer(hosting, us, gross=61.92, number=f"H-{m}", when=f"2026-{m:02d}-02")
        inv["facts"] = []
        extracted(conn, inv, filename=f"h{m}.pdf")
    resolve_all(conn)

    user_id = admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'c@example.com', 'x') returning id"
    ).fetchone()["id"]
    today = date(2026, 11, 30)
    first = weekly.content_for(conn, user_id, today, "en")
    assert first["missing"][0]["months"] == ["2026-06", "2026-07"]

    # Record two earlier sent weekly emails listing June (only June in both).
    series = first["missing"][0]["series"]
    earlier = {"this_week": [], "missing": [{"line": 1, "series": series, "name": "Hosting Co GmbH", "months": ["2026-06"]}], "waiting": []}
    for wk in (date(2026, 11, 16), date(2026, 11, 23)):
        admin.execute(
            "insert into weekly_emails (team_id, user_id, week, status, content) values (1, %s, %s, 'sent', %s)",
            [user_id, wk, Jsonb(earlier)],
        )

    second = weekly.content_for(conn, user_id, today, "en")
    assert second["missing"][0]["months"] == ["2026-07"]


def test_nothing_to_say_is_empty(conn, admin):
    from classeur import weekly
    user_id = admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'c@example.com', 'x') returning id"
    ).fetchone()["id"]
    content = weekly.content_for(conn, user_id, date(2026, 11, 30), "en")
    assert weekly.is_empty(content) is True


def _seed_weekly_gap(conn):
    save_me(conn, ME)
    us = {"name": "Atelier Exemple SARL"}
    hosting = {"name": "Hosting Co GmbH", "identifiers": {"vat": ["DE123456789"]}}
    for m in (2, 3, 4, 5, 8, 9, 10):
        inv = invoice_answer(hosting, us, gross=61.92, number=f"H-{m}", when=f"2026-{m:02d}-02")
        inv["facts"] = []
        extracted(conn, inv, filename=f"h{m}.pdf")
    resolve_all(conn)


def test_week_of():
    from classeur import weekly
    assert weekly.week_of(datetime(2026, 11, 30, 6, 59, tzinfo=PARIS)) is None
    assert weekly.week_of(datetime(2026, 11, 30, 7, 0, tzinfo=PARIS)) == date(2026, 11, 30)
    assert weekly.week_of(datetime(2026, 12, 3, 23, 59, tzinfo=PARIS)) == date(2026, 11, 30)
    assert weekly.week_of(datetime(2026, 12, 4, 0, 1, tzinfo=PARIS)) is None


def test_one_email_per_person_and_week(admin, conn, monkeypatch):
    from classeur import weekly
    _seed_weekly_gap(conn)
    admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'camille@example.com', 'x')"
    )
    monkeypatch.setenv("WEEKLY_EMAIL_TEAMS", "1")
    admin.execute("update users set digest_every = 'week'")  # monthly is the default
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("BILLING_ENABLED", "off")
    monkeypatch.delenv("MAIL_IN_DOMAIN", raising=False)
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda to, subject, text, html=None, **kw: sent.append((to, subject, text, kw)) or "re_1")

    monday = datetime(2026, 11, 30, 7, 5, tzinfo=PARIS)
    assert weekly.send_due(monday) == {"sent": 1, "empty": 0, "limited": 0, "failed": 0}
    assert weekly.send_due(monday) == {"sent": 0, "empty": 0, "limited": 0, "failed": 0}
    assert len(sent) == 1
    rows = admin.execute("select status, resend_id, message_id from weekly_emails").fetchall()
    assert len(rows) == 1 and rows[0]["status"] == "sent" and rows[0]["resend_id"] == "re_1"
    assert rows[0]["message_id"].startswith("<weekly-")


def test_only_teams_in_weekly_email_teams(admin, conn, monkeypatch):
    from classeur import weekly
    _seed_weekly_gap(conn)
    admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'camille@example.com', 'x')"
    )
    monkeypatch.setenv("WEEKLY_EMAIL_TEAMS", "")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("BILLING_ENABLED", "off")
    monkeypatch.delenv("MAIL_IN_DOMAIN", raising=False)
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda *a, **kw: sent.append(a) or "re_1")
    assert weekly.send_due(datetime(2026, 11, 30, 7, 5, tzinfo=PARIS)) == {"sent": 0, "empty": 0, "limited": 0, "failed": 0}
    assert sent == []
    monkeypatch.setenv("WEEKLY_EMAIL_TEAMS", "4, 7")
    assert weekly.weekly_email_teams() == [4, 7]
    assert weekly.send_due(datetime(2026, 12, 7, 7, 5, tzinfo=PARIS))["sent"] == 0  # team 1 isn't listed
    monkeypatch.setenv("WEEKLY_EMAIL_TEAMS", "all")
    assert weekly.send_due(datetime(2026, 12, 7, 7, 5, tzinfo=PARIS))["sent"] == 1  # every team; the month's first Monday
    assert len(sent) == 1


def test_paid_gets_the_tagged_reply_to(admin, conn, monkeypatch):
    from classeur import weekly
    _seed_weekly_gap(conn)
    user = admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'camille@example.com', 'x') returning id, mail_in"
    ).fetchone()
    admin.execute("update teams set plan_override = 'essential' where id = 1")
    monkeypatch.setenv("WEEKLY_EMAIL_TEAMS", "1")
    admin.execute("update users set digest_every = 'week'")  # monthly is the default
    monkeypatch.setenv("BILLING_ENABLED", "on")
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    seen = []
    monkeypatch.setattr(mail_out, "send", lambda to, subject, text, html=None, **kw: seen.append((to, text, kw)) or "re_2")

    assert weekly.send_due(datetime(2026, 11, 30, 7, 5, tzinfo=PARIS))["sent"] == 1
    row = admin.execute("select id from weekly_emails where user_id = %s", [user["id"]]).fetchone()
    to, text, kw = seen[0]
    assert to == "camille@example.com"
    assert kw["reply_to"] == f"{user['mail_in']}+w{row['id']}@in.example"
    assert kw["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "Reply with the files" in text


def test_free_has_no_reply_to(admin, conn, monkeypatch):
    from classeur import weekly
    _seed_weekly_gap(conn)
    admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'camille@example.com', 'x')"
    )
    monkeypatch.setenv("WEEKLY_EMAIL_TEAMS", "1")
    admin.execute("update users set digest_every = 'week'")  # monthly is the default
    monkeypatch.setenv("BILLING_ENABLED", "on")
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    seen = []
    monkeypatch.setattr(mail_out, "send", lambda to, subject, text, html=None, **kw: seen.append((to, text, kw)) or "re_3")

    assert weekly.send_due(datetime(2026, 11, 30, 7, 5, tzinfo=PARIS))["sent"] == 1
    _, text, kw = seen[0]
    assert "reply_to" not in kw
    assert "On Essential, just reply to this email with the files" in text
    assert "/account?source=weekly_email" in text


def test_empty_week_is_not_sent(admin, conn, monkeypatch):
    from classeur import weekly
    conn.execute("insert into documents (sha256, filename) values ('only-one', 'one.pdf')")
    admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'camille@example.com', 'x')"
    )
    monkeypatch.setenv("WEEKLY_EMAIL_TEAMS", "1")
    admin.execute("update users set digest_every = 'week'")  # monthly is the default
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda *a, **kw: sent.append(a) or "re_4")

    assert weekly.send_due(datetime(2026, 11, 30, 7, 5, tzinfo=PARIS)) == {"sent": 0, "empty": 1, "limited": 0, "failed": 0}
    assert sent == []
    assert admin.execute("select status from weekly_emails").fetchone()["status"] == "empty"


def test_switched_off_or_never_signed_in(admin, conn, monkeypatch):
    from classeur import weekly
    _seed_weekly_gap(conn)
    admin.execute(
        "insert into users (team_id, name, email, password_hash, weekly_email) values (1, 'Off', 'off@example.com', 'x', false)"
    )
    admin.execute(
        "insert into users (team_id, name, email) values (1, 'Invited', 'inv@example.com')"
    )
    monkeypatch.setenv("WEEKLY_EMAIL_TEAMS", "1")
    admin.execute("update users set digest_every = 'week'")  # monthly is the default
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda *a, **kw: sent.append(a) or "re_5")

    assert weekly.send_due(datetime(2026, 11, 30, 7, 5, tzinfo=PARIS)) == {"sent": 0, "empty": 0, "limited": 0, "failed": 0}
    assert sent == []
    assert admin.execute("select count(*) as n from weekly_emails").fetchone()["n"] == 0


def test_limited_is_retried_until_thursday(admin, conn, monkeypatch):
    from classeur import weekly
    _seed_weekly_gap(conn)
    admin.execute(
        "insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'camille@example.com', 'x')"
    )
    monkeypatch.setenv("WEEKLY_EMAIL_TEAMS", "1")
    admin.execute("update users set digest_every = 'week'")  # monthly is the default
    answers = iter([("limited", None), ("limited", None), ("sent", "re_wed")])
    monkeypatch.setattr(emails, "send_logged_with_id", lambda *a, **kw: next(answers))

    monday_0705 = datetime(2026, 11, 30, 7, 5, tzinfo=PARIS)
    assert weekly.send_due(monday_0705) == {"sent": 0, "empty": 0, "limited": 1, "failed": 0}
    assert admin.execute("select status, attempts from weekly_emails").fetchone() == {"status": "limited", "attempts": 1}
    # Repeated 10-minute ticks on Monday must NOT burn attempts on the same Paris day.
    for mins in (15, 25, 35, 45, 55):
        assert weekly.send_due(datetime(2026, 11, 30, 7, mins, tzinfo=PARIS)) == {"sent": 0, "empty": 0, "limited": 0, "failed": 0}
    assert admin.execute("select status, attempts from weekly_emails").fetchone() == {"status": "limited", "attempts": 1}
    # Tuesday retries once; still limited -> tries again Wednesday and succeeds.
    assert weekly.send_due(datetime(2026, 12, 1, 7, 5, tzinfo=PARIS)) == {"sent": 0, "empty": 0, "limited": 1, "failed": 0}
    assert weekly.send_due(datetime(2026, 12, 1, 14, 0, tzinfo=PARIS)) == {"sent": 0, "empty": 0, "limited": 0, "failed": 0}
    assert weekly.send_due(datetime(2026, 12, 2, 7, 5, tzinfo=PARIS)) == {"sent": 1, "empty": 0, "limited": 0, "failed": 0}
    assert admin.execute("select status, attempts, resend_id from weekly_emails").fetchone() == {
        "status": "sent", "attempts": 3, "resend_id": "re_wed",
    }


def test_app_role_cannot_write_weekly_emails_or_read_action_tokens(conn):
    import psycopg
    import pytest
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("select * from action_tokens")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("insert into weekly_emails (user_id, week) values (1, '2026-11-30')")


def test_weekly_footer_says_no_one_sees_documents():
    from classeur import weekly
    for lang, line in (("en", "Read automatically. No one at papertight sees your documents."),
                       ("fr", "Lu automatiquement. Personne chez papertight ne voit vos documents.")):
        _, text, html = weekly.render(_SAMPLE, lang, name="Camille", paid=False, links=_LINKS)
        assert line in text and line in html and "- papertight" in text


def test_first_monday_after():
    from classeur import weekly
    assert weekly.first_monday_after(date(2026, 11, 30)) == date(2026, 12, 7)
    assert weekly.first_monday_after(date(2026, 12, 7)) == date(2027, 1, 4)
    assert weekly.first_monday_after(date(2026, 5, 4)) == date(2026, 6, 1)  # the 1st is a Monday


def test_monthly_render():
    from classeur import weekly
    subject, text, html = weekly.render(_SAMPLE, "en", name="Camille", paid=True, links=_LINKS, monthly=True)
    assert subject == "Your month: 1 deadline, 2 missing invoices" and ">Your month</h1>" in html
    assert "COMING UP" in text and "THIS WEEK" not in text and "Your monthly email from papertight." in html
    subject, text, html = weekly.render(_SAMPLE, "fr", name="Camille", paid=True, links=_LINKS, monthly=True)
    assert subject.startswith("Votre mois\u00a0:") and "À VENIR" in text and "mensuel" in html


def test_monthly_goes_on_the_first_monday_only(admin, conn, monkeypatch):
    from classeur import weekly
    _seed_weekly_gap(conn)
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'Camille', 'camille@example.com', 'x')")
    monkeypatch.setenv("WEEKLY_EMAIL_TEAMS", "1")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("BILLING_ENABLED", "off")
    monkeypatch.delenv("MAIL_IN_DOMAIN", raising=False)
    sent = []
    monkeypatch.setattr(mail_out, "send", lambda to, subject, text, html=None, **kw: sent.append(subject) or "re_1")
    seen = []
    monkeypatch.setattr(weekly, "content_for", lambda *a, **kw: seen.append(a[-1]) or _SAMPLE)

    none = {"sent": 0, "empty": 0, "limited": 0, "failed": 0}
    assert weekly.send_due(datetime(2026, 11, 30, 7, 5, tzinfo=PARIS)) == none  # the 30th: not a first Monday
    assert weekly.send_due(datetime(2026, 12, 7, 7, 5, tzinfo=PARIS)) == {**none, "sent": 1}
    assert weekly.send_due(datetime(2026, 12, 14, 7, 5, tzinfo=PARIS)) == none
    assert sent == ["Your month: 1 deadline, 2 missing invoices"]
    assert seen == [28]  # its dates run to the next one, Monday 4 January
