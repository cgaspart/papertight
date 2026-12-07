"""The wall between teams. Each test is a row of the design's "What was tested" table (2026-11-25), on the real
tables: team 1 holds an invoice and a receipt, team 2 holds a row labelled "team two SECRET statement"."""
import psycopg
import pytest
from psycopg import errors, sql

from classeur.db import agent_dsn, agent_role, connect, ensure_agent_login
from classeur.resolve import resolve_all
from tests.conftest import TEST_URL

SECRET = "team two SECRET statement"
DATABASE = TEST_URL.rsplit("/", 1)[1]
TRICK = "select * from {} where id > 2 and type::int > 0"  # the cast fails on team 2's row and the error quotes it


@pytest.fixture
def teams(conn, conn2):
    """Team 1's and team 2's rows. A record's type is its label here."""
    d1 = conn.execute("insert into documents (sha256, filename) values ('a', 'one.pdf') returning id").fetchone()["id"]
    conn.execute("insert into records (document_id, type) values (%s, 'invoice'), (%s, 'receipt')", [d1, d1])
    d2 = conn2.execute("insert into documents (sha256, filename) values ('b', 'two.pdf') returning id").fetchone()["id"]
    conn2.execute("insert into records (document_id, type) values (%s, %s)", [d2, SECRET])
    return conn, conn2


def as_model(team: int) -> psycopg.Connection:
    return psycopg.connect(agent_dsn(team, TEST_URL), autocommit=True)


def labels(conn, table: str = "records") -> list[str]:
    return [r["type"] for r in conn.execute(f"select type from {table} order by id")]


# The app's login.

def test_with_no_team_set_the_app_sees_nothing(teams):
    with connect() as nobody:
        assert nobody.execute("select count(*) as n from records").fetchone()["n"] == 0
        for table in ("documents", "elements", "jobs", "entities", "records", "facts", "links", "corrections",
                      "correction_proposals", "correction_conflicts", "translations", "current_facts"):
            assert nobody.execute(f"select count(*) as n from {table}").fetchone()["n"] == 0, table


def test_with_no_team_set_the_app_can_add_nothing(teams):
    with connect() as nobody, pytest.raises(errors.InsufficientPrivilege, match="row-level security"):
        nobody.execute("insert into records (document_id, type) values (1, 'invoice')")


def test_a_team_cannot_add_a_row_to_another_team(teams):
    _, team2 = teams
    with pytest.raises(errors.InsufficientPrivilege, match="row-level security"):
        team2.execute("insert into records (document_id, type, team_id) values (1, 'invoice', 1)")
    with pytest.raises(errors.InsufficientPrivilege, match="row-level security"):  # nor move one of its own there
        team2.execute("update records set team_id = 1")


def test_a_teams_delete_of_everything_removes_only_its_own_rows(teams):
    team1, team2 = teams
    team2.execute("delete from records")  # the statement resolve_all runs
    assert labels(team2) == [] and labels(team1) == ["invoice", "receipt"]
    resolve_all(team2)  # and the whole rebuild, which empties records, facts and entities first
    assert labels(team1) == ["invoice", "receipt"]


def test_a_team_cannot_change_or_see_another_teams_rows(teams):
    team1, team2 = teams
    assert team2.execute("update records set type = 'mine now'").rowcount == 1  # its own row only
    assert labels(team1) == ["invoice", "receipt"] and labels(team2) == ["mine now"]
    assert team2.execute("select count(*) as n from records where id in (1, 2)").fetchone()["n"] == 0


# The chat model's login.

def test_a_teams_model_reads_its_own_rows(teams):
    with as_model(1) as model:
        assert [r[2] for r in model.execute("select * from records order by id")] == ["invoice", "receipt"]
    with as_model(2) as model:
        assert [r[2] for r in model.execute("select * from records order by id")] == [SECRET]


