"""Teams: who the app signs in as, how a connection gets its team, and what a team may hold."""
import io

import psycopg
import pytest

from classeur import db
from classeur.db import connect, current_team, set_team
from classeur.store import add_file


def test_the_app_never_signs_in_as_the_superuser(monkeypatch):
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("APP_DB_PASSWORD", raising=False)
    # Not wired yet: DATABASE_URL is still the superuser's. The app uses the same database as classeur_app.
    monkeypatch.setenv("DATABASE_URL", "postgresql://classeur:classeur@db:5432/classeur")
    assert db.app_url() == "postgresql://classeur_app:app@db:5432/classeur"
    assert db.admin_url() == "postgresql://classeur:classeur@db:5432/classeur"
    monkeypatch.setenv("APP_DB_PASSWORD", "s3/cr:et")
    assert db.app_url() == "postgresql://classeur_app:s3%2Fcr%3Aet@db:5432/classeur" and db.app_password() == "s3/cr:et"
    # Wired as designed: DATABASE_URL is classeur_app's and carries its password; the superuser has its own URL.
    monkeypatch.setenv("DATABASE_URL", "postgresql://classeur_app:p%40ss@db:5432/classeur")
    monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql://classeur:classeur@db:5432/classeur")
    assert db.app_url() == "postgresql://classeur_app:p%40ss@db:5432/classeur" and db.app_password() == "p@ss"
    assert db.admin_url() == "postgresql://classeur:classeur@db:5432/classeur"


def test_the_tests_run_as_the_apps_login_inside_team_1(conn):
    who = conn.execute("""select current_user as name, rolsuper, rolbypassrls, current_team() as team
                          from pg_roles where rolname = current_user""").fetchone()
    assert who == {"name": "classeur_app", "rolsuper": False, "rolbypassrls": False, "team": 1}


def test_connect_sets_the_team_and_none_means_no_team(conn):
    with connect() as nobody:
        assert current_team(nobody) is None
        set_team(nobody, 1)
        assert current_team(nobody) == 1
        set_team(nobody, None)
        assert current_team(nobody) is None
    with connect(team=1) as one:
        assert current_team(one) == 1


def test_a_new_row_takes_the_connections_team(conn, conn2, admin):
    conn.execute("insert into documents (sha256, filename) values ('a', 'mine.txt')")
    conn2.execute("insert into documents (sha256, filename) values ('b', 'theirs.txt')")
    assert admin.execute("select filename, team_id from documents order by id").fetchall() == [
        {"filename": "mine.txt", "team_id": 1}, {"filename": "theirs.txt", "team_id": 2}]


def test_two_teams_can_hold_the_same_file_and_neither_sees_the_others(conn, conn2, data_dir):
    first, created = add_file(conn, io.BytesIO(b"same bytes"), "contract.txt")
    second, created2 = add_file(conn2, io.BytesIO(b"same bytes"), "copy.txt")
    assert created and created2 and first != second  # the second team is not told the file is already known
    assert add_file(conn2, io.BytesIO(b"same bytes"), "again.txt") == (second, False)  # inside a team it still is
    assert [r["filename"] for r in conn.execute("select filename from documents")] == ["contract.txt"]
    assert [r["filename"] for r in conn2.execute("select filename from documents")] == ["copy.txt"]
    assert len(list((data_dir / "files").iterdir())) == 1  # the bytes are stored once


def test_the_apps_login_has_no_more_rights_than_it_uses(conn):
    for refused in ("truncate documents", "select * from ocr_runs", "select * from eval_runs",
                    "insert into teams (name) values ('x')", "delete from teams", "delete from users",
                    "insert into users (team_id, name, email) values (1, 'x', 'x@example.com')",
                    "delete from invites", "update sessions set expires_at = now() + interval '10 years'",
                    "create table t (x int)", "alter table documents disable row level security",
                    "drop policy team_rows on documents", "set role classeur", "set session authorization classeur"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(refused)
