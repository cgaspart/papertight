import os
from pathlib import Path

import psycopg
import pytest

from classeur.db import apply_schema, as_app, connect, ensure_agent_login

# The superuser's URL for the test database. The tests themselves run as classeur_app, inside team 1.
TEST_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://classeur:classeur@db:5432/classeur_test")


@pytest.fixture(scope="session")
def _test_db():
    server, name = TEST_URL.rsplit("/", 1)
    with psycopg.connect(f"{server}/postgres", autocommit=True) as admin:
        if not admin.execute("select 1 from pg_database where datname = %s", [name]).fetchone():
            admin.execute(f'create database "{name}"')
    with connect(TEST_URL) as c:
        c.execute("drop table if exists schema_applied")  # a full apply every session: a test may have broken the last
        apply_schema(c)
    return as_app(TEST_URL)  # read before any test changes DATABASE_URL: the password the app itself would use


@pytest.fixture
def admin(_test_db, monkeypatch):
    """The superuser's connection, which skips the row rules: what the owner's tools use. Rows it adds go to team 1."""
    monkeypatch.setenv("DATABASE_ADMIN_URL", TEST_URL)
    monkeypatch.setenv("DATABASE_URL", _test_db)
    monkeypatch.setattr("classeur.queue.RETRY_DELAY_S", 0, raising=False)  # retries run at once in tests
    with connect(TEST_URL, team=1) as c:
        c.execute("truncate teams, team_billing, billing_webhook_events, users, invites, sessions, oauth_clients, oauth_pending_requests, oauth_grants, oauth_auth_codes, oauth_tokens, waitlist, mail_log, resend_webhook_events, daily_counts, "
                  "weekly_emails, weekly_replies, nudge_emails, dismissals, action_tokens, documents, elements, jobs, ocr_runs, entities, records, "
                  "facts, links, corrections, correction_proposals, correction_conflicts, translations, eval_runs "
                  "restart identity cascade")
        c.execute("insert into teams (name) values ('Team 1')")
        yield c


@pytest.fixture
def conn(admin):
    """The app's own login, signed in as team 1."""
    with connect(team=1) as c:
        yield c


@pytest.fixture
def conn2(admin, conn):
    """A second team, signed in on its own connection (team 2), with its own model login."""
    team = admin.execute("insert into teams (name) values ('Team 2') returning id").fetchone()["id"]
    ensure_agent_login(admin, team)
    with connect(team=team) as c:
        yield c


@pytest.fixture
def doc(conn):
    return conn.execute("insert into documents (sha256, filename) values ('x', 'x.txt') returning id").fetchone()["id"]


def _instance_settings() -> tuple[str, ...]:
    """The install-level settings of .env.example, minus the database logins the tests connect with."""
    keep = {"POSTGRES_PASSWORD", "APP_DB_PASSWORD", "AGENT_DB_PASSWORD"}
    example = Path(__file__).resolve().parent.parent / ".env.example"
    if not example.exists():
        return ()
    names = (line.split("=", 1)[0].strip() for line in example.read_text().splitlines()
             if "=" in line and not line.lstrip().startswith("#"))
    return tuple(n for n in names if n and n not in keep)


_INSTANCE_SETTINGS = _instance_settings()


@pytest.fixture(autouse=True)
def _code_defaults(monkeypatch):
    """Tests start from the code's defaults, not from the instance's .env: inside the containers Compose sets
    NOINDEX=on, LOCAL_OCR=on, the LLM endpoint and the rest, which CI does not. A test sets what it needs. Telemetry
    is the exception: it is on, since many tests check what was recorded."""
    for name in _INSTANCE_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEMO_TELEMETRY", "on")  # many tests read the events; it is written to a per-test DATA_DIR


@pytest.fixture(autouse=True)
def _isolate_telemetry(tmp_path_factory, monkeypatch):
    """Tests never write telemetry into the real DATA_DIR (or share a store across tests)."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path_factory.mktemp("data")))


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return tmp_path


def _signed_in(admin, team: int, name: str, email: str, *, is_admin: bool = False):
    """A browser signed in as a new person of `team`. No lifespan: the session fixture already applied the schema."""
    from fastapi.testclient import TestClient

    from classeur import accounts
    from classeur.app import COOKIE, app  # imported here so the other tests don't need the app

    user = admin.execute("""insert into users (team_id, name, email, is_admin, password_hash)
                            values (%s, %s, %s, %s, 'set elsewhere') returning id""",
                         [team, name, email, is_admin]).fetchone()["id"]
    browser = TestClient(app, base_url="http://localhost")
    browser.cookies.set(COOKIE, accounts.open_session(admin, user))
    return browser


@pytest.fixture
def anon(conn, data_dir):
    """A browser with no session."""
    from fastapi.testclient import TestClient

    from classeur.app import app

    return TestClient(app, base_url="http://localhost")


@pytest.fixture
def client(conn, admin, data_dir):
    """Camille, a guest in team 1."""
    return _signed_in(admin, 1, "Camille", "camille@example.com")


@pytest.fixture
def client2(conn2, admin, data_dir):
    """Sam, a guest in team 2."""
    return _signed_in(admin, 2, "Sam", "sam@example.com")


@pytest.fixture
def owner_client(conn, admin, data_dir):
    """The owner: an admin in team 1."""
    return _signed_in(admin, 1, "Owner", "owner@example.com", is_admin=True)
