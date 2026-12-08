"""run_sql: read-only SQL over a DuckDB copy of one team's data, run by the sql-sandbox service in a worker process
that is killed at the deadline."""
import importlib.util
import os
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from classeur import sandbox_client
from classeur.mcp_server import plan_limits

SOURCE = Path(__file__).parent.parent / "docker" / "sql-sandbox" / "sandbox.py"


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX_CACHE", str(tmp_path))
    monkeypatch.setenv("SQL_SANDBOX_URL", "http://sql-sandbox")
    monkeypatch.setenv("SQL_SANDBOX_SECRET", "test-sandbox-secret")
    spec = importlib.util.spec_from_file_location("sandbox", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(
        sandbox_client,
        "_client",
        lambda: TestClient(module.app, base_url="http://sql-sandbox",
                           headers={"authorization": "Bearer test-sandbox-secret"}),
    )
    return module


def sql(conn, team, query, plan="pro"):
    return sandbox_client.run(conn, team, query, plan_limits(plan))


def recorded(monkeypatch) -> list[dict]:
    events = []
    monkeypatch.setattr("classeur.telemetry_store.append", events.append)
    return events


def test_decimal_sums_stay_exact(conn, doc, sandbox):
    for gross in ("0.10", "0.20"):
        conn.execute("insert into records (document_id, type, amount_gross, currency) values (%s, 'invoice', %s, 'EUR')",
                     [doc, gross])
    assert "0.30" in sql(conn, 1, "select sum(amount_gross) from records")


def test_a_data_change_invalidates_the_snapshot(conn, sandbox):
    assert sql(conn, 1, "select count(*) as n from entities").splitlines()[1] == "0"
    conn.execute("insert into entities (kind, name) values ('company', 'Lumen')")
    assert sql(conn, 1, "select count(*) as n from entities").splitlines()[1] == "1"


def test_team_two_never_reads_team_one(conn, conn2, sandbox):
    conn.execute("insert into entities (kind, name) values ('company', 'Lumen')")
    assert sql(conn2, 2, "select count(*) as n from entities").splitlines()[1] == "0"


def test_every_table_arrives_with_its_types(conn, doc, sandbox):
    conn.execute("insert into entities (kind, name, identifiers, aliases) values "
                 "('company', 'Lumen', '{\"siren\": [\"123\"]}', '{Lumen SAS}')")
    conn.execute("insert into records (document_id, type, occurred_at, amount_gross, currency, fields, sources) values "
                 "(%s, 'invoice', '2026-03-04T10:00:00Z', 12.50, 'EUR', '{\"number\": \"F-1\"}', '{7,8}')", [doc])
    text = sql(conn, 1, "select strftime(occurred_at, '%Y-%m') as month, fields->>'number' as number, sources[1] as s, "
                        "typeof(amount_gross) as t from records")
    assert text.splitlines()[1] == "2026-03 | F-1 | 7 | DECIMAL(14,2)"
    assert sql(conn, 1, "select identifiers->'siren'->>0 as siren, aliases[1] as alias from entities").splitlines()[1] \
        == "123 | Lumen SAS"
    for table in sandbox_client.SNAPSHOT:
        assert sql(conn, 1, f"select count(*) as n from {table}").startswith("n\n"), table


def test_the_examples_in_the_description_run(conn, doc, sandbox):
    conn.execute("insert into entities (kind, name) values ('company', 'Lumen')")
    conn.execute("""insert into records (document_id, type, direction, counterparty, amount_gross, currency, fields)
                    select %s, 'invoice', 'sent', id, 120, 'EUR', '{"parties": ["Lumen"], "due_date": "2026-04-01",
                    "line_items": [{"description": "Audit", "amount": "120.00"}]}' from entities""", [doc])
    for query in sandbox_client.EXAMPLES:
        answer = sql(conn, 1, query)
        assert not answer.startswith("error:") and not answer.endswith("(0 rows)"), (query, answer)
    assert "elements directly" not in sandbox_client.DESCRIPTION


@pytest.mark.parametrize("query", ["copy entities to '/tmp/x.csv'", "select * from read_csv('/etc/passwd')",
                                   "set enable_external_access = true", "select 1; select 2", "attach '/tmp/x.db'",
                                   "install httpfs", "pragma version", "create table t (a int)"])
def test_writes_files_and_settings_are_refused(conn, sandbox, query):
    assert sql(conn, 1, query).startswith("error:")


@pytest.mark.parametrize("query", ["select * from read_csv('/etc/passwd')", "from glob('/*')",
                                   "select * from read_text('/etc/hostname')"])
def test_duckdb_itself_keeps_files_out_of_reach(conn, sandbox, query):
    """These pass the first-keyword check: the worker's settings are what refuse them."""
    assert "file system operations are disabled by configuration" in sql(conn, 1, query)


def test_the_query_sees_no_environment(conn, sandbox, monkeypatch):
    monkeypatch.setenv("SQL_SANDBOX_SECRET_PROBE", "not-for-queries")
    assert "not-for-queries" not in sql(conn, 1, "select getenv('SQL_SANDBOX_SECRET_PROBE') as v")


def test_reads_only_looks_past_comments_and_brackets(sandbox):
    assert sandbox.reads_only("/* a /* nested */ comment */ -- note\n (select 1);  ")
    assert sandbox.reads_only("from entities select name")
    assert not sandbox.reads_only("/* select */ drop table entities")
    assert not sandbox.reads_only("/* a /* b */ select */ drop table entities")
    assert not sandbox.reads_only("select 1; drop table entities")
    assert not sandbox.reads_only("select ';'")  # refused too: one statement is worth more than this case


def test_a_runaway_query_is_killed_at_the_deadline_and_the_next_one_works(conn, sandbox, monkeypatch):
    events = recorded(monkeypatch)
    started = time.monotonic()
    text = sql(conn, 1, "with recursive r(n) as (select 1 union all select n + 1 from r) select count(*) from r", "free")
    assert text == "error: query exceeded time or memory limit" and time.monotonic() - started < 4
    assert sql(conn, 1, "select 1 as one").splitlines()[1] == "1"
    assert [e["reason"] for e in events if e["event"] == "mcp.sql_sandbox_error"] == ["timeout"]
    assert "recursive" not in str(events)


# The second one is outside DuckDB's memory_limit: the worker's address-space cap stops it, so one query cannot fill
# the container's 512 MB and take the service down with it.
@pytest.mark.parametrize("query", ["select string_agg(repeat('x', 1000), '') from range(2000000)",
                                   "select length(repeat('x', 300000000))"])
def test_a_memory_heavy_query_fails_cleanly(conn, sandbox, monkeypatch, query):
    events = recorded(monkeypatch)
    assert sql(conn, 1, query, "free") == "error: query exceeded time or memory limit"
    assert sql(conn, 1, "select 1 as one").splitlines()[1] == "1"
    assert [e["reason"] for e in events if e["event"] == "mcp.sql_sandbox_error"] == ["oom"]


@pytest.mark.parametrize("query, row", [("select sum(i) as s from range(10000000) r(i)", "49999995000000"),
                                        ("select count(*) as n from (select i % 1000 as k, count(*) from range(3000000) "
                                         "r(i) group by 1)", "1000")])
def test_ordinary_big_queries_fit_under_the_cap(conn, sandbox, query, row):
    assert sql(conn, 1, query, "free").splitlines()[1] == row


def test_a_second_query_of_the_same_team_is_busy(conn, sandbox):
    sql(conn, 1, "select 1")  # builds the snapshot
    sandbox._running.add(1)
    assert sql(conn, 1, "select 1") == "error: SQL is busy right now. Try again in a moment."


def test_no_sandbox_is_a_clean_tool_error(conn, monkeypatch):
    monkeypatch.delenv("SQL_SANDBOX_URL", raising=False)
    assert sql(conn, 1, "select 1").startswith("error:")


def test_a_snapshot_over_the_row_cap_is_refused(conn, sandbox):
    for name in ("A", "B", "C"):
        conn.execute("insert into entities (kind, name) values ('company', %s)", [name])
    assert "too large" in sandbox_client.run(conn, 1, "select 1", plan_limits("free") | {"snapshot_rows": 2})


def test_the_sandbox_wants_its_bearer_when_it_has_one(sandbox, monkeypatch):
    monkeypatch.setenv("SQL_SANDBOX_SECRET", "a-secret-for-tests")
    job = {"team_id": 1, "version": 0, "query": "select 1", "timeout_ms": 1000, "memory_mb": 32}
    c = TestClient(sandbox.app)
    assert c.post("/query", json=job).status_code == 401
    assert c.post("/query", json=job, headers={"authorization": "Bearer wrong"}).status_code == 401
    assert c.post("/query", json=job, headers={"authorization": "Bearer a-secret-for-tests"}).status_code == 409


def test_the_client_sends_the_bearer(monkeypatch):
    monkeypatch.setenv("SQL_SANDBOX_URL", "http://sql-sandbox:8001")
    monkeypatch.setenv("SQL_SANDBOX_SECRET", "a-secret-for-tests")
    assert sandbox_client._client().headers["authorization"] == "Bearer a-secret-for-tests"


def test_a_snapshot_with_a_strange_name_or_type_is_refused(sandbox, tmp_path):
    c = TestClient(sandbox.app, headers={"authorization": "Bearer test-sandbox-secret"})
    strange = (("x", {"a": "VARCHAR}) as t; drop"}), ("x", {"a; drop": "VARCHAR"}), ("x\" (", {"a": "JSON"}))
    for name, columns in strange:
        with pytest.raises(ValueError):
            c.post("/snapshot", json={"team_id": 1, "version": 1, "tables": {name: {"columns": columns, "rows": []}}})
    assert list(tmp_path.iterdir()) == []


def test_old_and_idle_snapshots_are_evicted(sandbox, tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "CACHE_BYTES", 150)
    old, newer, idle = (tmp_path / name for name in ("t1_v1.duckdb", "t2_v1.duckdb", "t3_v1.duckdb"))
    old.write_bytes(b"x" * 100)
    newer.write_bytes(b"x" * 100)
    idle.write_bytes(b"x")
    now = time.time()
    os.utime(old, (now - 60, now - 60))
    os.utime(idle, (now - 11 * 60, now - 11 * 60))
    sandbox._evict()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["t2_v1.duckdb"]


def test_the_sandbox_has_no_way_to_the_database():
    text = SOURCE.read_text()
    assert "psycopg" not in text and "classeur" not in text and "DATABASE_URL" not in text
