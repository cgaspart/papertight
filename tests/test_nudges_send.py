"""Nudge emails: the sending loop (classeur.nudges.send_due) and the unsubscribe link."""
import threading
import time as clock
from datetime import UTC, datetime, time, timedelta
from urllib.parse import urlparse

import pytest

from classeur import accounts, emails, nudges, telemetry, weekly, weekly_actions
from tests.helpers import doc_with
from tests.test_nudges_due import NOW, PARIS, TODAY, _fact, _sent, _user

NONE = {"sent": 0, "limited": 0, "failed": 0}


@pytest.fixture
def outbox(monkeypatch):
    """Every email send_due hands to emails.send_logged_with_id, which answers ("sent", "re_<n>")."""
    calls = []

    def fake(kind, to, subject, text, html, **extra):
        calls.append({"kind": kind, "to": to, "subject": subject, "text": text, "extra": extra})
        return "sent", f"re_{len(calls)}"

    monkeypatch.setattr(emails, "send_logged_with_id", fake)
    monkeypatch.setenv("NUDGE_EMAIL_TEAMS", "1")
    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example")
    return calls


def _rows(admin):
    return admin.execute("select * from nudge_emails order by id").fetchall()


def test_off_when_no_teams_enabled(admin, outbox, monkeypatch):
    _user(admin)
    for raw in ("", " "):
        monkeypatch.setenv("NUDGE_EMAIL_TEAMS", raw)
        assert nudges.teams_enabled() == []
        assert nudges.send_due(NOW) == NONE
    monkeypatch.delenv("NUDGE_EMAIL_TEAMS")
    assert nudges.send_due(NOW) == NONE
    monkeypatch.setenv("NUDGE_EMAIL_TEAMS", "2, 3")  # another team's list
    assert nudges.teams_enabled() == [2, 3]
    assert nudges.send_due(NOW) == NONE
    assert outbox == [] and _rows(admin) == []
    monkeypatch.setenv("NUDGE_EMAIL_TEAMS", "all")
    assert nudges.teams_enabled() == "all"
    assert nudges.send_due(NOW)["sent"] == 1


# 15:00 Paris in UTC: 14:00 in winter (CET), 13:00 in summer (CEST).
@pytest.mark.parametrize("opens", [datetime(2026, 12, 8, 14, 0, tzinfo=UTC), datetime(2027, 7, 6, 13, 0, tzinfo=UTC)])
def test_sends_only_between_15_and_18_paris(admin, outbox, opens):
    _user(admin, created=opens - timedelta(days=30))
    assert nudges.send_due(opens - timedelta(minutes=1)) == NONE  # 14:59
    assert nudges.send_due(opens + timedelta(hours=3)) == NONE  # 18:00
    assert outbox == []
    assert nudges.send_due(opens) == {**NONE, "sent": 1}  # 15:00
    assert [(r["email"], r["sent_at"]) for r in _rows(admin)] == [("1a", opens)]


def test_filed_confirmation_goes_out_at_night(admin, conn, outbox):
    night = datetime(2026, 12, 2, 3, 0, tzinfo=PARIS)
    user = _user(admin, last_seen=night - timedelta(minutes=5))  # using the app right now: a confirmation still goes
    doc = conn.execute("insert into documents (sha256, filename) values ('a', 'bail.pdf') returning id").fetchone()["id"]
    admin.execute("""insert into nudge_emails (team_id, user_id, email, dedupe_key, document_id, status)
                     values (1, %s, 'filed', %s, %s, 'queued')""", [user["id"], f"filed:{doc}", doc])

    assert nudges.send_due(night) == {**NONE, "sent": 1}  # the 1a this person is due waits for 15:00
    (mail,) = outbox
    (row,) = _rows(admin)
    assert mail["to"] == "camille@example.com" and mail["kind"] == "nudge" and "bail.pdf" in mail["subject"]
    assert f"/documents/{doc}" in mail["text"]
    assert mail["extra"]["headers"]["Message-ID"] == f"<nudge-{row['id']}@in.example>"
    assert mail["extra"]["idempotency_key"] == f"nudge-{row['id']}"
    assert "reply_to" not in mail["extra"]  # replies go to support@
    assert row["status"] == "sent" and row["sent_at"] == night and row["attempts"] == 1
    assert nudges.send_due(night + timedelta(minutes=10)) == NONE