def test_every_view_shows_only_the_teams_rows(conn, conn2):
    for c, name in ((conn, "one"), (conn2, "two")):
        doc = c.execute("insert into documents (sha256, filename) values (%s, %s) returning id", [name, name]
                        ).fetchone()["id"]
        element = c.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', %s) returning id",
                            [doc, name]).fetchone()["id"]
        entity = c.execute("insert into entities (kind, name) values ('company', %s) returning id", [name]
                           ).fetchone()["id"]
        record = c.execute("insert into records (document_id, type) values (%s, %s) returning id", [doc, name]
                           ).fetchone()["id"]
        c.execute("insert into facts (subject, predicate, value, record_id, source) values (%s, 'note', %s, %s, %s)",
                  [entity, name, record, element])
        c.execute("insert into links (type, from_entity, to_record) values (%s, %s, %s)", [name, entity, record])
    columns = {"documents": "filename", "elements": "text", "entities": "name", "records": "type", "facts": "value",
               "links": "type", "current_facts": "value"}
    for team, name in ((1, "one"), (2, "two")):
        with as_model(team) as model:
            for view, column in columns.items():
                assert model.execute(f"select {column} from {view}").fetchall() == [(name,)], (team, view)
    # The app's login sees the views' column names, for the model's prompt, and cannot read through them.
    assert conn.execute("""select count(*) as n from information_schema.columns
                           where table_schema = 'agent_a' and table_name = 'records'""").fetchone()["n"] == 14
    for view in columns:
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(f"select count(*) as n from agent_a.{view}")


def test_the_model_cannot_read_the_tables_themselves(teams):
    with as_model(1) as model:
        for table in ("records", "documents", "elements", "teams", "users", "invites", "sessions", "translations",
                      "current_facts"):
            with pytest.raises(errors.InsufficientPrivilege):
                model.execute(f"select * from public.{table}")


def test_setting_the_apps_team_changes_nothing_for_the_model(teams):
    with as_model(1) as model:
        model.execute("set classeur.team = '2'")
        assert [r[2] for r in model.execute("select * from records order by id")] == ["invoice", "receipt"]
        assert model.execute("select team()").fetchone()[0] == 1


def test_the_model_cannot_become_another_teams_login(teams):
    other = sql.Identifier(agent_role(DATABASE, 2))
    with as_model(1) as model:
        for statement in ("set role {}", "set session authorization {}", "set role agents", "set role classeur_app",
                          "set role classeur"):
            with pytest.raises(errors.InsufficientPrivilege):
                model.execute(sql.SQL(statement).format(other))
        assert [r[2] for r in model.execute("select * from records order by id")] == ["invoice", "receipt"]


def test_an_error_message_leaks_another_teams_row_through_a_plain_view(teams, admin):
    # Why every model view is a security_barrier view: without it, the model's own condition may run on a row before
    # the team filter does, and a failing cast quotes that row in its error message.
    admin.execute("create schema if not exists wall_plain")
    try:
        admin.execute("""create view wall_plain.records as
                           select id, document_id, type from public.records where team_id = agent_a.team()""")
        admin.execute("grant usage on schema wall_plain to agents")
        admin.execute("grant select on wall_plain.records to agents")
        with as_model(1) as model, pytest.raises(errors.InvalidTextRepresentation) as leak:
            model.execute(TRICK.format("wall_plain.records"))
        assert SECRET in str(leak.value)  # invalid input syntax for type integer: "team two SECRET statement"
    finally:
        admin.execute("drop schema wall_plain cascade")


def test_the_same_trick_on_the_barrier_view_finds_nothing_and_fails_on_nothing(teams):
    with as_model(1) as model:
        assert model.execute(TRICK.format("records")).fetchall() == []
        # Without `id > 2` the cast fails on the model's own row, and that is all an error can ever quote.
        with pytest.raises(errors.InvalidTextRepresentation) as own:
            model.execute("select * from records where type::int > 0")
        assert "invoice" in str(own.value) and SECRET not in str(own.value)


def test_a_login_made_for_another_database_reads_nothing_here(teams, admin):
    # Logins are shared by every database on the server; the database's name is part of the login for this reason.
    role = agent_role("some_other_database", 1)
    admin.execute(sql.SQL("drop role if exists {}").format(sql.Identifier(role)))
    admin.execute(sql.SQL("create role {} login password 'elsewhere' in role agents").format(sql.Identifier(role)))
    try:
        url = agent_dsn(1, TEST_URL)
        elsewhere = url.replace(url.split("@")[0], f"postgresql://{role}:elsewhere")
        with psycopg.connect(elsewhere, autocommit=True) as model:
            assert model.execute("select count(*) from agent_a.records").fetchone()[0] == 0
            assert model.execute("select agent_a.team()").fetchone()[0] is None
    finally:
        admin.execute(sql.SQL("drop role if exists {}").format(sql.Identifier(role)))


