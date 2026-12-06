import httpx
import pytest

from classeur import accounts, oauth
from tests.test_google_sign_in import _back, _start, from_google  # noqa: F401 (a fixture)
from tests.test_oauth import GOOD, fresh_limits, pkce  # noqa: F401 (fresh_limits is autouse)


@pytest.fixture(autouse=True)
def mcp_on(monkeypatch):
    monkeypatch.setenv("MCP_ENABLED", "on")


def test_everything_is_404_while_mcp_is_off(anon, monkeypatch):
    monkeypatch.setenv("MCP_ENABLED", "off")
    for method, path in (("GET", "/.well-known/oauth-authorization-server"), ("GET", "/.well-known/oauth-protected-resource"),
                         ("GET", "/.well-known/oauth-protected-resource/mcp"), ("POST", "/oauth/token"),
                         ("POST", "/oauth/revoke"), ("POST", "/oauth/register"), ("GET", "/oauth/authorize")):
        assert anon.request(method, path).status_code == 404, path


def test_discovery_follows_rfc_9728_and_8414(anon):
    pr = anon.get("/.well-known/oauth-protected-resource")
    assert pr.json() == anon.get("/.well-known/oauth-protected-resource/mcp").json() == {
        "resource": "http://localhost:8000/mcp", "authorization_servers": ["http://localhost:8000"],
        "scopes_supported": ["mcp:read", "mcp:write"], "bearer_methods_supported": ["header"]}
    assert pr.headers["access-control-allow-origin"] == "*"
    md = anon.get("/.well-known/oauth-authorization-server").json()
    assert md["issuer"] == "http://localhost:8000" and md["token_endpoint"] == "http://localhost:8000/oauth/token"
    assert md["authorization_endpoint"] == "http://localhost:8000/oauth/authorize"
    assert md["revocation_endpoint"] == "http://localhost:8000/oauth/revoke"
    assert md["registration_endpoint"] == "http://localhost:8000/oauth/register"
    assert md["response_types_supported"] == ["code"] and md["scopes_supported"] == ["mcp:read", "mcp:write"]
    assert md["code_challenge_methods_supported"] == ["S256"] and md["token_endpoint_auth_methods_supported"] == ["none"]
    assert md["client_id_metadata_document_supported"] is True and md["grant_types_supported"] == ["authorization_code", "refresh_token"]


def test_token_endpoints_take_cross_site_posts_and_the_api_still_does_not(anon):
    evil = {"origin": "https://evil.example", "sec-fetch-site": "cross-site"}
    form = {"grant_type": "authorization_code", "code": "nope", "code_verifier": "x" * 43,
            "client_id": "someone", "redirect_uri": "https://claude.ai/cb"}
    r = anon.post("/oauth/token", data=form, headers=evil)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant" and r.headers["cache-control"] == "no-store"
    assert r.headers["access-control-allow-origin"] == "*"
    assert anon.post("/api/login", json={"email": "a@b.c", "password": "x"}, headers=evil).status_code == 403


def test_a_browser_client_can_preflight_the_token_endpoint(anon):
    r = anon.options("/oauth/token", headers={"origin": "http://localhost:6274", "access-control-request-method": "POST"})
    assert r.status_code == 204 and r.headers["access-control-allow-methods"] == "POST, OPTIONS"
    assert r.headers["access-control-allow-origin"] == "*"
    assert r.headers["access-control-allow-headers"] == "Authorization, Content-Type, MCP-Protocol-Version"


def test_registration_over_http(anon):
    r = anon.post("/oauth/register", json={"client_name": "Cursor", "token_endpoint_auth_method": "none",
                                           "redirect_uris": ["http://127.0.0.1:4100/callback"]})
    assert r.status_code == 201 and r.json()["client_id"]
    bad = anon.post("/oauth/register", content="[1]", headers={"content-type": "application/json"})
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_client_metadata"


def test_revoke_answers_200_for_unknown_tokens_and_400_without_one(anon):
    assert anon.post("/oauth/revoke", data={"token": "nobody"}).status_code == 200
    assert anon.post("/oauth/revoke", data={}).json()["error"] == "invalid_request"


def test_the_app_shell_never_answers_for_mcp_or_oauth_paths(anon):
    assert anon.get("/oauth/anything").status_code == 404 and anon.get("/mcp/extra").status_code == 404


