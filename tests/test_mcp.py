"""/mcp: OAuth bearer tokens in front of read-only tools that answer with links into the app, one team at a time."""
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from classeur import mcp_server, mcp_tools, oauth, search, usage
from classeur.app import app
from classeur.identity import save_me
from classeur.resolve import resolve_all
from tests.helpers import ME, doc_with, extracted, invoice_answer
from tests.test_oauth import GOOD, fresh_limits, pkce  # noqa: F401 (fresh_limits is autouse)
from tests.test_sql_sandbox import sandbox  # noqa: F401 (a fixture)

TOOLS = {"get_workspace_overview", "browse_documents", "get_document", "search_passages", "open_passage",
         "list_entities", "get_entity", "run_sql"}
BASE = "http://localhost:8000"
LUMEN = {"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}}
US = {"name": "Atelier Exemple SARL"}


@pytest.fixture(autouse=True)
def fresh_rate_limits(monkeypatch):
    monkeypatch.setattr(mcp_server, "limiter", mcp_server.RateLimiter())  # Free allows 12 calls a minute across tests
    monkeypatch.setattr(mcp_server, "_slots", {})  # a semaphore that ever waited belongs to that test's event loop


@pytest.fixture
def mcp_client(conn, admin, data_dir, monkeypatch):
    monkeypatch.setenv("MCP_ENABLED", "on")
    with TestClient(app, base_url="http://localhost") as c:  # the session manager only runs inside the lifespan
        yield c


@pytest.fixture
def one(conn, data_dir):
    """Team 1: who they are, and an invoice from Lumen read into five elements."""
    save_me(conn, ME)
    invoice = extracted(conn, invoice_answer(LUMEN, US))
    resolve_all(conn)
    lumen = conn.execute("select id from entities where name = 'Lumen Studio SAS'").fetchone()["id"]
    element = conn.execute("select min(id) as id from elements where document_id = %s", [invoice]).fetchone()["id"]
    return {"invoice": invoice, "lumen": lumen, "element": element}


@pytest.fixture
def query_vector(monkeypatch):
    vector = [0.0] * 1024
    vector[0] = 1.0
    monkeypatch.setattr(search, "embed", lambda texts, query=False: [vector for _ in texts])


def token_for(admin, conn, team: int, email: str, *, is_admin=False) -> str:
    """A grant and access token made through oauth.start_request, approve and token, as Task 4's tests do."""
    user = admin.execute("insert into users (team_id, name, email, is_admin) values (%s, 'C', %s, %s) returning id",
                         [team, email, is_admin]).fetchone()["id"]
    client = oauth.register_client(conn, GOOD, ip="192.0.2.1")
    verifier, challenge = pkce()
    req = oauth.start_request(conn, {"response_type": "code", "client_id": client["client_id"],
                                     "redirect_uri": GOOD["redirect_uris"][1], "code_challenge": challenge,
                                     "code_challenge_method": "S256"})
    code = httpx.URL(oauth.approve(conn, req, user_id=user, team_id=team, write=False)).params["code"]
    return oauth.token(conn, {"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                              "client_id": client["client_id"], "redirect_uri": GOOD["redirect_uris"][1]})["access_token"]


def recorded(monkeypatch) -> list[dict]:
    """The telemetry entries written from now on, with the ids bound to them."""
    events = []
    monkeypatch.setattr("classeur.telemetry_store.append", events.append)
    return events


def post(client, token, method, params=None, **headers) -> httpx.Response:
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                       headers={"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream",
                                "mcp-protocol-version": "2025-11-25", **headers})


def call(client, token, method, params=None) -> dict:
    """POST /mcp with one JSON-RPC request; returns the JSON-RPC body."""
    r = post(client, token, method, params)
    assert r.status_code == 200, r.text
    return r.json()


def tool(client, token, name, **args) -> dict:
    return call(client, token, "tools/call", {"name": name, "arguments": args})["result"]


def test_no_token_gets_401_pointing_at_the_resource_metadata(mcp_client):
    r = mcp_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource"'
    assert post(mcp_client, "not-a-token", "tools/list").status_code == 401


def test_mcp_is_404_while_off(mcp_client, admin, conn, monkeypatch):
    token = token_for(admin, conn, 1, "c@example.com")
    monkeypatch.setenv("MCP_ENABLED", "off")
    assert post(mcp_client, token, "tools/list").status_code == 404


def test_the_public_host_reaches_the_tools(conn, admin, data_dir, monkeypatch):
    monkeypatch.setenv("MCP_ENABLED", "on")
    monkeypatch.setenv("PUBLIC_HOSTS", "papertight.test")
    monkeypatch.setattr("classeur.app.refuse_default_secrets", lambda: None)  # the test database keeps its default password
    token = token_for(admin, conn, 1, "c@example.com")
    with TestClient(app, base_url="https://papertight.test") as c:
        assert "tools" in call(c, token, "tools/list")["result"]
        assert post(c, token, "tools/list", origin="https://papertight.test").status_code == 200


def test_only_post_reaches_the_server(mcp_client, admin, conn):
    """Stateless: a GET stream would never end and there is no session to DELETE."""
    token = token_for(admin, conn, 1, "c@example.com")
    for method in ("GET", "DELETE"):
        r = mcp_client.request(method, "/mcp", headers={"authorization": f"Bearer {token}",
                                                        "accept": "text/event-stream"})
        assert r.status_code == 405 and r.headers["allow"] == "POST", method


def test_an_untrusted_origin_is_refused(mcp_client, admin, conn):
    token = token_for(admin, conn, 1, "c@example.com")
    r = mcp_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={"authorization": f"Bearer {token}", "origin": "https://evil.example"})
    assert r.status_code == 403


def test_tools_list_is_read_only_and_free(mcp_client, admin, conn):
    token = token_for(admin, conn, 1, "c@example.com")
    tools = call(mcp_client, token, "tools/list")["result"]["tools"]
    assert {t["name"] for t in tools} == TOOLS
    hints = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
    assert all(t["annotations"].items() >= hints.items() for t in tools)
    assert not any("lang" in t["inputSchema"].get("properties", {}) for t in tools)
    assert admin.execute("select count(*) as n from questions").fetchone()["n"] == 0


def test_each_tool_answers_with_deep_links(mcp_client, admin, conn, one, query_vector):
    token = token_for(admin, conn, 1, "c@example.com")
    doc, el, lumen = one["invoice"], one["element"], one["lumen"]
    overview = tool(mcp_client, token, "get_workspace_overview")["structuredContent"]
    me = conn.execute("select id from entities where is_me").fetchone()["id"]
    assert [(e["name"], e["url"]) for e in overview["who_i_am"]] == [("Atelier Exemple SARL", f"{BASE}/entities/{me}")]
    assert overview["documents"] == {"total": 1, "read": 1, "processing": 0}
    browse = tool(mcp_client, token, "browse_documents")["structuredContent"]
    assert [(d["url"], d["amount_gross"]) for d in browse["documents"]] == [(f"{BASE}/documents/{doc}", "1234.56")]
    page = tool(mcp_client, token, "get_document", document_id=doc)["structuredContent"]
    assert page["document"]["url"] == f"{BASE}/documents/{doc}" and page["document"]["stage"]
    assert page["elements"][0]["url"] == f"{BASE}/documents/{doc}#e{el}" and page["elements_total"] == 5
    record = page["records"][0]
    assert record["payment_detail"]["status"] == record["payment_status"] and record["amount_gross"] == "1234.56"
    hits = tool(mcp_client, token, "search_passages", query="line")["structuredContent"]
    assert f"[e{el}]" in hits["text"] and hits["links"][f"e{el}"] == f"{BASE}/documents/{doc}#e{el}"
    around = tool(mcp_client, token, "open_passage", element_id=el + 2, around=1)["structuredContent"]
    assert set(around["links"]) == {f"e{el + 1}", f"e{el + 2}", f"e{el + 3}"}
    assert around["links"][f"e{el + 2}"].endswith(f"/documents/{doc}#e{el + 2}")
    listed = tool(mcp_client, token, "list_entities", q="lumen")["structuredContent"]
    assert [e["url"] for e in listed["entities"]] == [f"{BASE}/entities/{lumen}"]
    company = tool(mcp_client, token, "get_entity", entity_id=lumen)["structuredContent"]
    assert company["entity"]["url"].endswith(f"/entities/{lumen}")
    assert company["invoices"][0]["url"] == f"{BASE}/documents/{doc}"


def test_team_two_never_sees_team_one(mcp_client, admin, conn, conn2, one, query_vector):
    sam = token_for(admin, conn, 2, "sam@example.com")
    for name, args, refusal in (
            ("get_document", {"document_id": one["invoice"]}, f"There is no document {one['invoice']} in this workspace."),
            ("open_passage", {"element_id": one["element"]}, f"There is no element {one['element']} in this workspace."),
            ("get_entity", {"entity_id": one["lumen"]}, f"There is no company or person {one['lumen']} in this workspace.")):
        result = tool(mcp_client, sam, name, **args)
        assert result["isError"] is True and result["content"][0]["text"] == refusal
    assert tool(mcp_client, sam, "browse_documents")["structuredContent"]["documents"] == []
    assert tool(mcp_client, sam, "list_entities")["structuredContent"]["entities"] == []
    assert tool(mcp_client, sam, "search_passages", query="line")["structuredContent"] == {"text": "no hits", "links": {}}
    overview = tool(mcp_client, sam, "get_workspace_overview")["structuredContent"]
    assert overview["totals"] == [] and overview["who_i_am"] == [] and overview["documents"]["total"] == 0


def test_an_admin_gets_no_admin_fields(mcp_client, admin, conn):
    failed = conn.execute("insert into documents (sha256, filename, kind, status, error, parsed, progress) "
                          "values ('f', 'broken.pdf', 'pdf', 'failed', 'Traceback (most recent call last)', "
                          "'{\"pages\": 3}', '{\"done\": 1}') returning id").fetchone()["id"]
    token = token_for(admin, conn, 1, "owner@example.com", is_admin=True)
    for name, args in (("get_document", {"document_id": failed}), ("browse_documents", {})):
        result = tool(mcp_client, token, name, **args)
        text = json.dumps(result)
        assert "Traceback" not in text
        assert not any(f'"{key}":' in text for key in ("error", "parsed", "progress", "steps", "stage_since"))
        shown = result["structuredContent"]
        assert (shown["document"] if name == "get_document" else shown["documents"][0])["status"] == "failed"


def test_a_revoked_token_stops_at_once(mcp_client, admin, conn):
    token = token_for(admin, conn, 1, "c@example.com")
    assert "tools" in call(mcp_client, token, "tools/list")["result"]
    oauth.revoke(conn, token)
    assert post(mcp_client, token, "tools/list").status_code == 401


def test_a_team_taken_off_mcp_teams_gets_403(mcp_client, admin, conn, monkeypatch):
    token = token_for(admin, conn, 1, "c@example.com")
    monkeypatch.setenv("MCP_TEAMS", "1")
    assert post(mcp_client, token, "tools/list").status_code == 200
    monkeypatch.setenv("MCP_TEAMS", "7")
    assert post(mcp_client, token, "tools/list").status_code == 403


def test_large_documents_are_paged_and_lists_capped(mcp_client, admin, conn):
    big = doc_with(conn, *[f"row {n}" for n in range(120)], filename="big.pdf")
    conn.execute("insert into entities (kind, name) select 'company', 'Company ' || n from generate_series(1, 250) n")
    token = token_for(admin, conn, 1, "c@example.com")
    page = tool(mcp_client, token, "get_document", document_id=big)["structuredContent"]
    assert len(page["elements"]) == 50 and page["elements_total"] == 120
    assert len(tool(mcp_client, token, "get_document", document_id=big, elements_limit=500)["structuredContent"]["elements"]) == 100
    rest = tool(mcp_client, token, "get_document", document_id=big, elements_offset=100)["structuredContent"]["elements"]
    assert [e["text"] for e in rest] == [f"row {n}" for n in range(100, 120)]
    listed = tool(mcp_client, token, "list_entities", limit=1000)["structuredContent"]
    assert len(listed["entities"]) == 200 and listed["total"] == 250 and listed["next_offset"] == 200
    rest = tool(mcp_client, token, "list_entities", offset=200, limit=1000)["structuredContent"]
    assert len(rest["entities"]) == 50 and rest["next_offset"] is None
    assert {e["id"] for e in listed["entities"]}.isdisjoint(e["id"] for e in rest["entities"])
    one = tool(mcp_client, token, "list_entities", q="company 250")["structuredContent"]
    assert one["total"] == 1 and one["next_offset"] is None


def test_a_cut_list_says_how_long_it_really_is():
    answer = mcp_tools._capped({"invoices": list(range(250)), "payments": [1]}, "invoices", "payments")
    assert answer == {"invoices": list(range(200)), "payments": [1], "truncated": {"invoices": 250}}


def test_free_parallel_calls_charge_one_question_and_the_cap_refuses_with_the_date(mcp_client, admin, conn, monkeypatch):
    token = token_for(admin, conn, 1, "c@example.com")
    events = recorded(monkeypatch)
    monkeypatch.setenv("TELEMETRY_FULL_TEAMS", "1")  # client_host is kept for the owner's team only
    monkeypatch.setenv("BILLING_ENABLED", "on")  # after the lifespan, which would want Polar's settings
    with ThreadPoolExecutor(3) as pool:
        answers = list(pool.map(lambda _: tool(mcp_client, token, "list_entities"), range(3)))
    assert not any(a.get("isError") for a in answers)
    assert admin.execute("select count(*) as n from questions where source = 'mcp'").fetchone()["n"] == 1
    for _ in range(30):
        conn.execute("insert into questions default values")
    admin.execute("update questions set window_ends_at = now() - interval '1 second' where source = 'mcp'")
    refused = tool(mcp_client, token, "list_entities")
    resets = usage.of_team(conn, 1)["resets_at"][:10]
    assert refused["isError"] is True and refused["content"][0]["text"] == (
        f"The monthly question limit is reached. It resets on {resets}. Upgrade at {BASE}/me.")
    called = [e for e in events if e["event"] == "mcp.tool_called"]
    assert sorted(c["failed"] for c in called) == [False, False, False, True]
    assert all(c["tool"] == "list_entities" and c["plan"] == "free" and c["client_host"] == "claude.ai"
               and c["team_id"] == 1 and c["user_id"] and c["elapsed_ms"] >= 0 for c in called)
    assert [(e["kind"], e["plan"], e["team_id"]) for e in events if e["event"] == "mcp.limit_reached"] == [
        ("free_questions", "free", 1)]


def test_over_the_rate_limit_the_call_is_refused(mcp_client, admin, conn, monkeypatch):
    token = token_for(admin, conn, 1, "c@example.com")
    events = recorded(monkeypatch)
    monkeypatch.setattr(mcp_server.limiter, "hit", lambda *args: True)
    refused = tool(mcp_client, token, "list_entities")
    assert refused["isError"] is True
    assert refused["content"][0]["text"] == "Too many requests from this workspace. Try again in a minute."
    assert [e["kind"] for e in events if e["event"] == "mcp.limit_reached"] == ["rate_limit"]
    assert admin.execute("select count(*) as n from questions").fetchone()["n"] == 0


def test_run_sql_answers_with_rows_from_the_teams_snapshot(mcp_client, admin, conn, one, sandbox):
    token = token_for(admin, conn, 1, "c@example.com")
    result = tool(mcp_client, token, "run_sql", query="select name from entities where not is_me order by name")
    assert result["structuredContent"]["text"].splitlines() == ["name", "Lumen Studio SAS", "(1 row)"]
    description = next(t for t in call(mcp_client, token, "tools/list")["result"]["tools"] if t["name"] == "run_sql")
    assert "payment_evidence" in description["description"] and f"{BASE}/documents/" in description["description"]


def test_a_refused_statement_is_an_error_result(mcp_client, admin, conn, sandbox):
    token = token_for(admin, conn, 1, "c@example.com")
    result = tool(mcp_client, token, "run_sql", query="drop table entities")
    assert result["isError"] is True
    assert result["content"][0]["text"] == "error: only one read-only statement (select, with, values, table or from) runs here"


def test_mcp_flows_never_record_tokens_codes_or_verifiers(mcp_client, admin, conn, data_dir):
    """The whole consent flow, a refresh, a tool call and a revoke: no secret is in any stored telemetry payload."""
    import sqlite3

    from classeur import telemetry_store
    from tests.conftest import _signed_in
    from tests.test_oauth_routes import flow_params

    browser = _signed_in(admin, 1, "Camille", "camille@example.com")
    oauth_client, verifier, params = flow_params(mcp_client)
    req = httpx.URL(browser.get("/oauth/authorize", params=params, follow_redirects=False).headers["location"]).params["req"]
    code = httpx.URL(browser.post(f"/api/oauth/requests/{req}/approve", json={"write": False}).json()["redirect"]).params["code"]
    form = {"client_id": oauth_client["client_id"], "redirect_uri": GOOD["redirect_uris"][1]}
    first = mcp_client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                                  "code_verifier": verifier, **form}).json()
    second = mcp_client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": first["refresh_token"], **form}).json()
    assert second["access_token"]
    tool(mcp_client, second["access_token"], "get_workspace_overview")
    assert mcp_client.post("/oauth/revoke", data={"token": second["refresh_token"]}).status_code == 200

    with sqlite3.connect(telemetry_store.database_path()) as db:
        stored = " ".join(str(value) for row in db.execute("select * from events") for value in row)
    assert "mcp.tool_called" in stored and "mcp.oauth_authorized" in stored  # the events were written at all
    for secret in (code, verifier, first["access_token"], first["refresh_token"], second["access_token"], second["refresh_token"]):
        assert secret not in stored
