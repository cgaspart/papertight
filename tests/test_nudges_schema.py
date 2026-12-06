"""Nudge emails: their table, their switch, and the last-seen stamp."""
from classeur import accounts


def make_user(admin):
    return admin.execute("insert into users (team_id, name, email) values (1, 'Pat', 'pat@example.com') returning id"
                         ).fetchone()["id"]


def test_nudge_rows_keep_to_their_team(admin, conn, conn2):
    uid = make_user(admin)
    conn.execute("insert into nudge_emails (user_id, email, dedupe_key) values (%s, '1a', '1a')", [uid])
    assert conn.execute("select count(*) as n from nudge_emails").fetchone()["n"] == 1
    assert conn2.execute("select count(*) as n from nudge_emails").fetchone()["n"] == 0


def test_session_lookup_marks_last_seen(admin, conn):
    uid = make_user(admin)
    token = accounts.open_session(admin, uid)
    assert admin.execute("select last_seen_at from users where id = %s", [uid]).fetchone()["last_seen_at"] is None
    assert accounts.user_for_session(conn, token)["id"] == uid
    first = admin.execute("select last_seen_at from users where id = %s", [uid]).fetchone()["last_seen_at"]
    assert first is not None
    accounts.user_for_session(conn, token)
    assert admin.execute("select last_seen_at from users where id = %s", [uid]).fetchone()["last_seen_at"] == first
    admin.execute("update users set last_seen_at = now() - interval '6 minutes' where id = %s", [uid])
    accounts.user_for_session(conn, token)
    assert admin.execute("select last_seen_at > now() - interval '1 minute' as fresh from users where id = %s",
                         [uid]).fetchone()["fresh"]


def test_nudge_switch(admin):
    uid = make_user(admin)
    assert admin.execute("select nudge_email, weekly_email from users where id = %s", [uid]).fetchone() == {
        "nudge_email": True, "weekly_email": True}
    accounts.set_nudge_email(admin, uid, False)
    assert admin.execute("select nudge_email, weekly_email from users where id = %s", [uid]).fetchone() == {
        "nudge_email": False, "weekly_email": True}