# Part 2: the consent card, connected apps, and coming back after sign-in.

EXPIRED = {"detail": "This authorization request has expired. Start again from your AI app."}


def flow_params(anon):
    client = anon.post("/oauth/register", json=GOOD).json()
    verifier, challenge = pkce()
    return client, verifier, {"response_type": "code", "client_id": client["client_id"],
                              "redirect_uri": GOOD["redirect_uris"][1], "code_challenge": challenge,
                              "code_challenge_method": "S256", "state": "xyz", "scope": "mcp:read"}


def start(browser, anon, **extra):
    """An app sends `browser` to /oauth/authorize; answers the app, its PKCE verifier and the pending request id."""
    oauth_client, verifier, params = flow_params(anon)
    r = browser.get("/oauth/authorize", params=params | extra, follow_redirects=False)
    assert r.status_code == 303
    return oauth_client, verifier, httpx.URL(r.headers["location"]).params["req"]


def connect_app(browser, anon, *, scope="mcp:read", write=False) -> dict:
    """The whole flow, approved by `browser`: answers the tokens the app gets."""
    oauth_client, verifier, req = start(browser, anon, scope=scope)
    url = httpx.URL(browser.post(f"/api/oauth/requests/{req}/approve", json={"write": write}).json()["redirect"])
    return anon.post("/oauth/token", data={"grant_type": "authorization_code", "code": url.params["code"],
                                           "code_verifier": verifier, "client_id": oauth_client["client_id"],
                                           "redirect_uri": GOOD["redirect_uris"][1]}).json()


def mcp_events(monkeypatch) -> list:
    events = []
    monkeypatch.setattr("classeur.app.telemetry.record", lambda event, **fields: events.append((event, fields))
                        if event.startswith("mcp.") else None)
    return events


def test_signed_out_authorize_goes_to_sign_in_and_password_login_comes_back(anon, admin):
    admin.execute("insert into users (team_id, name, email, password_hash) values (1, 'C', 'c@example.com', %s) "
                  "returning id", [accounts.hash_password("correct horse battery")])
    _, _, params = flow_params(anon)
    r = anon.get("/oauth/authorize", params=params, follow_redirects=False)
    req = httpx.URL(r.headers["location"]).params["req"]
    r = anon.get(f"/oauth/authorize?req={req}", follow_redirects=False)
    assert r.headers["location"] == "/sign-in" and anon.cookies["oauth_next"] == req
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=600" in cookie and "path=/" in cookie
    assert "secure" not in cookie  # on localhost only
    r = anon.post("/api/login", json={"email": "c@example.com", "password": "correct horse battery"})
    assert r.json()["next"] == f"/oauth/authorize?req={req}" and "oauth_next" not in anon.cookies


def test_google_sign_in_comes_back_to_the_consent_card(anon, admin, monkeypatch, from_google):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "sec")
    admin.execute("insert into users (team_id, name, email, google_sub, first_visit_done) "
                  "values (1, 'Bo', 'bo@gmail.com', 'g2', true)")
    _, _, req = start(anon, anon)
    anon.get(f"/oauth/authorize?req={req}", follow_redirects=False)
    r = _back(anon, _start(anon))
    assert r.headers["location"] == f"/oauth/authorize?req={req}" and "oauth_next" not in anon.cookies


def test_a_stale_oauth_next_is_ignored(anon, admin, monkeypatch, from_google):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "sec")
    admin.execute("insert into users (team_id, name, email, password_hash, google_sub, first_visit_done) "
                  "values (1, 'Bo', 'bo@gmail.com', %s, 'g2', true)", [accounts.hash_password("correct horse battery")])
    anon.cookies.set("oauth_next", "gone")
    r = anon.post("/api/login", json={"email": "bo@gmail.com", "password": "correct horse battery"})
    assert r.status_code == 200 and "next" not in r.json()
    assert any(c.startswith('oauth_next=""') for c in r.headers.get_list("set-cookie"))  # spent all the same
    anon.cookies.clear()
    anon.cookies.set("oauth_next", "https://evil.example/")
    r = _back(anon, _start(anon))
    assert r.headers["location"] == "/home"


