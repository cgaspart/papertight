import base64
import collections
import hashlib
import secrets
import socket
import threading
import time

import httpcore
import httpx
import pytest
from classeur import oauth


@pytest.fixture(autouse=True)
def fresh_limits():
    """Registration and authorization counts and failed CIMD fetches live in memory: every test starts with none."""
    oauth._registrations.clear()
    oauth._failed_fetches.clear()
    oauth._authorizations.clear()


GOOD = {"client_name": "Claude Code", "token_endpoint_auth_method": "none",
        "redirect_uris": ["http://127.0.0.1:33418/callback", "https://claude.ai/api/mcp/auth_callback"]}

def test_registration_takes_a_public_client(conn):
    got = oauth.register_client(conn, GOOD, ip="203.0.113.7")
    assert got["token_endpoint_auth_method"] == "none" and oauth.get_client(conn, got["client_id"])["name"] == "Claude Code"

@pytest.mark.parametrize("change", [{"token_endpoint_auth_method": "client_secret_basic"},
                                    {"redirect_uris": ["https://10.0.0.5/cb"]},
                                    {"redirect_uris": ["http://example.com/cb"]},
                                    {"redirect_uris": ["javascript:alert(1)"]},
                                    {"redirect_uris": ["data:text/html,x"]},
                                    {"redirect_uris": ["JavaScript:alert(1)"]},
                                    {"redirect_uris": ["callback"]},
                                    {"redirect_uris": ["claude.ai"]}])
def test_registration_refuses_secrets_private_hosts_and_plain_http(conn, change):
    with pytest.raises(oauth.OAuthError) as e:
        oauth.register_client(conn, GOOD | change, ip="203.0.113.7")
    assert e.value.error in ("invalid_client_metadata", "invalid_redirect_uri")

@pytest.mark.parametrize("uri", ["https://localhost/cb", "https://app.localhost/cb", "https://printer.local/cb",
                                 "https://db.internal./cb", "https://127.1/cb", "https://[fd00::1]/cb",
                                 "https://claude.ai/cb#x", "https://me@claude.ai/cb"])
def test_registration_refuses_local_names_without_a_lookup(conn, uri):
    with pytest.raises(oauth.OAuthError):
        oauth.register_client(conn, GOOD | {"redirect_uris": [uri]}, ip="203.0.113.7")

def test_a_host_browsers_read_differently_is_refused_everywhere(conn, monkeypatch):
    """Browsers read a backslash in an https URL as a slash: the first one goes to evil.example, not claude.ai."""
    for bad in ("https://evil.example\\.claude.ai/cb", "https://evil%2eexample/cb", "cursor://evil.example\\.cursor/cb"):
        with pytest.raises(oauth.OAuthError):
            oauth.register_client(conn, GOOD | {"redirect_uris": [bad]}, ip="203.0.113.7")
        assert not oauth.redirect_allowed({"redirect_uris": [bad]}, bad)
    assert oauth.redirect_allowed({"redirect_uris": ["https://claude.ai/cb"]}, "https://claude.ai/cb")
    _, calls = cimd(monkeypatch)
    looked = []
    monkeypatch.setattr(oauth, "_resolve", lambda host: looked.append(host) or ["93.184.216.34"])
    assert oauth.get_client(conn, "https://evil.example\\.client.example/meta.json") is None and looked == calls == []

def test_loopback_registration_obeys_the_flag(conn, monkeypatch):
    monkeypatch.setenv("MCP_ALLOW_LOCALHOST_REDIRECT", "off")
    with pytest.raises(oauth.OAuthError):
        oauth.register_client(conn, GOOD | {"redirect_uris": ["http://127.0.0.1:5000/cb"]}, ip="203.0.113.7")

def test_registration_is_capped_per_address_per_hour(conn):
    for _ in range(20):
        oauth.register_client(conn, GOOD, ip="198.51.100.1")
    with pytest.raises(oauth.OAuthError) as e:
        oauth.register_client(conn, GOOD, ip="198.51.100.1")
    assert e.value.status == 429

