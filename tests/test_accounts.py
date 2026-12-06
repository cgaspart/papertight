"""The owner's command: python -m classeur.accounts invite | reinvite | list | remove."""
import re

import psycopg
import pytest

from classeur import accounts
from classeur.accounts import (AccountError, check_password, hash_password, invite, list_accounts, main, reinvite, remove,
                               user_for_mail_in)
from classeur.db import agent_dsn, agent_role, apply_schema, connect
from classeur.store import add_file
from tests.conftest import TEST_URL

DATABASE = TEST_URL.rsplit("/", 1)[1]


def model_login_exists(admin, team: int) -> bool:
    return bool(admin.execute("select 1 from pg_roles where rolname = %s", [agent_role(DATABASE, team)]).fetchone())


def test_a_password_is_stored_as_scrypt_with_its_own_salt():
    first, second = hash_password("correct horse battery"), hash_password("correct horse battery")
    assert first != second and first.startswith("scrypt$32768$8$1$")
    assert check_password("correct horse battery", first) and check_password("correct horse battery", second)
    assert not check_password("correct horse batterz", first) and not check_password("x", "not a hash")


def test_invite_makes_the_team_the_person_and_the_teams_model_login(admin, capsys, monkeypatch):
    monkeypatch.delenv("PUBLIC_HOSTS", raising=False)
    assert main(["invite", "Camille", "Camille@Example.com"]) == 0
    link = capsys.readouterr().out.strip()
    assert link.startswith("http://localhost:8000/invite/")
    token = link.rsplit("/", 1)[1]
    who = admin.execute("""select u.name, u.email, u.is_admin, u.password_hash, t.id as team, t.name as team_name
                           from users u join teams t on t.id = u.team_id""").fetchone()
    assert who == {"name": "Camille", "email": "camille@example.com", "is_admin": False, "password_hash": None,
                   "team": 2, "team_name": "Camille"}
    assert accounts.invite_for(admin, token)["email"] == "camille@example.com"
    with psycopg.connect(agent_dsn(2, TEST_URL), autocommit=True) as model:  # her team's chat can sign in at once
        assert model.execute("select team()").fetchone()[0] == 2


def test_the_link_uses_the_public_host_once_there_is_one(admin, capsys, monkeypatch):
    monkeypatch.setenv("PUBLIC_HOSTS", "docs.example.test,alias.example.com")
    main(["invite", "Camille", "camille@example.com"])
    assert capsys.readouterr().out.startswith("https://docs.example.test/invite/")


def test_the_owner_joins_team_1_as_an_admin(admin, capsys):
    assert main(["invite", "Me", "me@example.com", "--admin", "--team", "1"]) == 0
    assert admin.execute("select team_id, is_admin from users").fetchone() == {"team_id": 1, "is_admin": True}
    assert admin.execute("select count(*) as n from teams").fetchone()["n"] == 1  # no new team
    assert main(["invite", "X", "x@example.com", "--team", "99"]) == 1
    assert "There is no team 99." in capsys.readouterr().err


def test_an_address_can_be_invited_only_once(admin, capsys):
    invite(admin, "Camille", "camille@example.com")
    assert main(["invite", "Camille again", "CAMILLE@example.com"]) == 1
    assert "already has an account: use `reinvite camille@example.com`" in capsys.readouterr().err
    assert admin.execute("select count(*) as n from teams").fetchone()["n"] == 2  # and no empty team is left behind


def test_reinvite_prints_a_fresh_link_and_the_older_one_stops_working(admin, capsys):
    first = invite(admin, "Camille", "camille@example.com")
    assert main(["reinvite", "Camille@example.com"]) == 0
    second = capsys.readouterr().out.strip().rsplit("/", 1)[1]
    assert accounts.invite_for(admin, first) is None and accounts.invite_for(admin, second)["name"] == "Camille"
    assert main(["reinvite", "nobody@example.com"]) == 1
    assert "Nobody has the address nobody@example.com." in capsys.readouterr().err