def test_consent_then_token_end_to_end(client, anon):
    oauth_client, verifier, params = flow_params(anon)
    req = httpx.URL(client.get("/oauth/authorize", params=params, follow_redirects=False).headers["location"]).params["req"]
    card = client.get(f"/api/oauth/requests/{req}").json()
    assert card == {"client_name": "Claude Code", "client_host": "claude.ai", "email": "camille@example.com",
                    "write_offered": False, "refused": None}
    url = httpx.URL(client.post(f"/api/oauth/requests/{req}/approve", json={"write": False}).json()["redirect"])
    assert url.params["state"] == "xyz"
    tokens = anon.post("/oauth/token", data={"grant_type": "authorization_code", "code": url.params["code"],
                                              "code_verifier": verifier, "client_id": oauth_client["client_id"],
                                              "redirect_uri": GOOD["redirect_uris"][1]}).json()
    assert tokens["token_type"] == "Bearer"


def test_a_team_outside_mcp_teams_is_refused_and_gets_no_code(client, anon, monkeypatch):
    monkeypatch.setenv("MCP_TEAMS", "2")
    _, _, params = flow_params(anon)
    req = httpx.URL(client.get("/oauth/authorize", params=params, follow_redirects=False).headers["location"]).params["req"]
    assert client.get(f"/api/oauth/requests/{req}").json()["refused"] == "team"
    r = client.post(f"/api/oauth/requests/{req}/approve", json={"write": False})
    assert r.status_code == 403 and r.json() == {"detail": "This workspace cannot connect AI apps yet."}