def test_headers_reply_to_and_idempotency(admin, outbox, monkeypatch):
    seen = []
    monkeypatch.setattr(telemetry, "record", lambda event, **kw: seen.append((event, kw)))
    user = _user(admin)
    assert nudges.send_due(NOW) == {**NONE, "sent": 1}
    (mail,) = outbox
    (row,) = _rows(admin)
    n = row["id"]
    extra = mail["extra"]
    assert mail["kind"] == "nudge" and mail["to"] == "camille@example.com"
    assert extra["idempotency_key"] == f"nudge-{n}"
    assert extra["reply_to"] == nudges.reply_address(user["mail_in"], n) == f"{user['mail_in']}+n{n}@in.example"
    headers = extra["headers"]
    assert headers["Message-ID"] == f"<nudge-{n}@in.example>"
    assert headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    one_click = headers["List-Unsubscribe"].strip("<>")
    token = one_click.rsplit("/", 1)[1]
    assert one_click == weekly_actions.unsubscribe_url(token)
    assert weekly_actions.action_link(token) in mail["text"]  # the footer's link, the same one-use token
    assert (row["email"], row["dedupe_key"], row["status"], row["sent_at"]) == ("1a", "1a", "sent", NOW)
    assert (row["resend_id"], row["message_id"], row["subject"]) == ("re_1", f"<nudge-{n}@in.example>",
                                                                     mail["subject"])
    assert ("nudge.sent", {"nudge": "1a"}) in seen


def test_same_email_never_twice_even_if_two_loops_run(admin, outbox, monkeypatch):
    _user(admin)
    slow = emails.send_logged_with_id

    def slow_send(*a, **kw):
        clock.sleep(0.3)  # the other loop runs meanwhile
        return slow(*a, **kw)

    monkeypatch.setattr(emails, "send_logged_with_id", slow_send)
    loops = [threading.Thread(target=nudges.send_due, args=(NOW,)) for _ in range(2)]
    for loop in loops:
        loop.start()
    for loop in loops:
        loop.join()
    assert nudges.send_due(NOW) == NONE
    assert len(outbox) == 1 and len(_rows(admin)) == 1


def test_a_sending_row_waits_15_minutes_before_another_try(admin, outbox):
    user = _user(admin)
    admin.execute("""insert into nudge_emails (team_id, user_id, email, dedupe_key, status, attempts, last_attempt_at)
                     values (1, %s, '1a', '1a', 'sending', 1, %s)""", [user["id"], NOW - timedelta(minutes=5)])
    assert nudges.send_due(NOW) == NONE  # another loop is sending it
    assert nudges.send_due(NOW + timedelta(minutes=11)) == {**NONE, "sent": 1}  # that loop died
    assert [r["attempts"] for r in _rows(admin)] == [2]


def test_failed_then_retried_up_to_four_times(admin, outbox, monkeypatch):
    _user(admin)
    tries = []
    monkeypatch.setattr(emails, "send_logged_with_id", lambda *a, **kw: tries.append(a) or ("failed", None))
    for minutes in range(0, 70, 10):
        nudges.send_due(NOW + timedelta(minutes=minutes))
    assert len(tries) == 4
    (row,) = _rows(admin)
    assert (row["status"], row["attempts"], row["sent_at"]) == ("failed", 4, None)


def test_limited_waits_for_the_next_paris_day(admin, outbox, monkeypatch):
    _user(admin)
    answers = iter([("limited", None), ("sent", "re_next_day")])
    monkeypatch.setattr(emails, "send_logged_with_id", lambda *a, **kw: next(answers))
    assert nudges.send_due(NOW) == {**NONE, "limited": 1}
    assert nudges.send_due(NOW + timedelta(minutes=30)) == NONE
    assert nudges.send_due(NOW + timedelta(days=1)) == {**NONE, "sent": 1}
    (row,) = _rows(admin)
    assert (row["status"], row["attempts"], row["resend_id"]) == ("sent", 2, "re_next_day")