def test_the_address_limits_count_an_ipv6_address_by_its_64(conn, monkeypatch):
    monkeypatch.setattr(oauth, "REGISTRATIONS_PER_HOUR", 2)
    monkeypatch.setattr(oauth, "AUTHORIZATIONS_PER_10_MINUTES", 2)
    for ip in ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9"):
        oauth.register_client(conn, GOOD, ip=ip)
        assert oauth.authorize_allowed(ip)
    with pytest.raises(oauth.OAuthError) as e:  # a third address in the same /64 shares the budget
        oauth.register_client(conn, GOOD, ip="2001:db8:1:2::abcd")
    assert e.value.status == 429 and not oauth.authorize_allowed("2001:db8:1:2::abcd")
    oauth.register_client(conn, GOOD, ip="2001:db8:1:3::1")  # another /64
    assert oauth.authorize_allowed("2001:db8:1:3::1")
    for ip in ("198.51.100.1", "::ffff:198.51.100.1"):  # one IPv4 address, plain or mapped into IPv6
        oauth.register_client(conn, GOOD, ip=ip)
    with pytest.raises(oauth.OAuthError):
        oauth.register_client(conn, GOOD, ip="198.51.100.1")
    oauth.register_client(conn, GOOD, ip="198.51.100.2")  # its neighbour is its own key

def test_quiet_addresses_are_forgotten_once_the_registration_table_is_full(conn):
    old = time.monotonic() - 3601
    oauth._registrations.update({f"10.0.{i // 256}.{i % 256}": collections.deque([old]) for i in range(10_000)})
    oauth.register_client(conn, GOOD, ip="198.51.100.1")
    assert list(oauth._registrations) == ["198.51.100.1"]

def test_loopback_redirects_match_on_any_port():
    client = {"redirect_uris": ["http://127.0.0.1:33418/callback", "https://claude.ai/cb"]}
    assert oauth.redirect_allowed(client, "http://127.0.0.1:51000/callback")
    assert not oauth.redirect_allowed(client, "http://127.0.0.1:51000/other")
    assert not oauth.redirect_allowed(client, "https://claude.ai:8443/cb")
    assert not oauth.redirect_allowed(client, "https://claude.ai/cb?x=1")

def test_an_apps_own_scheme_registers_and_matches_exactly(conn):
    uri = "cursor://anysphere.cursor-mcp/oauth/callback"
    client = oauth.get_client(conn, oauth.register_client(conn, GOOD | {"redirect_uris": [uri]}, ip="203.0.113.7")["client_id"])
    assert client["host"] == "anysphere.cursor-mcp" and oauth.redirect_allowed(client, uri)
    assert not oauth.redirect_allowed(client, "cursor://anysphere.cursor-mcp/oauth/other")
    assert not oauth.redirect_allowed(client, "cursor://anysphere.cursor-mcp/oauth/callback?x=1")
    bare = oauth.register_client(conn, GOOD | {"redirect_uris": ["com.example.app:/oauth2redirect"]}, ip="203.0.113.7")
    assert oauth.get_client(conn, bare["client_id"])["host"] == "com.example.app"

def cimd(monkeypatch, *, ips=("93.184.216.34",), status=200, body=None):
    url = "https://client.example/oauth/meta.json"
    doc = body if body is not None else {"client_id": url, "client_name": "Le Chat", "redirect_uris": ["https://client.example/cb"]}
    calls = []
    monkeypatch.setattr(oauth, "_resolve", lambda host: list(ips))
    monkeypatch.setattr(oauth, "_get", lambda ip, host, path, seconds: calls.append(ip) or httpx.Response(
        status, json=doc, headers={"cache-control": "max-age=7200"}))
    return url, calls

def test_a_cimd_document_is_fetched_checked_and_cached(conn, monkeypatch):
    url, calls = cimd(monkeypatch)
    assert oauth.get_client(conn, url)["host"] == "client.example"
    assert oauth.get_client(conn, url)["name"] == "Le Chat" and len(calls) == 1

