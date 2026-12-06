"""Nudge emails: who gets which email, and when (classeur.nudges.next_for and reminders_due)."""
import secrets
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from classeur import nudges
from tests.helpers import doc_with

PARIS = ZoneInfo("Europe/Paris")
NOW = datetime(2026, 12, 1, 16, 0, tzinfo=PARIS)
TODAY = date(2026, 12, 1)


def _user(admin, created=NOW - timedelta(days=30), last_seen=None, email="camille@example.com", team=1):
    return admin.execute(
        """insert into users (team_id, name, email, password_hash, created_at, last_seen_at)
           values (%s, 'Camille', %s, 'x', %s, %s)
           returning id, team_id, email, lang, name, created_at, mail_in""",
        [team, email, created, last_seen]).fetchone()


def _sent(admin, user, email, sent_at, key=None, remind_on=None, status="sent"):
    key = key or email
    admin.execute(
        """insert into nudge_emails (team_id, user_id, email, dedupe_key, fact_key, status, sent_at, remind_on)
           values (%s, %s, %s, %s, %s, %s, %s, %s)""",
        [user["team_id"], user["id"], email, key, key.partition(":")[2] or None, status,
         sent_at if status == "sent" else None, remind_on])


def _fact(conn, days_ahead, predicate="notice_deadline", key=None, filename="lease.pdf"):
    """A read document with one dated fact `days_ahead` days after TODAY. Returns (document id, stable key)."""
    key = key or f"doc:{secrets.token_hex(4)}:fact:1:0"
    doc = doc_with(conn, "Notice by registered letter before 31 March.", filename=filename, page=4)
    conn.execute("update documents set status = 'done' where id = %s", [doc])
    who = conn.execute("insert into entities (kind, name) values ('company', 'SCI Bailleur') returning id").fetchone()["id"]
    rec = conn.execute("insert into records (document_id, type) values (%s, 'lease') returning id", [doc]).fetchone()["id"]
    el = conn.execute("select id from elements where document_id = %s", [doc]).fetchone()["id"]
    conn.execute(
        """insert into facts (subject, predicate, value, title, happens_at, record_id, source, stable_key)
           values (%s, %s, 'Notice by registered letter', 'Office lease notice', %s, %s, %s, %s)""",
        [who, predicate, datetime.combine(TODAY + timedelta(days=days_ahead), time(), UTC), rec, el, key])
    return doc, key


def _upload(conn, filename, status, created, error=None, parent=None) -> int:
    return conn.execute(
        """insert into documents (sha256, filename, kind, status, error, created_at, parent_id)
           values (%s, %s, 'image', %s, %s, %s, %s) returning id""",
        [secrets.token_hex(8), filename, status, error, created, parent]).fetchone()["id"]


def test_no_document_gets_1a_after_20_hours(admin):
    created = datetime(2026, 11, 30, 9, 0, tzinfo=PARIS)
    user = _user(admin, created=created)
    assert nudges.next_for(admin, user, created + timedelta(hours=19)) is None
    due = nudges.next_for(admin, user, created + timedelta(hours=21))
    assert due == {"email": "1a", "dedupe_key": "1a", "fact": None, "document": None, "remind_on": None}


def test_1b_and_1c_follow_the_day_4_and_day_10_schedule(admin):
    created = datetime(2026, 11, 1, 10, 0, tzinfo=PARIS)
    user = _user(admin, created=created)
    _sent(admin, user, "1a", created + timedelta(hours=21))
    assert nudges.next_for(admin, user, created + timedelta(days=3, hours=23)) is None
    assert nudges.next_for(admin, user, created + timedelta(days=4, hours=1))["email"] == "1b"
    _sent(admin, user, "1b", created + timedelta(days=4, hours=1))
    assert nudges.next_for(admin, user, created + timedelta(days=9, hours=23)) is None
    assert nudges.next_for(admin, user, created + timedelta(days=10, hours=1))["dedupe_key"] == "1c"
    _sent(admin, user, "1c", created + timedelta(days=10, hours=1))
    assert nudges.next_for(admin, user, created + timedelta(days=40)) is None


def test_backfilled_user_gets_1b_three_days_after_1a(admin):
    user = _user(admin, created=NOW - timedelta(days=30))
    assert nudges.next_for(admin, user, NOW)["email"] == "1a"
    _sent(admin, user, "1a", NOW)
    assert nudges.next_for(admin, user, NOW + timedelta(days=2, hours=23)) is None
    assert nudges.next_for(admin, user, NOW + timedelta(days=3, hours=1))["email"] == "1b"
    _sent(admin, user, "1b", NOW + timedelta(days=3, hours=1))
    assert nudges.next_for(admin, user, NOW + timedelta(days=6)) is None
    assert nudges.next_for(admin, user, NOW + timedelta(days=6, hours=2))["email"] == "1c"


