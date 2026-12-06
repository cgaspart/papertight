"""A database from before teams (the live one) becomes team 1 when the new schema runs on it, and a second run
changes nothing. Proved on a scratch database built from the old schema, never on real data."""
from pathlib import Path

import psycopg
import pytest

from classeur.db import agent_dsn, agent_role, apply_schema, as_app, connect
from tests.conftest import TEST_URL

SERVER, TEST_NAME = TEST_URL.rsplit("/", 1)
OLD_NAME = f"{TEST_NAME}_old"
# classeur/schema.sql at 9685f6a, the last commit before teams. Its three `alter role agent_a` lines are left out:
# that login is shared by the whole server and still serves the live database.
OLD_SCHEMA = "\n".join(line for line in Path(__file__).with_name("schema_before_teams.sql").read_text().splitlines()
                       if not line.startswith("alter role agent_a "))
TEAM_TABLES = ["documents", "elements", "jobs", "entities", "records", "facts", "links", "corrections",
               "correction_proposals", "correction_conflicts"]
ROWS = """
insert into documents (sha256, filename, status) values ('aa', 'mail.eml', 'done'), ('bb', 'devis.pdf', 'done');
update documents set parent_id = 1 where id = 2;
insert into elements (document_id, kind, text) values (1, 'email_body', 'Bonjour'), (2, 'paragraph', 'Devis 117');
insert into jobs (document_id, stage, status) values (2, 'extract', 'done');
insert into entities (kind, name, is_me) values ('company', 'Atelier Exemple SARL', true), ('company', 'Acme', false);
insert into records (document_id, type, counterparty, own_entity, stable_key) values (2, 'quote', 2, 1, 'doc:bb:record');
insert into facts (subject, predicate, value, record_id, source) values (2, 'callback', 'Tuesday', 1, 2);
insert into links (type, from_entity, to_entity) values ('client_of', 2, 1);
insert into corrections (kind, target_key, payload) values ('correct_record', 'doc:bb:record', '{"currency": "EUR"}');
insert into correction_proposals (kind, target_key, status, correction_id) values ('correct_record', 'doc:bb:record', 'applied', 1);
insert into correction_conflicts (correction_id, code, message) values (1, 'target_missing', 'gone');
insert into ocr_runs (engine, pages, seconds) values ('olmocr', 10, 5);
"""


def _rows(conn, table: str, *, where_it_is: bool = False) -> list:
    """Every row without its team, and with `where_it_is` also where and when it was last written."""
    extra = ", t.ctid::text as ctid, t.xmin::text as xmin" if where_it_is else ""
    # progress and counted_at (documents), title/translations (facts) and embed_skip/embed_key (elements) came after teams: old
    # rows get them empty, as checked below.
    return conn.execute(
        f"select to_jsonb(t) - 'team_id' - 'progress' - 'counted_at' - 'title' - 'translations' - 'embed_skip' - 'embed_key' as row{extra} "
        f"from {table} t order by 1"
    ).fetchall()


def _catalog(conn) -> dict:
    return {
        "columns": conn.execute("""select table_schema, table_name, column_name, data_type, is_nullable, column_default
                                   from information_schema.columns where table_schema in ('public', 'agent_a')
                                   order by 1, 2, 3""").fetchall(),
        "rules": conn.execute("select tablename, policyname, cmd, qual, with_check from pg_policies order by 1, 2"
                              ).fetchall(),
        "tables": conn.execute("""select oid::regclass::text as name, relrowsecurity, relforcerowsecurity, reloptions,
                                         relacl::text
                                  from pg_class where relnamespace in ('public'::regnamespace, 'agent_a'::regnamespace)
                                  order by relnamespace, relname""").fetchall(),
        "indexes": conn.execute("select indexname, indexdef from pg_indexes where schemaname = 'public' order by 1"
                                ).fetchall(),
        "constraints": conn.execute("""select conrelid::regclass::text as t, conname, pg_get_constraintdef(oid) as def
                                       from pg_constraint where connamespace = 'public'::regnamespace order by 1, 2"""
                                    ).fetchall(),
    }