def test_an_expired_cimd_row_is_fetched_again_and_a_failed_refetch_is_none(admin, conn, monkeypatch):
    url, calls = cimd(monkeypatch)
    oauth.get_client(conn, url)
    admin.execute("update oauth_clients set expires_at = now() - interval '1 second'")
    assert oauth.get_client(conn, url)["name"] == "Le Chat" and len(calls) == 2
    admin.execute("update oauth_clients set expires_at = now() - interval '1 second'")
    cimd(monkeypatch, status=500)
    assert oauth.get_client(conn, url) is None

@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "172.17.0.1", "192.168.1.1", "169.254.169.254",
                                "100.64.0.1", "::1", "fd00::1", "fe80::1"])
def test_cimd_never_reaches_private_addresses(conn, monkeypatch, ip):
    url, calls = cimd(monkeypatch, ips=(ip,))
    assert oauth.get_client(conn, url) is None and calls == []

def test_cimd_refuses_a_host_with_any_private_address(conn, monkeypatch):
    url, calls = cimd(monkeypatch, ips=("93.184.216.34", "10.1.2.3"))
    assert oauth.get_client(conn, url) is None and calls == []

@pytest.mark.parametrize("url", ["http://client.example/meta.json", "https://client.example:8443/meta.json",
                                 "https://client.example", "https://me@client.example/meta.json"])
def test_cimd_needs_https_on_443_with_a_path(conn, monkeypatch, url):
    _, calls = cimd(monkeypatch)
    assert oauth.get_client(conn, url) is None and calls == []

@pytest.mark.parametrize("status, body", [
    (302, None),
    (200, {"client_id": "https://other.example/x", "redirect_uris": ["https://client.example/cb"]}),
    (200, {"client_id": "https://client.example/oauth/meta.json", "pad": "x" * 70_000,
           "redirect_uris": ["https://client.example/cb"]})])
def test_cimd_refuses_redirects_mismatched_ids_and_oversized_bodies(conn, monkeypatch, status, body):
    url, calls = cimd(monkeypatch, status=status, body=body)
    assert oauth.get_client(conn, url) is None and len(calls) == 1

@pytest.mark.parametrize("uris, kept", [(["http://127.0.0.1:33418/", "https://client.example/cb"],
                                         ["https://client.example/cb"]),
                                        (["http://127.0.0.1:33418/"], None)])
def test_without_loopback_a_cimd_document_loses_only_its_loopback_redirects(conn, monkeypatch, uris, kept):
    monkeypatch.setenv("MCP_ALLOW_LOCALHOST_REDIRECT", "off")
    url, _ = cimd(monkeypatch, body={"client_id": "https://client.example/oauth/meta.json", "redirect_uris": uris})
    client = oauth.get_client(conn, url)
    assert (client and client["redirect_uris"]) == kept

def test_a_failed_cimd_fetch_is_not_tried_again_for_ten_minutes(conn, monkeypatch):
    url, calls = cimd(monkeypatch, status=500)
    assert oauth.get_client(conn, url) is None and oauth.get_client(conn, url) is None and len(calls) == 1
    oauth._failed_fetches[url] -= oauth.FAILED_FETCH_SECONDS
    assert oauth.get_client(conn, url) is None and len(calls) == 2

def test_an_over_long_client_id_is_not_fetched_or_remembered(conn, monkeypatch):
    _, calls = cimd(monkeypatch)
    url = "https://client.example/" + "a" * oauth.MAX_URI
    assert oauth.get_client(conn, url) is None and calls == [] and url not in oauth._failed_fetches

def test_four_fetches_at_most_and_a_busy_one_is_not_the_urls_fault(conn, monkeypatch):
    url, calls = cimd(monkeypatch)
    looked = []
    monkeypatch.setattr(oauth, "_resolve", lambda host: looked.append(host) or ["93.184.216.34"])
    for _ in range(4):  # four slow fetches hold every slot
        assert oauth._fetches.acquire(blocking=False)
    try:
        start = time.monotonic()
        assert oauth.get_client(conn, url) is None and looked == calls == []
        assert time.monotonic() - start < 0.5 and url not in oauth._failed_fetches
    finally:
        for _ in range(4):
            oauth._fetches.release()
    assert oauth.get_client(conn, url)["name"] == "Le Chat" and len(calls) == 1