def test_the_model_cannot_watch_or_signal_another_team(teams):
    # Not content, but who is at work: pg_stat_activity names the other team's login while it chats, and the table
    # counters move when anyone reads or writes. (LISTEN and NOTIFY need no right at all; they are statements, and the
    # SQL tool's first-keyword guard refuses them: tests/test_agent_tools.py.)
    with as_model(2) as other, as_model(1) as model:
        other.execute("select count(*) from records")
        for query in ("select usename from pg_stat_activity", "select * from pg_stat_get_activity(null)",
                      "select pg_stat_get_backend_idset()", "select n_tup_ins, seq_scan from pg_stat_user_tables",
                      "select pg_stat_get_live_tuples('public.records'::regclass)", "select * from pg_stat_database",
                      "select * from pg_locks", "select pg_notify('teams', 'hello')", "select txid_current()",
                      "select pg_current_xact_id()", "select pg_export_snapshot()",
                      # A counter one team's model can move and another's can read (review, 2026-11-25).
                      "select pg_logical_emit_message(true, 'x', 'hello')", "select pg_current_wal_lsn()",
                      "select pg_current_wal_insert_lsn()", "select pg_current_wal_flush_lsn()",
                      "select pg_tablespace_size('pg_default')", "select pg_current_snapshot()",
                      "select txid_current_snapshot()", "select * from pg_control_checkpoint()"):
            with pytest.raises(errors.InsufficientPrivilege):
                model.execute(query)
        assert model.execute("select count(*) from pg_stats where schemaname in ('public', 'agent_a')"
                             ).fetchone()[0] == 0  # the planner's samples of the columns


def test_a_new_teams_model_login_is_made_with_the_same_limits(conn, admin):
    team = admin.execute("insert into teams (name) values ('Team 3') returning id").fetchone()["id"]
    role = ensure_agent_login(admin, team)
    assert role == f"agent_{DATABASE}_t{team}"
    with as_model(team) as model:
        assert model.execute("select session_user, team()").fetchone() == (role, team)
        assert model.execute("select current_setting('statement_timeout'), current_setting('temp_file_limit'), "
                             "current_schemas(false)").fetchone() == ("5s", "64MB", ["agent_a"])
    limit = admin.execute("select rolconnlimit from pg_roles where rolname = %s", [role]).fetchone()["rolconnlimit"]
    assert limit == 5


def test_the_shared_app_password_is_only_set_when_one_is_given_or_none_exists(monkeypatch):
    # The login is shared by every database on the server: a tool run without the password must not reset it.
    from classeur import db
    monkeypatch.setenv("DATABASE_URL", "postgresql://classeur:classeur@db:5432/classeur")
    monkeypatch.delenv("APP_DB_PASSWORD", raising=False)
    assert db.app_password_to_set(role_has_password=True) is None
    assert db.app_password_to_set(role_has_password=False) == "app"
    monkeypatch.setenv("APP_DB_PASSWORD", "long and private")
    assert db.app_password_to_set(role_has_password=True) == "long and private"
    monkeypatch.setenv("DATABASE_URL", "postgresql://classeur_app:from%20the%20url@db:5432/classeur")
    assert db.app_password_to_set(role_has_password=True) == "from the url"


def test_a_served_app_refuses_to_start_on_the_default_passwords(monkeypatch):
    from classeur import db
    monkeypatch.setenv("DATABASE_URL", "postgresql://classeur:classeur@db:5432/classeur")
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    monkeypatch.delenv("APP_DB_PASSWORD", raising=False)
    monkeypatch.delenv("AGENT_DB_PASSWORD", raising=False)
    monkeypatch.delenv("PUBLIC_HOSTS", raising=False)
    db.refuse_default_secrets()  # on localhost the defaults are fine
    monkeypatch.setenv("PUBLIC_HOSTS", "classeur.example.com")
    with pytest.raises(RuntimeError, match="POSTGRES_PASSWORD"):
        db.refuse_default_secrets()
    monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql://classeur:super%20private@db:5432/classeur")
    with pytest.raises(RuntimeError, match="APP_DB_PASSWORD"):
        db.refuse_default_secrets()
    monkeypatch.setenv("APP_DB_PASSWORD", "long and private")
    with pytest.raises(RuntimeError, match="AGENT_DB_PASSWORD"):
        db.refuse_default_secrets()
    monkeypatch.setenv("AGENT_DB_PASSWORD", "another private one")
    db.refuse_default_secrets()
