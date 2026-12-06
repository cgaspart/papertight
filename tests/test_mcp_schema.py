import psycopg
import pytest
from classeur.agent_tools import open_agent_connection

def version(admin, team):
    return admin.execute("select data_version from teams where id = %s", [team]).fetchone()["data_version"]

def test_a_data_change_bumps_only_its_own_teams_version(admin, conn, conn2):
    before1, before2 = version(admin, 1), version(admin, 2)
    conn.execute("insert into entities (kind, name) values ('company', 'Lumen')")
    assert version(admin, 1) == before1 + 1 and version(admin, 2) == before2

def test_a_status_change_alone_does_not_bump(admin, conn, doc):
    before = version(admin, 1)
    conn.execute("update documents set status = 'done' where id = %s", [doc])
    assert version(admin, 1) == before

def test_the_app_login_still_cannot_update_teams(conn):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("update teams set data_version = 0")

def test_the_model_login_cannot_read_oauth_tables(conn):
    with open_agent_connection(1) as agent, pytest.raises(psycopg.errors.InsufficientPrivilege):
        agent.execute("select * from public.oauth_tokens")

def test_questions_are_chat_unless_said(conn):
    row = conn.execute("insert into questions default values returning source, window_ends_at").fetchone()
    assert row == {"source": "chat", "window_ends_at": None}

def test_one_transaction_with_several_writes_bumps_once(admin, conn):
    before = version(admin, 1)
    with conn.transaction():
        for name in ("A", "B", "C"):
            conn.execute("insert into entities (kind, name) values ('company', %s)", [name])
    assert version(admin, 1) == before + 1

def test_a_document_bumps_when_added_and_when_deleted(admin, conn):
    before = version(admin, 1)
    doc_id = conn.execute("insert into documents (sha256, filename) values ('y', 'y.txt') returning id").fetchone()["id"]
    assert version(admin, 1) == before + 1
    conn.execute("delete from documents where id = %s", [doc_id])
    assert version(admin, 1) == before + 2

def test_a_write_with_no_team_set_changes_no_version(admin):
    admin.execute("select set_config('classeur.team', '', false)")
    before = version(admin, 1)
    admin.execute("insert into entities (team_id, kind, name) values (1, 'company', 'Solo')")
    assert version(admin, 1) == before