def test_one_nudge_per_run_retries_first_and_reminders_on_top(admin, conn, outbox):
    user = _user(admin)
    _, retry = _fact(conn, 60)
    _fact(conn, 90)  # next_for would offer this one: it waits
    _, promised = _fact(conn, 25)
    _sent(admin, user, "2a", None, key=f"2a:{retry}", status="failed")
    _sent(admin, user, "2a", NOW - timedelta(days=20), key=f"2a:{promised}", remind_on=TODAY)

    assert nudges.send_due(NOW) == {**NONE, "sent": 2}
    assert sorted(r["dedupe_key"] for r in _rows(admin) if r["status"] == "sent" and r["sent_at"] == NOW) == sorted(
        [f"2a:{retry}", f"2b:{promised}"])
    two_b = next(r for r in _rows(admin) if r["email"] == "2b")
    assert two_b["fact_key"] == promised and two_b["document_id"] is not None


def test_new_2a_stores_its_fact_and_reminder_date(admin, conn, outbox):
    _user(admin)
    doc, key = _fact(conn, 90)
    assert nudges.send_due(NOW)["sent"] == 1
    (row,) = _rows(admin)
    assert (row["dedupe_key"], row["fact_key"], row["document_id"]) == (f"2a:{key}", key, doc)
    assert row["remind_on"] == TODAY + timedelta(days=60)
    assert f"/documents/{doc}" in outbox[0]["text"]


def test_a_retry_stops_at_the_win(admin, outbox):
    user = _user(admin)
    _sent(admin, user, "1a", NOW - timedelta(days=5))
    _sent(admin, user, "1b", None, status="failed")
    admin.execute("insert into questions (team_id, asked_at) values (1, %s)", [NOW - timedelta(hours=1)])
    assert nudges.send_due(NOW) == NONE and outbox == []
    assert [(r["email"], r["status"], r["attempts"]) for r in _rows(admin)] == [("1a", "sent", 0), ("1b", "failed", 4)]


def _answers(monkeypatch, admin, *answers):
    """emails.send_logged_with_id answers these in turn; returns the dedupe key of each email it was handed."""
    keys, it = [], iter(answers)

    def fake(kind, to, subject, text, html, **extra):
        n = int(extra["idempotency_key"].removeprefix("nudge-"))
        keys.append((admin.execute("select dedupe_key from nudge_emails where id = %s", [n]).fetchone()["dedupe_key"],
                     text))
        return next(it)

    monkeypatch.setattr(emails, "send_logged_with_id", fake)
    return keys


def test_a_limited_nudge_holds_the_next_one_then_gives_up(admin, conn, outbox, monkeypatch):
    _user(admin)
    _, first = _fact(conn, 40)
    _, second = _fact(conn, 60)  # next_for would offer this one once the first stops holding it
    keys = _answers(monkeypatch, admin, ("limited", None), ("limited", None), ("sent", "re_2"))
    assert nudges.send_due(NOW) == {**NONE, "limited": 1}
    assert nudges.send_due(NOW + timedelta(minutes=10)) == NONE  # same day: the limited 2a waits, and holds next_for
    assert nudges.send_due(NOW + timedelta(days=1)) == {**NONE, "limited": 1}  # its one retry, still limited
    assert [k for k, _ in keys] == [f"2a:{first}", f"2a:{first}"]
    assert [(r["dedupe_key"], r["status"], r["attempts"]) for r in _rows(admin)] == [(f"2a:{first}", "failed", 4)]
    assert nudges.send_due(NOW + timedelta(days=1, minutes=10)) == {**NONE, "sent": 1}  # given up: next_for again
    assert keys[-1][0] == f"2a:{second}"


def test_a_limited_1a_is_dropped_once_the_team_uploads(admin, conn, outbox, monkeypatch):
    _user(admin)
    keys = _answers(monkeypatch, admin, ("limited", None))
    assert nudges.send_due(NOW) == {**NONE, "limited": 1}
    doc_with(conn, "Bail commercial", filename="bail.pdf")
    assert nudges.send_due(NOW + timedelta(days=1)) == NONE
    assert len(keys) == 1
    assert [(r["email"], r["status"], r["attempts"]) for r in _rows(admin)] == [("1a", "failed", 4)]