@pytest.fixture
def old(_test_db):
    """A scratch database built from the old schema, holding a row in every table. Dropped afterwards."""
    with psycopg.connect(f"{SERVER}/postgres", autocommit=True) as server:
        server.execute(f'drop database if exists "{OLD_NAME}" with (force)')
        server.execute(f'create database "{OLD_NAME}"')
        try:
            with connect(f"{SERVER}/{OLD_NAME}") as conn:
                conn.execute(OLD_SCHEMA)
                conn.execute(ROWS)
                yield conn
        finally:
            server.execute(f'drop database if exists "{OLD_NAME}" with (force)')
            server.execute(f'drop role if exists "{agent_role(OLD_NAME, 1)}"')


def test_what_existed_before_teams_becomes_team_1_and_a_second_run_changes_nothing(old):
    assert not old.execute("select 1 from information_schema.tables where table_name = 'teams'").fetchone()
    before = {t: _rows(old, t) for t in [*TEAM_TABLES, "ocr_runs"]}
    assert all(before.values())  # the proof covers every table

    apply_schema(old)

    assert old.execute("select id, name from teams").fetchall() == [{"id": 1, "name": "Team 1"}]
    for table in TEAM_TABLES:
        teams = old.execute(f"select team_id, count(*) as n from {table} group by 1").fetchall()
        assert teams == [{"team_id": 1, "n": len(before[table])}], table  # every row, and only team 1
    assert {t: _rows(old, t) for t in before} == before  # nothing else about any row changed
    assert old.execute("select count(*) as n from documents where progress is not null").fetchone()["n"] == 0
    assert old.execute("select count(*) as n from documents where counted_at is not null").fetchone()["n"] == 0
    assert old.execute("select count(*) as n from facts where title is not null").fetchone()["n"] == 0
    assert old.execute("select count(*) as n from facts where translations is not null").fetchone()["n"] == 0
    assert old.execute("select count(*) as n from elements where embed_skip").fetchone()["n"] == 0

    rows = {t: _rows(old, t, where_it_is=True) for t in [*before, "teams"]}
    catalog = _catalog(old)
    apply_schema(old)
    assert {t: _rows(old, t, where_it_is=True) for t in rows} == rows  # no row was written again
    again = _catalog(old)
    for part, was in catalog.items():  # part by part, so a failure names the one thing that moved
        assert [x for x in again[part] if x not in was] == [] and again[part] == was, part


def test_after_the_migration_the_app_and_the_model_read_team_1_and_nobody_else_reads_anything(old):
    # Whatever the old "one file, one document" rule is called, it goes: left in place, the second team to add a file
    # would be refused, and so learn that someone already holds it.
    old.execute("alter table documents rename constraint documents_sha256_key to one_file_one_document")
    apply_schema(old)
    old.execute("insert into teams (name) values ('Team 2')")
    old.execute("insert into documents (sha256, filename, team_id) values ('aa', 'the same file.eml', 2)")
    old.execute("delete from teams where id = 2")
    url = as_app(f"{SERVER}/{OLD_NAME}")
    with connect(url, team=1) as app:
        assert app.execute("select count(*) as n from documents").fetchone()["n"] == 2
        assert app.execute("select count(*) as n from current_facts").fetchone()["n"] == 1
        # A file is now unique inside its team, so the upload's "already known" check still works.
        with pytest.raises(psycopg.errors.UniqueViolation):
            app.execute("insert into documents (sha256, filename) values ('aa', 'again.eml')")
    with connect(url) as nobody:
        for table in [*TEAM_TABLES, "translations", "current_facts"]:
            assert nobody.execute(f"select count(*) as n from {table}").fetchone()["n"] == 0, table
    with psycopg.connect(agent_dsn(1, url), autocommit=True) as model:
        assert model.execute("select filename from documents order by id").fetchall() == [("mail.eml",), ("devis.pdf",)]
        assert model.execute("select value from current_facts").fetchall() == [("Tuesday",)]
    # The one login every chat used before teams reads nothing in a migrated database.
    old_login = old.execute("""select has_schema_privilege('agent_a', 'agent_a', 'usage') as schema,
                                      has_table_privilege('agent_a', 'agent_a.records', 'select') as records""").fetchone()
    assert old_login == {"schema": False, "records": False}
