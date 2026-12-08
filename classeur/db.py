import hashlib
import hmac
import os
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

SCHEMA = Path(__file__).with_name("schema.sql")
APP_ROLE = "classeur_app"  # the web app's and the workers' login: no superuser, so the row rules apply (schema.sql)
AGENT_GROUP = "agents"     # every team's model login is a member; the agent_a views are granted to it (schema.sql)


def _as_login(url: str, user: str, password: str) -> str:
    parts = urlsplit(url)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(parts._replace(netloc=f"{quote(user, safe='')}:{quote(password, safe='')}@{host}"))


def agent_role(database: str, team: int) -> str:
    """The chat model's login for one team of one database (agent_a.team() in schema.sql reads the team back)."""
    return f"agent_{database}_t{int(team)}"


def _agent_password(role: str) -> str:
    """Derived, so nothing new is stored: an HMAC of AGENT_DB_PASSWORD and the login's name."""
    secret = os.environ.get("AGENT_DB_PASSWORD") or "agent"
    return hmac.new(secret.encode(), role.encode(), hashlib.sha256).hexdigest()


def agent_dsn(team: int, url: str | None = None) -> str:
    """The app's database URL, signed in as that team's model login instead."""
    url = url or app_url()
    role = agent_role(unquote(urlsplit(url).path.lstrip("/")), team)
    return _as_login(url, role, _agent_password(role))


def ensure_agent_login(conn: psycopg.Connection, team: int) -> str:
    """Makes the team's model login, or brings its password and limits up to date. On a superuser's connection."""
    role = agent_role(conn.execute("select current_database() as d").fetchone()["d"], team)
    name = sql.Identifier(role)
    if not conn.execute("select 1 from pg_roles where rolname = %s", [role]).fetchone():
        conn.execute(sql.SQL("create role {} login nosuperuser nocreatedb nocreaterole nobypassrls "
                             "connection limit 5").format(name))
    conn.execute(sql.SQL("alter role {} password {}").format(  # ALTER ROLE takes no bind parameters
        name, sql.Literal(_agent_password(role))))
    for setting, value in (("statement_timeout", "5s"), ("search_path", "agent_a"), ("temp_file_limit", "64MB")):
        conn.execute(sql.SQL("alter role {} set {} = {}").format(name, sql.Identifier(setting), sql.Literal(value)))
    # inherit: it reads the views through the group. set false: it can't become the group either.
    conn.execute(sql.SQL("grant {} to {} with inherit true, set false").format(sql.Identifier(AGENT_GROUP), name))
    return role


def drop_agent_login(conn: psycopg.Connection, team: int) -> None:
    role = agent_role(conn.execute("select current_database() as d").fetchone()["d"], team)
    conn.execute("select pg_terminate_backend(pid) from pg_stat_activity where usename = %s", [role])
    conn.execute(sql.SQL("drop role if exists {}").format(sql.Identifier(role)))


def admin_url() -> str:
    """The superuser's URL. A superuser skips the row rules: only apply_schema, the owner's accounts command and the
    eval tools use it."""
    return os.environ.get("DATABASE_ADMIN_URL") or os.environ["DATABASE_URL"]


def app_password() -> str:
    url = urlsplit(os.environ["DATABASE_URL"])
    if url.username == APP_ROLE:
        return unquote(url.password or "")
    return os.environ.get("APP_DB_PASSWORD") or "app"


def app_password_to_set(*, role_has_password: bool) -> str | None:
    """What apply_schema sets classeur_app's password to, or None to leave it. The login is shared by every database on
    the server, so only a password that was given (in DATABASE_URL or APP_DB_PASSWORD) replaces an existing one: a tool
    run without it must not lock the running app out."""
    given = urlsplit(os.environ["DATABASE_URL"]).username == APP_ROLE or bool(os.environ.get("APP_DB_PASSWORD"))
    return app_password() if given or not role_has_password else None


def refuse_default_worker_secrets() -> None:
    """For non-admin workers when PUBLIC_HOSTS is set: refuse the default classeur_app password."""
    if not os.environ.get("PUBLIC_HOSTS", "").strip():
        return
    if app_password() == "app":
        raise RuntimeError("PUBLIC_HOSTS is set: give classeur_app a private password, in DATABASE_URL or APP_DB_PASSWORD.")