def test_a_2a_retried_later_promises_a_reminder_date_ahead(admin, conn, outbox, monkeypatch):
    _user(admin)
    _, key = _fact(conn, 32)  # day 0: remind 30 days before, in 2 days
    keys = _answers(monkeypatch, admin, ("failed", None), ("sent", "re_1"))
    assert nudges.send_due(NOW)["failed"] == 1
    assert _rows(admin)[0]["remind_on"] == TODAY + timedelta(days=2)
    later = NOW + timedelta(days=3)  # 29 days before: remind 7 days before instead
    assert nudges.send_due(later)["sent"] == 1
    (row,) = _rows(admin)
    assert row["remind_on"] == TODAY + timedelta(days=25)
    assert weekly.format_long_date(str(TODAY + timedelta(days=25)), "en") in keys[-1][1]
    assert weekly.format_long_date(str(TODAY + timedelta(days=2)), "en") not in keys[-1][1]


def test_a_sending_row_older_than_24_hours_is_never_sent_again(admin, outbox):
    user = _user(admin)
    admin.execute("""insert into nudge_emails (team_id, user_id, email, dedupe_key, status, attempts, last_attempt_at)
                     values (1, %s, '1a', '1a', 'sending', 1, %s)""", [user["id"], NOW - timedelta(hours=25)])
    assert nudges.send_due(NOW) == NONE and outbox == []  # Resend may have sent it, past its 24 h idempotency key
    assert [(r["status"], r["attempts"]) for r in _rows(admin)] == [("failed", 4)]


def test_one_persons_error_does_not_stop_the_others(admin, outbox, monkeypatch):
    seen = []
    monkeypatch.setattr(telemetry, "record", lambda event, **kw: seen.append((event, kw)))
    camille = _user(admin)
    sam = _user(admin, email="sam@example.com")
    real = nudges.reminders_due

    def broken(admin, user, today):
        if user["id"] == camille["id"]:
            raise RuntimeError("boom")
        return real(admin, user, today)

    monkeypatch.setattr(nudges, "reminders_due", broken)
    assert nudges.send_due(NOW) == {**NONE, "sent": 1, "failed": 1}
    assert [m["to"] for m in outbox] == ["sam@example.com"]
    status = {r["user_id"]: r["status"] for r in _rows(admin)}
    assert status == {camille["id"]: "failed", sam["id"]: "sent"}  # Camille's claimed 1a goes back to failed
    assert ("nudges.send_error", {"level": "error", "error_type": "RuntimeError"}) in seen


def test_someone_using_the_app_gets_no_reminder_yet(admin, conn, outbox):
    user = _user(admin, last_seen=NOW - timedelta(minutes=30))
    _, key = _fact(conn, 25)
    _sent(admin, user, "2a", NOW - timedelta(days=20), key=f"2a:{key}", remind_on=TODAY)
    assert nudges.send_due(NOW) == NONE
    assert nudges.send_due(NOW + timedelta(hours=1, minutes=40)) == {**NONE, "sent": 1}  # 17:40, 2 h 10 since
    assert [r["email"] for r in _rows(admin)] == ["2a", "2b"]