def test_a_slow_lookup_ends_the_fetch_at_the_deadline(conn, monkeypatch):
    url, calls = cimd(monkeypatch)
    release = threading.Event()
    monkeypatch.setattr(oauth, "_resolve", lambda host: release.wait(5) and ["93.184.216.34"])
    monkeypatch.setattr(oauth, "FETCH_SECONDS", 0.3)
    start = time.monotonic()
    assert oauth.get_client(conn, url) is None and calls == []
    assert time.monotonic() - start < 1
    assert url in oauth._failed_fetches  # the lookup ran and the name did not answer: the URL's fault
    release.set()

def test_a_full_lookup_pool_is_not_the_urls_fault_and_its_queued_lookup_never_runs(conn, monkeypatch):
    url, calls = cimd(monkeypatch)
    resolved, release = [], threading.Event()
    monkeypatch.setattr(oauth, "_resolve", lambda host: resolved.append(host) or ["93.184.216.34"])
    monkeypatch.setattr(oauth, "FETCH_SECONDS", 0.3)
    busy = [oauth._lookups.submit(release.wait, 5) for _ in range(4)]
    try:
        while not all(f.running() for f in busy):
            time.sleep(0.01)
        assert oauth.get_client(conn, url) is None and calls == []
        assert url not in oauth._failed_fetches
    finally:
        release.set()
    for f in [*busy, *(oauth._lookups.submit(time.sleep, 0) for _ in range(4))]:
        f.result(5)
    assert resolved == []