def test_a_failing_1a_is_not_offered_again_and_holds_1b(admin):
    user = _user(admin, created=NOW - timedelta(days=30))
    _sent(admin, user, "1a", None, status="failed")
    assert nudges.next_for(admin, user, NOW) is None


def test_a_question_stops_onboarding(admin):
    user = _user(admin, created=NOW - timedelta(days=30))
    _user(admin, created=NOW - timedelta(days=30), email="sam@example.com")
    _sent(admin, user, "1a", NOW - timedelta(days=5))
    admin.execute("insert into teams (name) values ('Team 2')")
    admin.execute("insert into questions (team_id, asked_at) values (2, %s)", [NOW - timedelta(hours=1)])
    assert nudges.next_for(admin, user, NOW)["email"] == "1b"  # another team's question changes nothing
    admin.execute("insert into questions (team_id, asked_at) values (1, %s)", [NOW - timedelta(hours=1)])  # Sam asked
    assert nudges.next_for(admin, user, NOW) is None


def test_active_in_last_two_hours_waits(admin):
    user = _user(admin, last_seen=NOW - timedelta(hours=1))
    assert nudges.next_for(admin, user, NOW) is None
    assert nudges.next_for(admin, user, NOW + timedelta(hours=1, minutes=1))["email"] == "1a"


def test_three_days_between_emails(admin, conn):
    user = _user(admin)
    _fact(conn, 60)
    _sent(admin, user, "1b", NOW - timedelta(days=2))
    _sent(admin, user, "2b", NOW - timedelta(hours=1), key="2b:doc:other:fact:1:0")  # reminders don't count
    _sent(admin, user, "1a", None, status="failed")  # nor emails that haven't gone out
    assert nudges.next_for(admin, user, NOW) is None
    assert nudges.next_for(admin, user, NOW + timedelta(days=1, minutes=1))["email"] == "2a"


def test_four_onboarding_emails_at_most(admin, conn):
    user = _user(admin)
    _fact(conn, 60)
    for n, email in enumerate(("1a", "1b", "1c")):
        _sent(admin, user, email, NOW - timedelta(days=30 - 4 * n))
    assert nudges.next_for(admin, user, NOW)["email"] == "2a"
    _sent(admin, user, "2a", NOW - timedelta(days=10), key="2a:doc:other:fact:1:0")
    assert nudges.next_for(admin, user, NOW) is None


def test_deadline_fact_gets_2a_with_reminder_date(admin, conn):
    user = _user(admin)
    doc, key = _fact(conn, 90, filename="bail-bureaux.pdf")
    due = nudges.next_for(admin, user, NOW)
    assert due["email"] == "2a" and due["dedupe_key"] == f"2a:{key}" and due["document"] is None
    assert due["fact"]["stable_key"] == key and due["fact"]["document_id"] == doc
    assert due["fact"]["filename"] == "bail-bureaux.pdf" and due["fact"]["page"] == 4
    assert due["remind_on"] == TODAY + timedelta(days=90 - 30)
    _fact(conn, 20)  # earlier dates come first
    assert nudges.next_for(admin, user, NOW)["remind_on"] == TODAY + timedelta(days=20 - 7)
    _fact(conn, 10)
    due = nudges.next_for(admin, user, NOW)
    assert due["email"] == "2a" and due["remind_on"] is None
    assert [nudges._remind_on(TODAY + timedelta(days=n), TODAY) for n in (31, 30, 15, 14)] == [
        TODAY + timedelta(days=1), TODAY + timedelta(days=23), TODAY + timedelta(days=8), None]


def test_payment_due_only_gets_nothing(admin, conn, conn2):
    user = _user(admin)
    _fact(conn, 60, predicate="payment_due", filename="facture-117.pdf")
    _fact(conn2, 60)  # another team's deadline
    assert nudges.next_for(admin, user, NOW) is None
    assert nudges.is_deadline("notice_deadline") and nudges.is_deadline("cancellation_deadline")
    assert not nudges.is_deadline("payment_due")