def test_unsubscribe_stops_everything_including_reminders(admin, conn, anon, outbox):
    user = _user(admin)
    _fact(conn, 40)
    assert nudges.send_due(NOW)["sent"] == 1  # the 2a, with a reminder promised 30 days before the date
    (row,) = _rows(admin)
    path = urlparse(outbox[0]["extra"]["headers"]["List-Unsubscribe"].strip("<>")).path
    assert anon.get(path).json()["what"] == "You won't get papertight's tips or deadline reminders by email any more."
    r = anon.post(path, data={"List-Unsubscribe": "One-Click"},
                  headers={"Origin": "https://mail.google.com", "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 200 and r.json() == {"status": "done"}
    assert admin.execute("select nudge_email from users where id = %s", [user["id"]]).fetchone()["nudge_email"] is False

    reminder_day = datetime.combine(row["remind_on"], time(16), PARIS)
    assert nudges.reminders_due(admin, user, row["remind_on"])  # it would be due
    assert nudges.send_due(reminder_day) == NONE
    assert len(outbox) == 1


def test_weekly_switch_is_separate(admin, outbox, monkeypatch):
    seen = []
    monkeypatch.setattr(telemetry, "record", lambda event, **kw: seen.append(event))
    user = _user(admin)
    admin.execute("update users set weekly_email = false where id = %s", [user["id"]])
    assert nudges.send_due(NOW)["sent"] == 1  # the weekly email's switch doesn't stop nudges

    admin.execute("update users set weekly_email = true where id = %s", [user["id"]])
    weekly_actions.perform(weekly_actions.new_action(admin, user["id"], {"do": "unsubscribe_nudges"}), TODAY)
    me = admin.execute("select weekly_email, nudge_email from users where id = %s", [user["id"]]).fetchone()
    assert me == {"weekly_email": True, "nudge_email": False}
    assert "nudge.unsubscribed" in seen and "weekly.unsubscribed" not in seen

    accounts.set_nudge_email(admin, user["id"], True)
    weekly_actions.perform(weekly_actions.new_action(admin, user["id"], {"do": "unsubscribe"}), TODAY)
    me = admin.execute("select weekly_email, nudge_email from users where id = %s", [user["id"]]).fetchone()
    assert me == {"weekly_email": False, "nudge_email": True}


def test_unsubscribe_page_copy_in_french():
    assert weekly_actions._describe_action({"do": "unsubscribe_nudges"}, "fr") == (
        "Vous ne recevrez plus les conseils ni les rappels d'échéance de papertight par e-mail.")


def test_preview_refuses_other_teams(admin, outbox, capsys, monkeypatch):
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")
    team = admin.execute("insert into teams (name) values ('Customer') returning id").fetchone()["id"]
    customer = _user(admin, email="c@example.com", team=team)
    assert nudges.main(["preview", "1a", "--user", str(customer["id"]), "--send"]) == 2
    assert "preview is for the owner's team only" in capsys.readouterr().err and outbox == []
    owner = _user(admin)
    assert nudges.main(["preview", "2a", "--user", str(owner["id"])]) == 0
    assert "Example" in capsys.readouterr().out  # no real deadline: the labelled sample
    assert _rows(admin) == []  # printing one records nothing
    assert nudges.main(["preview", "2a", "--user", str(owner["id"]), "--send"]) == 0
    (mail,) = outbox
    assert mail["to"] == owner["email"] and "List-Unsubscribe" in mail["extra"]["headers"]


def test_preview_send_is_a_real_nudge_a_reply_can_answer(admin, outbox, monkeypatch, capsys):
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")
    owner = _user(admin)
    assert nudges.main(["preview", "1a", "--user", str(owner["id"]), "--send"]) == 0
    assert nudges.main(["preview", "1a", "--user", str(owner["id"]), "--send"]) == 0  # again, at once: its own row
    for mail, row in zip(outbox, _rows(admin), strict=True):
        n = row["id"]
        assert (row["email"], row["status"], row["resend_id"]) == ("1a", "sent", f"re_{outbox.index(mail) + 1}")
        assert row["dedupe_key"].startswith("preview:") and row["sent_at"] is not None
        assert row["message_id"] == mail["extra"]["headers"]["Message-ID"] == f"<nudge-{n}@in.example>"
        assert mail["extra"]["idempotency_key"] == f"nudge-{n}"
        assert mail["extra"]["reply_to"] == nudges.reply_address(owner["mail_in"], n)
    assert nudges.send_due(NOW + timedelta(days=30)) == {**NONE, "sent": 1}  # the loop's own 1a: previews aren't retried
    assert [r["dedupe_key"] for r in _rows(admin)][-1] == "1a"


def test_preview_send_that_does_not_go_is_marked_failed(admin, outbox, monkeypatch, capsys):
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")
    monkeypatch.setattr(emails, "send_logged_with_id", lambda *a, **kw: ("limited", None))
    owner = _user(admin)
    assert nudges.main(["preview", "1b", "--user", str(owner["id"]), "--send"]) == 1
    assert "limited: " in capsys.readouterr().out
    (row,) = _rows(admin)
    assert (row["email"], row["status"], row["sent_at"]) == ("1b", "failed", None)
    assert nudges.send_due(NOW) == {**NONE, "sent": 0, "limited": 1}  # the loop's own 1a, never the preview again


def test_one_confirmation_per_reply_lists_every_file(admin, conn, outbox):
    user = _user(admin, last_seen=NOW - timedelta(minutes=5))  # using the app: only the confirmations go
    replies = [admin.execute("""insert into nudge_emails (team_id, user_id, email, dedupe_key, status, sent_at)
                                values (1, %s, %s, %s, 'sent', %s) returning id""",
                             [user["id"], e, e, NOW - timedelta(days=1)]).fetchone()["id"] for e in ("1a", "1b")]
    docs = []
    for reply, name in ((replies[0], "bail.pdf"), (replies[0], "avenant.pdf"), (replies[0], "état des lieux.pdf"),
                        (replies[1], "devis.pdf")):
        doc = conn.execute("insert into documents (sha256, filename) values (%s, %s) returning id",
                           [name, name]).fetchone()["id"]
        admin.execute("""insert into nudge_emails (team_id, user_id, email, dedupe_key, document_id, reply_to_id, status)
                         values (1, %s, 'filed', %s, %s, %s, 'queued')""", [user["id"], f"filed:{doc}", doc, reply])
        docs.append(doc)

    assert nudges.send_due(NOW) == {**NONE, "sent": 2}
    three, one = sorted(outbox, key=lambda m: m["subject"])
    assert three["subject"] == "papertight filed 3 documents"
    for name in ("bail.pdf", "avenant.pdf", "état des lieux.pdf"):
        assert f"- {name}" in three["text"]
    assert "Open them: " + accounts.public_url("/documents") + "\n" in three["text"]
    assert "/documents/" not in three["text"] and "devis" not in three["text"]
    assert one["subject"] == "papertight filed devis.pdf" and f"/documents/{docs[3]}" in one["text"]
    filed = [r for r in _rows(admin) if r["email"] == "filed"]
    first = filed[0]["id"]
    assert three["extra"]["headers"]["Message-ID"] == f"<nudge-{first}@in.example>"
    assert [(r["document_id"], r["status"], r["sent_at"], r["resend_id"], r["message_id"]) for r in filed[:3]] == [
        (doc, "sent", NOW, "re_1", f"<nudge-{first}@in.example>") for doc in docs[:3]]
    assert (filed[3]["status"], filed[3]["resend_id"]) == ("sent", "re_2")
    assert nudges.send_due(NOW + timedelta(minutes=10)) == NONE


def test_a_failed_confirmation_is_retried_as_one_email(admin, conn, outbox, monkeypatch):
    user = _user(admin, last_seen=NOW - timedelta(minutes=5))
    reply = admin.execute("""insert into nudge_emails (team_id, user_id, email, dedupe_key, status, sent_at)
                             values (1, %s, '1a', '1a', 'sent', %s) returning id""", [user["id"], NOW]).fetchone()["id"]
    for name in ("a.pdf", "b.pdf"):
        doc = conn.execute("insert into documents (sha256, filename) values (%s, %s) returning id",
                           [name, name]).fetchone()["id"]
        admin.execute("""insert into nudge_emails (team_id, user_id, email, dedupe_key, document_id, reply_to_id, status)
                         values (1, %s, 'filed', %s, %s, %s, 'queued')""", [user["id"], f"filed:{doc}", doc, reply])
    keys = _answers(monkeypatch, admin, ("failed", None), ("sent", "re_9"))
    assert nudges.send_due(NOW) == {**NONE, "failed": 1}
    assert nudges.send_due(NOW + timedelta(minutes=10)) == {**NONE, "sent": 1}
    assert len(keys) == 2 and "- a.pdf" in keys[1][1] and "- b.pdf" in keys[1][1]
    assert [(r["status"], r["attempts"], r["resend_id"]) for r in _rows(admin) if r["email"] == "filed"] == [
        ("sent", 2, "re_9"), ("sent", 2, "re_9")]