def test_a_free_team_with_an_app_is_refused_a_second_one(client, anon, admin, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    events = mcp_events(monkeypatch)
    connect_app(client, anon)
    other = anon.post("/oauth/register", json=GOOD | {"client_name": "Cursor",
                                                      "redirect_uris": ["cursor://anysphere.cursor-mcp/cb"]}).json()
    _, challenge = pkce()
    r = client.get("/oauth/authorize", follow_redirects=False, params={
        "response_type": "code", "client_id": other["client_id"], "redirect_uri": "cursor://anysphere.cursor-mcp/cb",
        "code_challenge": challenge, "code_challenge_method": "S256"})
    req = httpx.URL(r.headers["location"]).params["req"]
    assert client.get(f"/api/oauth/requests/{req}").json()["refused"] == "apps"
    r = client.post(f"/api/oauth/requests/{req}/approve", json={"write": False})
    assert r.status_code == 403 and r.json() == {
        "detail": "You have reached your plan's number of connected apps. Revoke one on your account page or upgrade."}
    assert events[-1] == ("mcp.limit_reached", {"kind": "connected_apps", "plan": "free"})
    assert len(oauth.team_grants(admin, 1)) == 1


def test_connected_apps_can_be_listed_narrowed_and_revoked(client, anon, admin, monkeypatch):
    events = mcp_events(monkeypatch)
    tokens = connect_app(client, anon, scope="mcp:read mcp:write", write=True)
    [grant] = client.get("/api/oauth/grants").json()["grants"]
    assert grant["scopes"] == ["mcp:read", "mcp:write"] and grant["client_name"] == "Claude Code"
    assert set(grant) == {"id", "client_name", "client_host", "scopes", "created_at", "last_used_at"}
    r = client.patch(f"/api/oauth/grants/{grant['id']}", json={"write": False})
    assert r.status_code == 200 and r.json()["scopes"] == ["mcp:read"]
    assert oauth.verify(admin, tokens["access_token"])["scopes"] == ["mcp:read"]  # live tokens lose it at once
    r = client.patch(f"/api/oauth/grants/{grant['id']}", json={"write": True})
    assert r.status_code == 409 and r.json() == {"detail": "Write access needs a new authorization from the app."}
    assert client.patch("/api/oauth/grants/999999", json={"write": False}).status_code == 404
    assert client.delete(f"/api/oauth/grants/{grant['id']}").status_code == 200
    assert oauth.verify(admin, tokens["access_token"]) is None
    assert client.get("/api/oauth/grants").json() == {"grants": []}
    assert client.delete(f"/api/oauth/grants/{grant['id']}").status_code == 404
    assert [e for e, _ in events] == ["mcp.oauth_authorized", "mcp.oauth_revoked"]
    assert events[0][1] == {"client_host": "claude.ai", "write": True}
    assert events[1][1] == {"via": "me", "grant_id": grant["id"]}


def test_denying_sends_the_browser_back_with_access_denied(client, anon, monkeypatch):
    events = mcp_events(monkeypatch)
    _, _, req = start(client, anon)
    url = httpx.URL(client.post(f"/api/oauth/requests/{req}/deny").json()["redirect"])
    assert (url.host, url.params["error"], url.params["state"]) == ("claude.ai", "access_denied", "xyz")
    assert events == [("mcp.oauth_denied", {"client_host": "claude.ai"})]


def test_an_ended_or_unknown_request_is_404_with_a_sentence(client, anon, admin):
    _, _, req = start(client, anon)
    admin.execute("update oauth_pending_requests set expires_at = now() - interval '1 second'")
    for r in (client.get(f"/api/oauth/requests/{req}"), client.get("/api/oauth/requests/nope"),
              client.post(f"/api/oauth/requests/{req}/approve", json={"write": False}),
              client.post(f"/api/oauth/requests/{req}/deny")):
        assert (r.status_code, r.json()) == (404, EXPIRED)


def test_every_bad_request_stops_on_a_plain_page_and_never_redirects(anon):
    """Registration is open to anyone, so a redirect on error would make example.test bounce to any page (RFC 9700
    4.11.2). The browser only goes to an app's redirect_uri once the person has acted on the consent card."""
    _, _, params = flow_params(anon)
    phish = anon.post("/oauth/register", json=GOOD | {"redirect_uris": ["https://phish.example/sign-in"]}).json()
    for bad in ({"scope": "admin"}, {"response_type": "token"}, {"code_challenge_method": "plain"},
                {"resource": "https://evil.example/mcp"}, {"redirect_uri": "https://evil.example/cb"},
                {"client_id": "nobody"},
                {"client_id": phish["client_id"], "redirect_uri": "https://phish.example/sign-in", "response_type": "token"}):
        r = anon.get("/oauth/authorize", params=params | bad, follow_redirects=False)
        assert r.status_code == 400 and r.headers["content-type"].startswith("text/plain"), bad
        assert "location" not in r.headers and not any(s in r.text for s in ("xyz", "claude.ai", "evil", "phish")), bad


def test_authorize_is_capped_per_address_but_coming_back_is_not(anon):
    for _ in range(30):
        assert anon.get("/oauth/authorize", params={"client_id": "nobody"}).status_code == 400
    r = anon.get("/oauth/authorize", params={"client_id": "nobody"})
    assert r.status_code == 429 and r.headers["content-type"].startswith("text/plain")
    assert anon.get("/oauth/authorize?req=abc", follow_redirects=False).status_code == 303


def test_signed_in_the_card_is_the_apps_page_never_indexed(client, anon, tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text('<html lang="en"><head><meta name="robots" content="index"></head></html>')
    monkeypatch.setenv("WEB_DIST", str(tmp_path))
    _, _, req = start(client, anon)
    r = client.get(f"/oauth/authorize?req={req}", follow_redirects=False)
    assert r.status_code == 200 and r.headers["x-robots-tag"] == "noindex, nofollow"
    assert 'content="noindex, nofollow"' in r.text and "oauth_next" not in r.headers.get("set-cookie", "")


def test_the_consent_and_grant_routes_are_404_while_mcp_is_off(client, monkeypatch):
    monkeypatch.setenv("MCP_ENABLED", "off")
    for method, path in (("GET", "/api/oauth/requests/x"), ("POST", "/api/oauth/requests/x/approve"),
                         ("POST", "/api/oauth/requests/x/deny"), ("GET", "/api/oauth/grants"),
                         ("PATCH", "/api/oauth/grants/1"), ("DELETE", "/api/oauth/grants/1")):
        assert client.request(method, path, json={"write": False}).status_code == 404, path
    assert "mcp_url" not in client.get("/api/session").json()


def test_session_shows_the_mcp_url_only_when_enabled_and_allowed(client, monkeypatch):
    assert client.get("/api/session").json()["mcp_url"] == "http://localhost:8000/mcp"
    monkeypatch.setenv("MCP_TEAMS", "2")
    assert "mcp_url" not in client.get("/api/session").json()