def test_fact_under_7_days_is_skipped(admin, conn):
    user = _user(admin)
    _fact(conn, 6)
    assert nudges.next_for(admin, user, NOW) is None
    _, key = _fact(conn, 7)
    assert nudges.next_for(admin, user, NOW)["dedupe_key"] == f"2a:{key}"


def test_a_failed_upload_gets_no_nudge(admin, conn):
    user = _user(admin)
    _upload(conn, "IMG_2041.jpg", "failed", NOW - timedelta(days=2), error="OCR timed out")
    assert nudges.next_for(admin, user, NOW + timedelta(days=5)) is None  # no 1a–1c once something was uploaded


def test_won_and_quiet_gets_4a_and_not_twice_in_14_days(admin, conn):
    user = _user(admin, created=NOW - timedelta(days=60), last_seen=NOW - timedelta(days=8))
    sam = _user(admin, created=NOW - timedelta(days=60), last_seen=NOW - timedelta(days=1), email="sam@example.com")
    admin.execute("insert into questions (team_id, asked_at) values (1, %s)", [NOW - timedelta(days=8)])
    _, first = _fact(conn, 60)
    _, second = _fact(conn, 90)
    assert nudges.next_for(admin, user, NOW) is None  # Sam was in yesterday
    admin.execute("update users set last_seen_at = %s where id = %s", [NOW - timedelta(days=8), sam["id"]])
    due = nudges.next_for(admin, user, NOW)
    assert due["email"] == "4a" and due["dedupe_key"] == f"4a:{first}" and due["remind_on"] == TODAY + timedelta(days=30)
    _sent(admin, user, "4a", NOW, key=f"4a:{first}", remind_on=due["remind_on"])
    assert nudges.next_for(admin, user, NOW + timedelta(days=10)) is None
    assert nudges.next_for(admin, user, NOW + timedelta(days=15))["dedupe_key"] == f"4a:{second}"
    admin.execute("insert into questions (team_id, asked_at) values (1, %s)", [NOW + timedelta(days=12)])
    assert nudges.next_for(admin, user, NOW + timedelta(days=15)) is None  # a recent question: not quiet


def test_reminder_due_and_not_after_done_or_deleted(admin, conn):
    user = _user(admin)
    doc, key = _fact(conn, 40)
    _sent(admin, user, "2a", NOW - timedelta(days=10), key=f"2a:{key}", remind_on=TODAY + timedelta(days=10))
    _, other = _fact(conn, 50)
    _sent(admin, user, "2a", None, key=f"2a:{other}", remind_on=TODAY, status="failed")  # never went out: no reminder
    assert nudges.reminders_due(admin, user, TODAY) == []
    day = TODAY + timedelta(days=10)
    (due,) = nudges.reminders_due(admin, user, day)
    assert due["email"] == "2b" and due["dedupe_key"] == f"2b:{key}" and due["document"] is None
    assert due["fact"]["stable_key"] == key and due["fact"]["document_id"] == doc and due["fact"]["page"] == 4
    assert nudges.reminders_due(admin, user, TODAY + timedelta(days=41)) == []  # the date has passed

    conn.execute("insert into dismissals (kind, fact_key) values ('done', %s)", [key])
    assert nudges.reminders_due(admin, user, day) == []
    conn.execute("delete from dismissals")
    _sent(admin, user, "2b", NOW, key=f"2b:{key}")
    assert nudges.reminders_due(admin, user, day) == []
    admin.execute("delete from nudge_emails where email = '2b'")
    assert len(nudges.reminders_due(admin, user, day)) == 1
    conn.execute("delete from documents where id = %s", [doc])
    assert nudges.reminders_due(admin, user, day) == []


def test_payment_deadline_gets_nothing_either(admin, conn):
    user = _user(admin)
    _fact(conn, 60, predicate="payment_deadline", filename="facture-118.pdf")
    _fact(conn, 60, predicate="payment_due", filename="facture-117.pdf")
    assert nudges.next_for(admin, user, NOW) is None
    assert not nudges.is_deadline("payment_deadline") and nudges.is_deadline("cancellation_deadline")


def test_another_teams_done_mark_does_not_silence_this_teams_date(admin, conn, conn2):
    user = _user(admin)
    _, key = _fact(conn, 60)
    conn2.execute("insert into dismissals (kind, fact_key) values ('done', %s)", [key])  # same stable key, team 2
    assert nudges.next_for(admin, user, NOW)["dedupe_key"] == f"2a:{key}"
    conn.execute("insert into dismissals (kind, fact_key) values ('done', %s)", [key])  # team 1's own mark
    assert nudges.next_for(admin, user, NOW) is None