def refuse_default_secrets() -> None:
    """Once the app is served under a public name, the guessable defaults are refused."""
    if not os.environ.get("PUBLIC_HOSTS", "").strip():
        return
    if unquote(urlsplit(admin_url()).password or "") == "classeur":
        raise RuntimeError("PUBLIC_HOSTS is set: give the database superuser a private password (POSTGRES_PASSWORD, "
                           "used in DATABASE_ADMIN_URL).")
    if app_password() == "app":
        raise RuntimeError("PUBLIC_HOSTS is set: give classeur_app a private password, in DATABASE_URL or APP_DB_PASSWORD.")
    if (os.environ.get("AGENT_DB_PASSWORD") or "agent") == "agent":
        raise RuntimeError("PUBLIC_HOSTS is set: set AGENT_DB_PASSWORD to a private value.")
    mcp_on = os.environ.get("MCP_ENABLED", "off").strip().lower() in ("1", "true", "on", "yes")
    if mcp_on and not os.environ.get("SQL_SANDBOX_SECRET", "").strip():
        raise RuntimeError("PUBLIC_HOSTS and MCP_ENABLED are set: set SQL_SANDBOX_SECRET to a private random value.")


def as_app(url: str) -> str:
    """`url`, signed in as classeur_app."""
    return _as_login(url, APP_ROLE, app_password())


def app_url() -> str:
    """What the app and the workers sign in with. DATABASE_URL is meant to be classeur_app's; while it is still the
    superuser's, the same server and database are used as classeur_app, never as the superuser."""
    return as_app(os.environ["DATABASE_URL"])


def set_team(conn: psycopg.Connection, team: int | None) -> None:
    """From here on this connection sees, adds and changes only that team's rows (None: no team row at all)."""
    conn.execute("select set_config('classeur.team', %s, false)", ["" if team is None else str(int(team))])


def current_team(conn: psycopg.Connection) -> int | None:
    return conn.execute("select current_team() as team").fetchone()["team"]


def connect(url: str | None = None, *, team: int | None = None,
            application_name: str | None = None) -> psycopg.Connection:
    """As classeur_app, inside `team`. This and set_team are the only places that choose a team."""
    kw = {"application_name": application_name} if application_name is not None else {}
    conn = psycopg.connect(url or app_url(), autocommit=True, row_factory=dict_row, **kw)
    if team is not None:
        set_team(conn, team)
    return conn


def connect_admin(*, team: int | None = None) -> psycopg.Connection:
    """As the superuser. `team` only fills team_id on the rows it adds: a superuser sees every team."""
    return connect(admin_url(), team=team)


def apply_schema(conn: psycopg.Connection) -> None:
    """On a superuser's connection (connect_admin). The tables are only altered when schema.sql changed since the last
    run here: every service applies the schema when it starts, and altering a table while a worker is mid-job can
    deadlock with it (three workers did on 2026-11-25)."""
    text = SCHEMA.read_text()
    digest = hashlib.sha256(text.encode()).hexdigest()
    # The lock keeps the app and the workers from creating the same tables at once on startup.
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(4242)")
        conn.execute("create table if not exists schema_applied (digest text primary key, "
                     "applied_at timestamptz not null default now())")
        if conn.execute("select 1 from schema_applied where digest = %s", [digest]).fetchone() is None:
            conn.execute(text)
            conn.execute("insert into schema_applied (digest) values (%s)", [digest])
        has = conn.execute("select rolpassword is not null as has from pg_authid where rolname = %s", [APP_ROLE]).fetchone()
        password = app_password_to_set(role_has_password=bool(has and has["has"]))
        if password is not None:
            conn.execute(sql.SQL("alter role {} password {}").format(  # ALTER ROLE takes no bind parameters
                sql.Identifier(APP_ROLE), sql.Literal(password)))
        for team in conn.execute("select id from teams order by id").fetchall():
            ensure_agent_login(conn, team["id"])


if __name__ == "__main__":
    import sys

    if sys.argv[1:] != ["migrate"]:
        raise SystemExit("usage: python -m classeur.db migrate")
    refuse_default_secrets()
    with connect_admin() as admin:
        apply_schema(admin)
        from classeur.worker import requeue_unsupported
        requeue_unsupported(admin)
    print("db: schema applied", flush=True)
