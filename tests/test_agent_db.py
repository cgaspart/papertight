from urllib.parse import urlsplit

import psycopg
import pytest
from psycopg import errors

from classeur.db import SCHEMA, agent_dsn, agent_role, apply_schema
from tests.conftest import TEST_URL

AGENT_ROLE = agent_role(TEST_URL.rsplit("/", 1)[1], 1)  # team 1's model login in the test database


def as_agent():
    return psycopg.connect(agent_dsn(1, TEST_URL), autocommit=True)


def refused(query, error):
    with as_agent() as c, pytest.raises(error):
        c.execute(query)


def test_agent_dsn_swaps_in_the_teams_login_and_its_derived_password(monkeypatch):
    url = "postgresql://classeur_app:app@db:5432/classeur_test"
    monkeypatch.delenv("AGENT_DB_PASSWORD", raising=False)
    parts = urlsplit(agent_dsn(3, url))
    assert parts.hostname == "db" and parts.port == 5432 and parts.path == "/classeur_test"
    assert parts.username == "agent_classeur_test_t3"  # the database's name and the team are both in the login
    default = parts.password
    assert len(default) == 64 and default != urlsplit(agent_dsn(2, url)).password  # one password per login
    assert default != urlsplit(agent_dsn(3, url.replace("classeur_test", "classeur"))).password
    monkeypatch.setenv("AGENT_DB_PASSWORD", "p@ss:w/rd#1%?")  # the secret never reaches the URL: only its HMAC does
    assert urlsplit(agent_dsn(3, url)).password not in (default, "p@ss:w/rd#1%?")


def test_the_agent_reads_its_views(conn, doc):
    me = conn.execute("insert into entities (kind, name) values ('company', 'Acme') returning id").fetchone()["id"]
    conn.execute("insert into records (document_id, type) values (%s, 'invoice')", [doc])
    conn.execute("insert into facts (subject, predicate, value) values (%s, 'callback', 'Thursday')", [me])
    with as_agent() as c:
        for table in ("entities", "records", "facts", "current_facts", "documents"):
            assert c.execute(f"select count(*) from {table}").fetchone()[0] == 1, table
        for table in ("links", "elements"):
            assert c.execute(f"select count(*) from {table}").fetchone()[0] == 0, table


def test_memory_bs_column_and_views_are_gone(admin):
    # Memory B (Graphiti) was removed after phase 6; its login may outlive it while a phase 6 copy still grants it.
    assert admin.execute("select count(*) as n from information_schema.schemata where schema_name = 'agent_b'"
                         ).fetchone()["n"] == 0
    assert admin.execute("""select count(*) as n from information_schema.columns
                           where table_name = 'documents' and column_name = 'graphiti'""").fetchone()["n"] == 0


def test_hidden_columns_and_tables_are_out_of_reach(conn):
    for query in ("select parsed from documents", "select extraction from documents",
                  "select embedding from elements"):
        refused(query, errors.UndefinedColumn)
    for table in ("jobs", "ocr_runs", "documents"):
        refused(f"select * from public.{table}", errors.InsufficientPrivilege)


def test_the_agent_cannot_write_or_create(conn, doc):
    for query in (f"insert into records (document_id, type) values ({doc}, 'invoice')",
                  "update entities set name = 'x'", "delete from facts",
                  "create table t (x int)", "create temp table t (x int)"):
        refused(query, errors.InsufficientPrivilege)


def test_dangerous_functions_are_refused(conn):
    for query in ("select pg_read_file('/etc/passwd')", "select pg_sleep(0)", "select lo_create(0)",
                  "select pg_advisory_lock(4242)", "select pg_advisory_xact_lock(4242)",
                  "select pg_try_advisory_lock(4242)"):
        refused(query, errors.InsufficientPrivilege)


def test_the_role_is_locked_down(conn):
    r = conn.execute("select * from pg_roles where rolname = %s", [AGENT_ROLE]).fetchone()
    assert r["rolcanlogin"] and r["rolconnlimit"] == 5
    assert not any(r[k] for k in ("rolsuper", "rolcreatedb", "rolcreaterole", "rolbypassrls"))
    groups = conn.execute("""select g.rolname, m.set_option from pg_auth_members m join pg_roles g on g.oid = m.roleid
                             where m.member = %s""", [r["oid"]]).fetchall()
    assert groups == [{"rolname": "agents", "set_option": False}]  # it reads through the group and can't become it
    with as_agent() as c:
        assert c.execute("select current_setting('statement_timeout')").fetchone()[0] == "5s"
        assert c.execute("select current_setting('temp_file_limit')").fetchone()[0] == "64MB"
        assert c.execute("select current_schemas(false)").fetchone()[0] == ["agent_a"]
    refused("set temp_file_limit = '1GB'", errors.InsufficientPrivilege)


def test_views_list_columns_explicitly_and_do_not_block_unrelated_column_drops(admin):
    assert "select *" not in SCHEMA.read_text().lower()
    admin.execute("alter table records add column if not exists _test_extra text")
    try:
        apply_schema(admin)
        refused("select _test_extra from records", errors.UndefinedColumn)
        admin.execute("alter table records drop column _test_extra")
    finally:
        admin.execute("alter table records drop column if exists _test_extra")


def test_the_agent_cannot_read_correction_tables_or_stable_key(conn):
    for table in ("corrections", "correction_proposals", "correction_conflicts", "translations", "eval_runs"):
        refused(f"select * from public.{table}", errors.InsufficientPrivilege)
    refused("select stable_key from records", errors.UndefinedColumn)
    refused("select stable_key from facts", errors.UndefinedColumn)
    refused("select translations from facts", errors.UndefinedColumn)