def test_list_shows_every_team_and_where_each_person_stands(admin, conn, capsys):
    conn.execute("insert into documents (sha256, filename) values ('a', 'a.txt'), ('b', 'b.txt')")
    invite(admin, "Me", "me@example.com", admin=True, team=1)
    token = invite(admin, "Camille", "camille@example.com")
    accounts.accept_invite(admin, token, "correct horse battery")
    invite(admin, "Sam", "sam@example.com")
    admin.execute("update invites set expires_at = now() - interval '1 day' where used_at is null and user_id = 3")
    rows = list_accounts(admin)
    assert [(r["team"], r["name"], r["is_admin"], r["state"], r["documents"]) for r in rows] == [
        (1, "Me", True, "invited", 2), (2, "Camille", False, "active", 0), (3, "Sam", False, "invite expired", 0)]
    assert main(["list"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["team", "name", "email", "admin", "state", "plan", "documents"]
    assert out[1].split() == ["1", "Me", "me@example.com", "yes", "invited", "free", "2"]
    assert out[2].split() == ["2", "Camille", "camille@example.com", "active", "free", "0"]


def test_remove_needs_the_teams_name_typed_back(admin, capsys):
    invite(admin, "Camille", "camille@example.com")
    assert main(["remove", "2"], ask=lambda prompt: "camille") == 1  # not the name as it is written
    assert "The name does not match: nothing was removed." in capsys.readouterr().err
    assert admin.execute("select count(*) as n from teams").fetchone()["n"] == 2 and model_login_exists(admin, 2)
    assert main(["remove", "9"], ask=lambda prompt: "x") == 1
    assert "There is no team 9." in capsys.readouterr().err


def test_remove_deletes_the_teams_rows_its_login_and_the_files_nobody_else_holds(admin, conn, conn2, data_dir, capsys):
    invite(admin, "Sam", "sam@example.com", team=2)
    shared, _ = add_file(conn, b"a file both teams hold", "shared.txt")
    add_file(conn2, b"a file both teams hold", "shared.txt")
    add_file(conn2, b"only team two holds this", "theirs.txt")
    theirs = conn2.execute("select sha256 from documents where filename = 'theirs.txt'").fetchone()["sha256"]
    ours = conn.execute("select sha256 from documents").fetchone()["sha256"]
    conn2.execute("insert into entities (kind, name) values ('company', 'Their Client')")
    asked = []
    assert main(["remove", "2"], ask=lambda prompt: asked.append(prompt) or "Team 2") == 0
    assert "team 2 (Team 2)" in asked[0] and "for good" in asked[0]
    assert "Removed team 2 (Team 2): 2 document(s), 1 stored file(s) deleted." in capsys.readouterr().out
    for table in ("documents", "elements", "jobs", "entities", "users", "invites", "sessions"):
        assert admin.execute(f"select count(*) as n from {table} t where "
                             + ("t.team_id = 2" if table not in ("invites", "sessions") else "true")
                             ).fetchone()["n"] == 0, table
    assert not model_login_exists(admin, 2) and model_login_exists(admin, 1)
    assert not (data_dir / "files" / theirs).exists() and (data_dir / "files" / ours).read_bytes().startswith(b"a file")
    # Team 1 is as it was.
    assert conn.execute("select id, filename from documents").fetchall() == [{"id": shared, "filename": "shared.txt"}]
    assert conn.execute("select count(*) as n from jobs").fetchone()["n"] == 1


def test_remove_is_refused_without_the_right_name_even_from_code(admin):
    with pytest.raises(AccountError):
        remove(admin, 1, typed_name="")
    with pytest.raises(AccountError):
        reinvite(admin, "nobody@example.com")


def test_the_command_works_on_an_empty_database(admin, monkeypatch, capsys):
    # The server's first deploy: the one-shot bootstrap invites the owner before any app has started.
    server = TEST_URL.rsplit("/", 1)[0]
    empty = f"{DATABASE}_empty"
    with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
        pg.execute(f'drop database if exists "{empty}" with (force)')
        pg.execute(f'create database "{empty}"')
    try:
        monkeypatch.setenv("DATABASE_ADMIN_URL", f"{server}/{empty}")
        monkeypatch.setenv("DATABASE_URL", accounts.os.environ["DATABASE_URL"].rsplit("/", 1)[0] + f"/{empty}")
        assert main(["invite", "Alex", "owner@example.com", "--admin", "--team", "1"]) == 0
        assert "/invite/" in capsys.readouterr().out
    finally:
        with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
            pg.execute(f'drop database if exists "{empty}" with (force)')


def _person(admin, n, team=1):
    return admin.execute("insert into users (team_id, name, email) values (%s, %s, %s) returning id, mail_in",
                         [team, f"P{n}", f"p{n}@example.com"]).fetchone()


def test_every_person_gets_their_own_address(admin):
    a, b = _person(admin, 1), _person(admin, 2)
    assert re.fullmatch("[0-9a-f]{16}", a["mail_in"]) and a["mail_in"] != b["mail_in"]


def test_people_already_there_get_different_addresses_on_upgrade(admin):
    admin.execute("alter table users drop column mail_in")
    try:
        for n in range(3):
            admin.execute("insert into users (team_id, name, email) values (1, %s, %s)", [f"P{n}", f"p{n}@example.com"])
        admin.execute("drop table schema_applied")      # so the schema is applied in full, as after a deploy
    finally:
        apply_schema(admin)
    found = [r["mail_in"] for r in admin.execute("select mail_in from users").fetchall()]
    assert len(set(found)) == 3 and all(re.fullmatch("[0-9a-f]{16}", m) for m in found)


def test_owner_can_replace_an_address(admin):
    p = _person(admin, 1)
    new = admin.execute("update users set mail_in = default where id = %s returning mail_in", [p["id"]]).fetchone()
    assert new["mail_in"] != p["mail_in"]


def test_user_for_mail_in(admin, conn):
    p = _person(admin, 1)
    with connect() as nobody:                            # as the receiver looks people up: no team set
        assert user_for_mail_in(nobody, p["mail_in"].upper()) == {"id": p["id"], "team_id": 1, "email": "p1@example.com"}
        assert user_for_mail_in(nobody, "0" * 16) is None and user_for_mail_in(nobody, "") is None