def drip_server() -> int:
    """A local server that starts an HTTP answer and then sends one more header byte every 50 ms, forever."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        peer, _ = server.accept()
        with peer, server:
            try:
                peer.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                while True:
                    time.sleep(0.05)
                    peer.sendall(b"a")
            except OSError:  # the client hung up
                pass
    threading.Thread(target=serve, daemon=True).start()
    return server.getsockname()[1]

def test_a_server_dripping_bytes_cannot_hold_a_fetch_past_its_deadline():
    port, start = drip_server(), time.monotonic()
    with httpcore.ConnectionPool(network_backend=oauth._Deadline(start + 1)) as pool, \
            pytest.raises(httpcore.TimeoutException):
        pool.request("GET", f"http://127.0.0.1:{port}/", extensions={"timeout": {"read": 0.5}})
    assert 0.9 < time.monotonic() - start < 1.5

def test_the_tls_handshake_also_ends_at_the_deadline():
    with socket.create_server(("127.0.0.1", 0)) as silent:  # the kernel accepts; nobody ever answers
        start = time.monotonic()
        with httpcore.ConnectionPool(ssl_context=httpx.create_ssl_context(),
                                     network_backend=oauth._Deadline(start + 1)) as pool, \
                pytest.raises(httpcore.TimeoutException):
            pool.request("GET", f"https://127.0.0.1:{silent.getsockname()[1]}/", extensions={"timeout": {"connect": 5}})
        assert 0.9 < time.monotonic() - start < 1.5


# Grants, codes and tokens

def pkce():
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")

@pytest.fixture
def person(admin):
    return admin.execute("insert into users (team_id, name, email) values (1, 'Camille', 'c@example.com') returning id").fetchone()["id"]

def authorize(conn, person, *, scope="mcp:read", write=False, resource=None):
    client = oauth.register_client(conn, GOOD, ip="192.0.2.1")
    verifier, challenge = pkce()
    params = {"response_type": "code", "client_id": client["client_id"], "redirect_uri": GOOD["redirect_uris"][1],
              "code_challenge": challenge, "code_challenge_method": "S256", "state": "s1", "scope": scope}
    if resource:
        params["resource"] = resource
    req = oauth.start_request(conn, params)
    url = oauth.approve(conn, req, user_id=person, team_id=1, write=write)
    code = httpx.URL(url).params["code"]
    return client, verifier, code, httpx.URL(url)

def trade(conn, client, verifier, code, **extra):
    return oauth.token(conn, {"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                              "client_id": client["client_id"], "redirect_uri": GOOD["redirect_uris"][1]} | extra)

def test_a_token_lookup_marks_the_person_last_seen(admin, conn, person):
    client, verifier, code, _ = authorize(conn, person)
    got = trade(conn, client, verifier, code)
    assert oauth.verify(conn, got["access_token"])
    assert admin.execute("select last_seen_at is not null as seen from users where id = %s", [person]).fetchone()["seen"]

def test_a_code_trades_once_for_tokens(conn, person):
    client, verifier, code, url = authorize(conn, person)
    assert url.params["state"] == "s1"
    got = trade(conn, client, verifier, code)
    assert got["expires_in"] == 3600 and got["scope"] == "mcp:read"
    assert oauth.verify(conn, got["access_token"])["team_id"] == 1
    with pytest.raises(oauth.OAuthError) as e:
        trade(conn, client, verifier, code)
    assert e.value.error == "invalid_grant"

@pytest.mark.parametrize("extra", [{"code_verifier": "wrong" * 10}, {"code_verifier": ""},
                                   {"redirect_uri": "https://claude.ai/other"}, {"client_id": "someone-else"},
                                   {"resource": "https://evil.example/mcp"}])
def test_a_code_is_bound_to_its_verifier_client_redirect_and_resource(conn, person, extra):
    client, verifier, code, _ = authorize(conn, person)
    with pytest.raises(oauth.OAuthError):
        trade(conn, client, verifier, code, **extra)

def test_a_code_expires_after_60_seconds(conn, admin, person):
    client, verifier, code, _ = authorize(conn, person)
    admin.execute("update oauth_auth_codes set expires_at = now() - interval '1 second'")
    with pytest.raises(oauth.OAuthError):
        trade(conn, client, verifier, code)

def test_resource_defaults_and_a_trailing_slash_is_the_same_resource(conn, person):
    client, verifier, code, _ = authorize(conn, person, resource=oauth.resource() + "/")
    assert trade(conn, client, verifier, code)["access_token"]

def test_refresh_rotates_and_a_reused_refresh_revokes_the_grant(conn, person):
    client, verifier, code, _ = authorize(conn, person)
    first = trade(conn, client, verifier, code)
    second = oauth.token(conn, {"grant_type": "refresh_token", "refresh_token": first["refresh_token"],
                                "client_id": client["client_id"]})
    with pytest.raises(oauth.OAuthError) as e:
        oauth.token(conn, {"grant_type": "refresh_token", "refresh_token": first["refresh_token"],
                           "client_id": client["client_id"]})
    assert e.value.error == "invalid_grant" and oauth.verify(conn, second["access_token"]) is None

def test_write_is_never_wider_than_asked_and_off_by_default(conn, person):
    client, verifier, code, _ = authorize(conn, person, scope="mcp:read", write=True)
    assert trade(conn, client, verifier, code)["scope"] == "mcp:read"
    client, verifier, code, _ = authorize(conn, person, scope="mcp:read mcp:write", write=False)
    assert trade(conn, client, verifier, code)["scope"] == "mcp:read"
    client, verifier, code, _ = authorize(conn, person, scope="mcp:read mcp:write", write=True)
    assert trade(conn, client, verifier, code)["scope"] == "mcp:read mcp:write"

def test_turning_write_off_reaches_live_tokens_and_refresh(conn, person):
    client, verifier, code, _ = authorize(conn, person, scope="mcp:read mcp:write", write=True)
    got = trade(conn, client, verifier, code)
    grant = oauth.verify(conn, got["access_token"])["grant_id"]
    assert oauth.set_write(conn, 1, grant, False)
    assert oauth.verify(conn, got["access_token"])["scopes"] == ["mcp:read"]

def test_revoking_kills_live_access_tokens_at_once(conn, person):
    client, verifier, code, _ = authorize(conn, person)
    got = trade(conn, client, verifier, code)
    oauth.revoke(conn, got["refresh_token"])
    assert oauth.verify(conn, got["access_token"]) is None

def test_deleting_the_person_removes_grants_and_tokens(conn, admin, person):
    client, verifier, code, _ = authorize(conn, person)
    trade(conn, client, verifier, code)
    admin.execute("delete from users where id = %s", [person])
    assert admin.execute("select count(*) as n from oauth_tokens").fetchone()["n"] == 0

def test_bad_requests_are_refused_with_their_error_code(conn):
    client = oauth.register_client(conn, GOOD, ip="192.0.2.1")
    base = {"response_type": "code", "client_id": client["client_id"], "redirect_uri": GOOD["redirect_uris"][1],
            "code_challenge": "x" * 43, "code_challenge_method": "S256", "state": "s"}
    for bad, error in (({"scope": "admin"}, "invalid_scope"), ({"code_challenge_method": "plain"}, "invalid_request"),
                       ({"resource": "https://evil.example/mcp"}, "invalid_target"),
                       ({"response_type": "token"}, "unsupported_response_type"),
                       ({"redirect_uri": "https://evil.example/cb"}, "invalid_request"),
                       ({"client_id": "nobody"}, "invalid_client")):
        with pytest.raises(oauth.OAuthError) as e:
            oauth.start_request(conn, base | bad)
        assert e.value.error == error and e.value.status == 400

def test_free_teams_keep_one_connected_app(conn, person, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    client, *_ = authorize(conn, person)
    assert oauth.app_room(conn, 1, client["client_id"]) and not oauth.app_room(conn, 1, "https://other.example/c")
    monkeypatch.setenv("BILLING_ENABLED", "off")
    assert oauth.app_room(conn, 1, "https://other.example/c")

def test_registering_again_is_the_same_app_for_the_free_cap(conn, person, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    authorize(conn, person)
    again = oauth.register_client(conn, GOOD, ip="192.0.2.1")  # Claude Code registers anew on another install
    assert oauth.app_room(conn, 1, again["client_id"], name="Claude Code", host="claude.ai")
    assert not oauth.app_room(conn, 1, again["client_id"], name="Claude Code", host="evil.example")
    other = oauth.register_client(conn, GOOD | {"client_name": "Cursor"}, ip="192.0.2.1")
    assert not oauth.app_room(conn, 1, other["client_id"], name="Cursor", host="claude.ai")

def test_another_team_cannot_list_or_revoke_these_grants(conn, conn2, person):
    client, verifier, code, _ = authorize(conn, person)
    grant = oauth.verify(conn, trade(conn, client, verifier, code)["access_token"])["grant_id"]
    assert oauth.team_grants(conn2, 2) == [] and not oauth.revoke_grant(conn2, 2, grant)


def request_params(client_id, redirect_uri, **extra):
    return {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
            "code_challenge": "x" * 43, "code_challenge_method": "S256"} | extra

@pytest.mark.parametrize("uri, host", [("https://claude.ai/api/mcp/auth_callback", "claude.ai"),
                                       ("http://127.0.0.1:51000/callback", "this device"),
                                       ("cursor://anysphere.cursor-mcp/oauth/callback",
                                        "cursor://anysphere.cursor-mcp"),
                                       ("com.example.app:/oauth2redirect", "com.example.app:")])
def test_the_consent_card_names_the_host_a_person_can_trust(conn, uri, host):
    client = oauth.register_client(conn, GOOD | {"client_name": "claude.ai", "redirect_uris": [uri]}, ip="192.0.2.1")
    card = oauth.pending(conn, oauth.start_request(conn, request_params(client["client_id"], uri)))
    assert card["client_host"] == host and card["client_name"] == "claude.ai" and card["write_offered"] is False

def test_a_cimd_client_shows_its_documents_host_and_write_is_offered_only_when_asked(conn, monkeypatch):
    url, _ = cimd(monkeypatch)
    card = oauth.pending(conn, oauth.start_request(conn, request_params(url, "https://client.example/cb",
                                                                        scope="mcp:read mcp:write", state="z")))
    assert (card["client_host"], card["client_name"], card["state"], card["write_offered"]) == \
        ("client.example", "Le Chat", "z", True)

def test_denying_sends_access_denied_and_ends_the_request(conn):
    client = oauth.register_client(conn, GOOD, ip="192.0.2.1")
    req = oauth.start_request(conn, request_params(client["client_id"], GOOD["redirect_uris"][1], state="s9"))
    url = httpx.URL(oauth.deny(conn, req))
    assert (url.host, url.params["error"], url.params["state"]) == ("claude.ai", "access_denied", "s9")
    assert oauth.pending(conn, req) is None
    with pytest.raises(oauth.OAuthError):
        oauth.approve(conn, req, user_id=1, team_id=1, write=False)

def test_without_state_the_redirect_carries_none(conn, person):
    client = oauth.register_client(conn, GOOD, ip="192.0.2.1")
    req = oauth.start_request(conn, request_params(client["client_id"], GOOD["redirect_uris"][1]))
    url = httpx.URL(oauth.approve(conn, req, user_id=person, team_id=1, write=False))
    assert "code" in url.params and "state" not in url.params

def test_a_pending_request_lasts_ten_minutes(conn, admin):
    client = oauth.register_client(conn, GOOD, ip="192.0.2.1")
    req = oauth.start_request(conn, request_params(client["client_id"], GOOD["redirect_uris"][1]))
    admin.execute("update oauth_pending_requests set expires_at = now() - interval '1 second'")
    assert oauth.pending(conn, req) is None

def test_a_reused_refresh_is_reported_without_the_token(conn, person, monkeypatch):
    events = []
    monkeypatch.setattr(oauth.telemetry, "record", lambda event, **fields: events.append((event, fields)))
    client, verifier, code, _ = authorize(conn, person)
    first = trade(conn, client, verifier, code)
    refresh = {"grant_type": "refresh_token", "refresh_token": first["refresh_token"], "client_id": client["client_id"]}
    oauth.token(conn, refresh)
    with pytest.raises(oauth.OAuthError):
        oauth.token(conn, refresh)
    [(event, fields)] = events
    assert event == "mcp.oauth_token_reused" and fields["level"] == "warning" and fields["team_id"] == 1
    assert fields["user_id"] == person and first["refresh_token"] not in repr(fields)

def test_refresh_keeps_the_family_and_answers_the_current_scopes(conn, admin, person):
    client, verifier, code, _ = authorize(conn, person, scope="mcp:read mcp:write", write=True)
    first = trade(conn, client, verifier, code)
    oauth.set_write(conn, 1, oauth.verify(conn, first["access_token"])["grant_id"], False)
    second = oauth.token(conn, {"grant_type": "refresh_token", "refresh_token": first["refresh_token"],
                                "client_id": client["client_id"]})
    assert second["scope"] == "mcp:read" and oauth.verify(conn, first["access_token"])  # the old access token lives on
    assert admin.execute("select count(distinct family_id) as n from oauth_tokens").fetchone()["n"] == 1
    assert admin.execute("select count(*) as n from oauth_tokens where replaced_at is not null").fetchone()["n"] == 1

@pytest.mark.parametrize("form, error", [({"grant_type": "password"}, "unsupported_grant_type"),
                                         ({"grant_type": "client_credentials"}, "unsupported_grant_type"),
                                         ({}, "invalid_request"),
                                         ({"grant_type": "authorization_code", "code": "c"}, "invalid_request"),
                                         ({"grant_type": "refresh_token", "client_id": "x"}, "invalid_request"),
                                         ({"grant_type": "refresh_token", "refresh_token": "nope", "client_id": "x"},
                                          "invalid_grant")])
def test_token_errors_name_what_went_wrong(conn, form, error):
    with pytest.raises(oauth.OAuthError) as e:
        oauth.token(conn, form)
    assert e.value.error == error

def test_a_refresh_token_is_not_a_bearer_token_and_a_stranger_cannot_refresh(conn, person):
    client, verifier, code, _ = authorize(conn, person)
    got = trade(conn, client, verifier, code)
    assert oauth.verify(conn, got["refresh_token"]) is None
    with pytest.raises(oauth.OAuthError) as e:
        oauth.token(conn, {"grant_type": "refresh_token", "refresh_token": got["refresh_token"], "client_id": "other"})
    assert e.value.error == "invalid_grant" and oauth.verify(conn, got["access_token"])  # not a reuse: grant lives

def test_expired_tokens_fail(conn, admin, person):
    client, verifier, code, _ = authorize(conn, person)
    got = trade(conn, client, verifier, code)
    admin.execute("update oauth_tokens set expires_at = now() - interval '1 second'")
    assert oauth.verify(conn, got["access_token"]) is None
    with pytest.raises(oauth.OAuthError):
        oauth.token(conn, {"grant_type": "refresh_token", "refresh_token": got["refresh_token"],
                           "client_id": client["client_id"]})

def test_reapproving_updates_the_one_grant_and_old_tokens_stay_dead(conn, admin, person):
    client, verifier, code, _ = authorize(conn, person)
    old = trade(conn, client, verifier, code)
    grant = oauth.verify(conn, old["access_token"])["grant_id"]
    assert oauth.revoke_grant(conn, 1, grant) and not oauth.revoke_grant(conn, 1, grant)
    assert oauth.team_grants(conn, 1) == []
    verifier, challenge = pkce()
    req = oauth.start_request(conn, request_params(client["client_id"], GOOD["redirect_uris"][1],
                                                   code_challenge=challenge, scope="mcp:read mcp:write"))
    code = httpx.URL(oauth.approve(conn, req, user_id=person, team_id=1, write=True)).params["code"]
    new = trade(conn, client, verifier, code)
    assert oauth.verify(conn, new["access_token"])["grant_id"] == grant
    assert oauth.verify(conn, old["access_token"]) is None
    [row] = oauth.team_grants(conn, 1)
    assert row["id"] == grant and row["scopes"] == ["mcp:read", "mcp:write"] and row["client_host"] == "claude.ai"

def test_write_can_be_dropped_but_never_added_from_the_grant_list(conn, person):
    client, verifier, code, _ = authorize(conn, person, scope="mcp:read")
    got = trade(conn, client, verifier, code)
    grant = oauth.verify(conn, got["access_token"])["grant_id"]
    assert not oauth.set_write(conn, 1, grant, True)
    assert oauth.verify(conn, got["access_token"])["scopes"] == ["mcp:read"]
    assert not oauth.set_write(conn, 2, grant, False)

def test_using_a_token_marks_the_grant_used_at_most_once_a_minute(conn, admin, person):
    client, verifier, code, _ = authorize(conn, person)
    got = trade(conn, client, verifier, code)
    oauth.verify(conn, got["access_token"])
    first = admin.execute("select last_used_at from oauth_grants").fetchone()["last_used_at"]
    oauth.verify(conn, got["access_token"])
    assert first and admin.execute("select last_used_at from oauth_grants").fetchone()["last_used_at"] == first
    admin.execute("update oauth_grants set last_used_at = now() - interval '2 minutes'")
    oauth.verify(conn, got["access_token"])
    assert admin.execute("select last_used_at > now() - interval '1 minute' as ok from oauth_grants").fetchone()["ok"]

def test_a_new_request_sweeps_what_has_expired(conn, admin, person):
    client, verifier, code, _ = authorize(conn, person)
    got = trade(conn, client, verifier, code)
    stale = oauth.register_client(conn, GOOD, ip="192.0.2.1")
    oauth.start_request(conn, request_params(stale["client_id"], GOOD["redirect_uris"][1]))
    admin.execute("update oauth_clients set created_at = now() - interval '8 days'")
    admin.execute("update oauth_pending_requests set expires_at = now() - interval '1 second'")
    admin.execute("update oauth_tokens set expires_at = now() - interval '1 second' where kind = 'access'")
    fresh = oauth.register_client(conn, GOOD, ip="192.0.2.1")
    oauth.start_request(conn, request_params(fresh["client_id"], GOOD["redirect_uris"][1]))
    count = lambda table: admin.execute(f"select count(*) as n from {table}").fetchone()["n"]
    assert (count("oauth_pending_requests"), count("oauth_auth_codes"), count("oauth_tokens")) == (1, 0, 1)
    clients = {r["client_id"] for r in admin.execute("select client_id from oauth_clients")}
    assert clients == {client["client_id"], fresh["client_id"]}  # the granted one stays, the stale one goes
    assert oauth.token(conn, {"grant_type": "refresh_token", "refresh_token": got["refresh_token"],
                              "client_id": client["client_id"]})
