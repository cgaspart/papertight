"""The OAuth 2.1 authorization server in front of /mcp: the flags, the clients, then grants, codes and tokens.

A client is either registered here (Dynamic Client Registration, RFC 7591) or names itself with an https URL whose
JSON describes it (a Client ID Metadata Document, CIMD). Every client is public: no secret, PKCE instead.
Fetching a CIMD document is a request to a URL a stranger picked, so it only ever reaches public addresses.
"""
import base64
import collections
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import ipaddress
import os
import re
import socket
import threading
import time
from urllib.parse import urlencode, urlsplit

import httpcore
import httpx
from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur import accounts, billing, telemetry

MAX_DOCUMENT = 65_536  # bytes of a CIMD document
MAX_STRING = 200  # chars of a client's name and other metadata strings
MAX_URI = 2000
MAX_REDIRECTS = 10
REGISTRATIONS_PER_HOUR = 20
AUTHORIZATIONS_PER_10_MINUTES = 30  # GET /oauth/authorize with an app's parameters, per address
FETCH_SECONDS = 5  # the whole CIMD fetch: DNS, connect, TLS, headers and body
FAILED_FETCH_SECONDS = 600  # a URL whose document failed is not fetched again for this long
_KEPT = ("client_name", "client_uri", "logo_uri", "scope", "software_id", "software_version")
_LOCAL_NAMES = re.compile(r"(^|\.)(localhost|local|internal)$")
_PRINTABLE = re.compile(r"[!-~]+")  # ASCII without spaces or control characters
# A host we show or store. Anything else (a backslash, a percent sign) a browser may read as another host.
_HOST = re.compile(r"[a-z0-9.-]+")
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*")
_UNSAFE_SCHEMES = {"javascript", "data", "file", "vbscript", "about", "blob", "ftp", "ws", "wss"}
_LOOPBACK = ("127.0.0.1", "localhost")

# ponytail: in memory and per process, one deque per address seen; move to the database if we run several app processes
_registrations: dict[str, collections.deque[float]] = {}  # address -> times of its recent registrations
_authorizations: dict[str, collections.deque[float]] = {}  # address -> times of its recent authorization requests
_limits_lock = threading.Lock()
_failed_fetches: dict[str, float] = {}  # CIMD URL -> time.monotonic() of its last failed fetch
# CIMD fetches at once. oauth_authorize runs in the app's shared threadpool (40 threads, also every Depends(db) route)
# and a fetch can hold its thread for FETCH_SECONDS, so slow URLs must not take them all.
_fetches = threading.BoundedSemaphore(4)
# ponytail: a lookup still queued at its caller's deadline is cancelled and never runs, but one already running keeps
# its worker until the resolver gives up (resolv.conf timeout x attempts). So 4 names that never answer fill the pool
# for that long; fetches meanwhile fail at their deadline and are not remembered as failed. An async resolver if
# that bites.
_lookups = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cimd-dns")


class _LookupsBusy(Exception):
    """The lookup never started before the deadline: every worker was busy, which is not the URL's fault."""


class OAuthError(Exception):
    """An OAuth error answer: a code and one fixed sentence that never repeats what the request sent."""

    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error, self.description, self.status = error, description, status


def enabled() -> bool:
    return os.environ.get("MCP_ENABLED", "").strip().lower() in ("on", "1", "true", "yes")


def team_allowed(team_id: int) -> bool:
    """MCP_TEAMS lists team ids ("1,4"); empty means every team."""
    teams = os.environ.get("MCP_TEAMS", "").replace(",", " ").split()
    return not teams or str(team_id) in teams


def localhost_redirects() -> bool:
    return os.environ.get("MCP_ALLOW_LOCALHOST_REDIRECT", "").strip().lower() not in ("off", "0", "false", "no")


def issuer() -> str:
    return accounts.public_url("")


def resource() -> str:
    return accounts.public_url("/mcp")


# Redirect URIs

def _public_name(host: str) -> bool:
    """Whether a host looks public without a DNS lookup: not a non-global IP literal, not a local-only name."""
    host = host.rstrip(".")
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    last = host.rsplit(".", 1)[-1]
    # browsers also read "127.1" and "0x7f000001" as IPv4 addresses
    return bool(host) and ":" not in host and not last.isdigit() and not last.startswith("0x") \
        and not _LOCAL_NAMES.search(host)


def _loopback(uri: str) -> bool:
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    return parts.scheme == "http" and parts.hostname in _LOOPBACK


def _redirect_ok(uri: str) -> bool:
    """A redirect a client may list: https to a public host, http to 127.0.0.1 or localhost while allowed, or a
    native app's private-use scheme (RFC 8252, cursor://...) that is not a browser one like javascript: or data:."""
    if len(uri) > MAX_URI or not _PRINTABLE.fullmatch(uri) or "#" in uri:
        return False
    try:
        parts = urlsplit(uri)
        parts.port  # raises on a bad port
    except ValueError:
        return False
    if "@" in parts.netloc:
        return False
    if parts.scheme == "http":
        return _loopback(uri) and localhost_redirects()
    if parts.scheme == "https":
        return bool(_HOST.fullmatch(parts.hostname or "")) and _public_name(parts.hostname)
    scheme, colon, _ = uri.partition(":")
    return bool(colon) and bool(_SCHEME.fullmatch(scheme)) and scheme not in _UNSAFE_SCHEMES \
        and (not parts.netloc or bool(_HOST.fullmatch(parts.netloc)))


def _redirect_uris(metadata: dict, *, drop_loopback: bool = False) -> list[str] | None:
    """The client's redirect_uris when all pass _redirect_ok. With drop_loopback (a CIMD document), loopback ones are
    left out while they are not allowed, instead of refusing the whole document."""
    uris = metadata.get("redirect_uris")
    if not isinstance(uris, list) or not all(isinstance(u, str) for u in uris):
        return None
    if drop_loopback and not localhost_redirects():
        uris = [u for u in uris if not _loopback(u)]
    return uris if 0 < len(uris) <= MAX_REDIRECTS and all(_redirect_ok(u) for u in uris) else None


def _redirect_host(uri: str) -> str:
    """The host shown for a redirect: its host name, or for a private-use scheme its authority, else the scheme."""
    parts = urlsplit(uri)
    return parts.hostname if parts.scheme in ("http", "https") else parts.netloc or parts.scheme


def redirect_allowed(client: dict, redirect_uri: str) -> bool:
    """Exact match. A loopback redirect may change only its port: native apps listen on a free one (RFC 8252)."""
    if not _redirect_ok(redirect_uri):
        return False
    if redirect_uri in client["redirect_uris"]:
        return True
    got = urlsplit(redirect_uri)
    return got.scheme == "http" and any(
        (r := urlsplit(u)).scheme == "http" and (r.hostname, r.path, r.query) == (got.hostname, got.path, got.query)
        for u in client["redirect_uris"])


def _kept(metadata: dict) -> dict:
    return {k: metadata[k][:MAX_STRING] for k in _KEPT if isinstance(metadata.get(k), str)}


# Dynamic Client Registration

def _address(ip: str) -> str:
    """The key the per-address limits count under. An IPv6 address counts by its /64: one home or server holds the
    whole block and could pick a fresh address for every request."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if a.version == 4:
        return ip
    if a.ipv4_mapped:
        return str(a.ipv4_mapped)
    return str(ipaddress.ip_network(f"{a}/64", strict=False))


_NAT64_NETS = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
_PKCE_VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_OAUTH_APPROVE_LOCK = 4248


def _is_public_ip(a: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (not a.is_global or a.is_multicast or a.is_private or a.is_loopback
            or a.is_link_local or a.is_reserved or a.is_unspecified):
        return False
    if a.version == 6:
        if a.ipv4_mapped is not None and not _is_public_ip(a.ipv4_mapped):
            return False
        if any(a in net for net in _NAT64_NETS):
            return False
    return True


def _counted(table: dict[str, collections.deque[float]], ip: str, window: int, cap: int) -> bool:
    """Counts one request from this address in `table`; False, and not counted, once `cap` fall in `window` seconds."""
    now = time.monotonic()
    since = now - window
    with _limits_lock:
        if len(table) >= 10_000:  # bounds memory: forget the addresses with nothing left in the window
            for quiet in [k for k, hits in table.items() if not hits or hits[-1] <= since]:
                del table[quiet]
            while len(table) >= 10_000:
                oldest = min(table, key=lambda k: table[k][-1] if table[k] else 0.0)
                del table[oldest]
        hits = table.setdefault(_address(ip), collections.deque())
        while hits and hits[0] <= since:
            hits.popleft()
        if len(hits) >= cap:
            return False
        hits.append(now)
        return True


def register_client(conn: Connection, metadata: dict, *, ip: str) -> dict:
    """Registers a public client (RFC 7591) and answers its client_id. 20 attempts per address per hour."""
    if not _counted(_registrations, ip, 3600, REGISTRATIONS_PER_HOUR):
        raise OAuthError("too_many_requests", "Too many registrations from this address. Try again in an hour.", 429)
    if not isinstance(metadata, dict):
        raise OAuthError("invalid_client_metadata", "The registration must be a JSON object.")
    # Absent means "none" here (RFC 7591 lets the server choose; the answer says what it chose).
    if metadata.get("token_endpoint_auth_method", "none") != "none":
        raise OAuthError("invalid_client_metadata", 'Only public clients: token_endpoint_auth_method must be "none".')
    uris = _redirect_uris(metadata)
    if uris is None:
        raise OAuthError("invalid_redirect_uri", f"Give 1 to {MAX_REDIRECTS} redirect_uris, each https to a public "
                         "host, http://127.0.0.1 or http://localhost, or an app's own scheme.")
    kept = _kept(metadata)
    host = _redirect_host(uris[0])
    name = kept.get("client_name") or host
    client_id = accounts.new_token()
    row = conn.execute("insert into oauth_clients (client_id, kind, name, host, redirect_uris, metadata) "
                       "values (%s, 'dcr', %s, %s, %s, %s) returning created_at",
                       [client_id, name, host, uris, Jsonb(kept)]).fetchone()
    return {"client_id": client_id, "client_id_issued_at": int(row["created_at"].timestamp()), "client_name": name,
            "redirect_uris": uris, "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}


def authorize_allowed(ip: str) -> bool:
    """Counts one authorization request from this address; False past 30 in 10 minutes. Each starts a pending
    request and maybe a CIMD fetch, so a page looping on /oauth/authorize is stopped here."""
    return _counted(_authorizations, ip, 600, AUTHORIZATIONS_PER_10_MINUTES)


# Client ID Metadata Documents

def _resolve(host: str) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


def _time_left(deadline: float) -> float:
    if (left := deadline - time.monotonic()) <= 0:
        raise httpcore.ReadTimeout("The client metadata document took too long.")
    return left


class _Stream(httpcore.NetworkStream):
    """A connection on which every read, every write and the TLS handshake get only the time left before `deadline`.
    httpcore's own timeout restarts at each read: a server sending a byte every few seconds could hold it for days."""

    def __init__(self, stream: httpcore.NetworkStream, deadline: float):
        self.stream, self.deadline = stream, deadline

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self.stream.read(max_bytes, _time_left(self.deadline))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.stream.write(buffer, _time_left(self.deadline))

    def close(self) -> None:
        self.stream.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None) -> "_Stream":
        return _Stream(self.stream.start_tls(ssl_context, server_hostname, _time_left(self.deadline)), self.deadline)

    def get_extra_info(self, info: str):
        return self.stream.get_extra_info(info)


class _Deadline(httpcore.SyncBackend):
    """Opens _Stream connections that all end at `deadline` (a time.monotonic() value)."""

    def __init__(self, deadline: float):
        self.deadline = deadline

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None) -> _Stream:
        return _Stream(super().connect_tcp(host, port, _time_left(self.deadline), local_address, socket_options),
                       self.deadline)


def _get(ip: str, host: str, path: str, seconds: float) -> httpx.Response:
    """GET https://host/path from the vetted address `ip`, all within `seconds`. TLS is still checked against `host`;
    no redirects (httpcore never follows them); at most MAX_DOCUMENT + 1 bytes are read."""
    body = b""
    with httpcore.ConnectionPool(ssl_context=httpx.create_ssl_context(),
                                 network_backend=_Deadline(time.monotonic() + seconds)) as pool, pool.stream(
            "GET", f"https://{f'[{ip}]' if ':' in ip else ip}{path}", extensions={"sni_hostname": host},
            headers={"Host": host, "Accept": "application/json", "Accept-Encoding": "identity"}) as r:
        for chunk in r.iter_stream():  # httpcore never inflates a compressed body, so it cannot grow past the cap
            body += chunk
            if len(body) > MAX_DOCUMENT:
                break
    headers = [(k, v) for k, v in r.headers if k.lower() in (b"cache-control", b"content-type")]
    return httpx.Response(r.status, headers=headers, content=body[:MAX_DOCUMENT + 1])


def _fetch_document(url: str) -> dict | None:
    """The client a CIMD URL describes, or None when the URL, the host's addresses or the document fail a check, or
    when the whole fetch takes longer than FETCH_SECONDS. Raises _LookupsBusy when its lookup could not even start."""
    deadline = time.monotonic() + FETCH_SECONDS
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (len(url) > MAX_URI or not _PRINTABLE.fullmatch(url) or "#" in url or parts.scheme != "https"
            or port not in (None, 443) or "@" in parts.netloc or not _HOST.fullmatch(parts.hostname or "")
            or parts.path in ("", "/")
            or {".", ".."} & set(parts.path.split("/"))):
        return None
    host = parts.hostname
    lookup = _lookups.submit(_resolve, host)
    try:
        addresses = [ipaddress.ip_address(a) for a in lookup.result(deadline - time.monotonic())]
    except TimeoutError:
        if lookup.cancel():  # still queued: it will never run
            raise _LookupsBusy from None
        return None  # it ran and the name did not answer in time
    except (OSError, UnicodeError, ValueError):
        return None
    if not addresses or not all(_is_public_ip(a) for a in addresses):
        return None
    # ponytail: IPv4 first (containers often have no IPv6 route) and only that one; try the others if hosts flap
    ip = str(min(addresses, key=lambda a: a.version))
    if (seconds := deadline - time.monotonic()) <= 0:
        return None
    try:
        r = _get(ip, host, parts.path + (f"?{parts.query}" if parts.query else ""), seconds)
        doc = r.json() if r.status_code == 200 and len(r.content) <= MAX_DOCUMENT else None
    except (httpcore.TimeoutException, httpcore.NetworkError, httpcore.ProtocolError, OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("client_id") != url:
        return None
    if (uris := _redirect_uris(doc, drop_loopback=True)) is None:
        return None
    age = re.search(r"\bmax-age=(\d{1,9})", r.headers.get("cache-control", ""))
    kept = _kept(doc)
    return {"name": kept.get("client_name") or host, "host": host, "redirect_uris": uris, "metadata": kept,
            "seconds": min(max(int(age[1]), 3600), 86400) if age else 3600}


def get_client(conn: Connection, client_id: str) -> dict | None:
    """A registered client, or the one a CIMD URL describes (fetched again once its cached copy expires). A URL whose
    fetch failed is not tried again for FAILED_FETCH_SECONDS. While 4 fetches run, a new URL is None at once."""
    row = conn.execute("select client_id, kind, name, host, redirect_uris, coalesce(expires_at > now(), true) as fresh "
                       "from oauth_clients where client_id = %s", [client_id]).fetchone()
    if row and row.pop("fresh"):
        return row
    now, failed = time.monotonic(), _failed_fetches.get(client_id)
    if (not client_id.startswith("https://") or len(client_id) > MAX_URI
            or (failed is not None and now - failed < FAILED_FETCH_SECONDS)):
        return None
    if not _fetches.acquire(blocking=False):  # busy, which is not the URL's fault: not remembered as failed
        return None
    try:
        doc = _fetch_document(client_id)
    except _LookupsBusy:
        return None
    finally:
        _fetches.release()
    if doc is None:
        if len(_failed_fetches) >= 10_000:  # ponytail: forgets them all to bound memory when many URLs fail at once
            _failed_fetches.clear()
        _failed_fetches[client_id] = now
        return None
    _failed_fetches.pop(client_id, None)
    conn.execute("insert into oauth_clients (client_id, kind, name, host, redirect_uris, metadata, fetched_at, "
                 "expires_at) values (%s, 'cimd', %s, %s, %s, %s, now(), now() + make_interval(secs => %s)) "
                 "on conflict (client_id) do update set name = excluded.name, host = excluded.host, "
                 "redirect_uris = excluded.redirect_uris, metadata = excluded.metadata, "
                 "fetched_at = excluded.fetched_at, expires_at = excluded.expires_at",
                 [client_id, doc["name"], doc["host"], doc["redirect_uris"], Jsonb(doc["metadata"]), doc["seconds"]])
    return {"client_id": client_id, "kind": "cimd", "name": doc["name"], "host": doc["host"],
            "redirect_uris": doc["redirect_uris"]}


# Grants, codes and tokens

SCOPES = ("mcp:read", "mcp:write")
REQUEST_SECONDS = 600  # a pending authorization request
CODE_SECONDS = 60
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 30 * 86400
CONNECTED_APPS = {"free": 1, "essential": 5, "pro": 10}
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")  # base64url(sha256(verifier)) without padding


def _resource_key(uri: str) -> str:
    """Resources compare without one trailing slash."""
    return uri[:-1] if uri.endswith("/") else uri


def _with_query(uri: str, **params: str | None) -> str:
    return uri + ("&" if "?" in uri else "?") + urlencode({k: v for k, v in params.items() if v is not None})


def _consent_host(kind: str, host: str, redirect_uri: str) -> str:
    """What the consent card names. A CIMD client: its document's host. A registered client's name is self-declared,
    so it is where this request's code goes: an https host, "this device" for loopback, or an app's own scheme."""
    if kind == "cimd":
        return host
    if _loopback(redirect_uri):
        return "this device"
    parts = urlsplit(redirect_uri)
    if parts.scheme == "https":
        return parts.hostname
    return f"{parts.scheme}://{parts.netloc}" if parts.netloc else f"{parts.scheme}:"


def _sweep(conn: Connection) -> None:
    # ponytail: every new authorization request sweeps, like open_session does for sessions
    conn.execute("delete from oauth_pending_requests where expires_at <= now()")
    conn.execute("delete from oauth_auth_codes where expires_at <= now() or used_at is not null")
    conn.execute("delete from oauth_tokens where expires_at <= now()")
    conn.execute("delete from oauth_clients c where kind = 'dcr' and created_at < now() - interval '7 days' "
                 "and not exists (select 1 from oauth_grants g where g.client_id = c.client_id)")


def start_request(conn: Connection, params) -> str:
    """Checks an authorization request and keeps it for 10 minutes; answers its id. Anything wrong is refused on our
    own page, never sent to the redirect_uri: registration is open, so that would let anyone bounce this instance
    to their page (RFC 9700 4.11.2). The browser goes there only once the person has acted on the consent card."""
    _sweep(conn)
    client = get_client(conn, params.get("client_id") or "")
    if client is None:
        raise OAuthError("invalid_client", "This app is not known here, or its description could not be read.")
    redirect_uri = params.get("redirect_uri") or ""
    if not redirect_allowed(client, redirect_uri):
        raise OAuthError("invalid_request", "This app asked to send you to an address it never registered.")
    if params.get("response_type") != "code":
        raise OAuthError("unsupported_response_type", "Only response_type=code is supported.")
    if params.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(params.get("code_challenge") or ""):
        raise OAuthError("invalid_request", "A code_challenge with code_challenge_method=S256 is required.")
    state = params.get("state")
    if state is not None and len(state) > MAX_URI:
        raise OAuthError("invalid_request", "The state is too long.")
    asked = set((params.get("scope") or "mcp:read").split())
    if not asked <= set(SCOPES):
        raise OAuthError("invalid_scope", "Only the scopes mcp:read and mcp:write exist.")
    wanted = params.get("resource")
    if wanted and _resource_key(wanted) != _resource_key(resource()):
        raise OAuthError("invalid_target", f"The only resource here is {resource()}.")
    req = accounts.new_token()
    conn.execute("insert into oauth_pending_requests (id, client_id, redirect_uri, state, scope_requested, "
                 "code_challenge, resource, expires_at) values (%s, %s, %s, %s, %s, %s, %s, "
                 "now() + make_interval(secs => %s))",
                 [req, client["client_id"], redirect_uri, state, [s for s in SCOPES if s in asked],
                  params["code_challenge"], _resource_key(resource()), REQUEST_SECONDS])
    return req


def _card(row: dict) -> dict:
    return {"id": row["id"], "client_id": row["client_id"], "client_name": row["name"],
            "client_host": _consent_host(row["kind"], row["host"], row["redirect_uri"]),
            "redirect_uri": row["redirect_uri"], "state": row["state"],
            "write_offered": "mcp:write" in row["scope_requested"]}


def pending(conn: Connection, req: str) -> dict | None:
    """A live authorization request, as the consent card shows it."""
    row = conn.execute("select p.*, c.kind, c.name, c.host from oauth_pending_requests p join oauth_clients c "
                       "using (client_id) where p.id = %s and p.expires_at > now()", [req]).fetchone()
    return row and _card(row)


def _take(conn: Connection, req: str) -> dict:
    """Ends a pending request and answers it; only one approve or deny can win it."""
    row = conn.execute("delete from oauth_pending_requests p using oauth_clients c where p.id = %s "
                       "and p.expires_at > now() and c.client_id = p.client_id returning p.*, c.kind, c.name, c.host",
                       [req]).fetchone()
    if row is None:
        raise OAuthError("invalid_request", "This request has ended. Connect again from the app.", 404)
    return row


def app_room(conn: Connection, team_id: int, client_id: str, *, name: str | None = None,
             host: str | None = None) -> bool:
    """Whether the team may connect this app: its other connected apps stay under the plan's cap. A live grant with
    the same client_id, or the same name and host (an app that registered again, say on a new install), is this
    app. Apps are counted by name and host for the same reason."""
    if not billing.billing_enabled():
        return True
    others = conn.execute("select count(distinct (client_name, client_host)) as n from oauth_grants "
                          "where team_id = %s and revoked_at is null and client_id <> %s "
                          "and (client_name, client_host) is distinct from (%s, %s)",
                          [team_id, client_id, name, host]).fetchone()["n"]
    return others < CONNECTED_APPS.get(billing.team_plan(conn, team_id), 1)


def approve(conn: Connection, req: str, *, user_id: int, team_id: int, write: bool) -> str:
    """Grants the request (write only if the client asked and the person ticked it) and answers the redirect that
    carries a 60-second code."""
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, %s)", [_OAUTH_APPROVE_LOCK, int(team_id)])
        row = _take(conn, req)
        card = _card(row)
        if not app_room(conn, team_id, row["client_id"], name=card["client_name"], host=card["client_host"]):
            raise OAuthError("access_denied", "Connected app limit reached.", 403)
        scopes = ["mcp:read"] + (["mcp:write"] if write and card["write_offered"] else [])
        # ponytail: no unique index on (user_id, client_id), so two approvals racing for the same app can make two
        # grants; both work and both list. A unique index if it shows up.
        old = conn.execute("select id, revoked_at from oauth_grants where user_id = %s and client_id = %s "
                           "and team_id = %s for update", [user_id, row["client_id"], team_id]).fetchone()
        if old is None:
            grant_id = conn.execute("insert into oauth_grants (user_id, team_id, client_id, client_name, client_host, "
                                    "scopes) values (%s, %s, %s, %s, %s, %s) returning id",
                                    [user_id, team_id, row["client_id"], card["client_name"], card["client_host"],
                                     scopes]).fetchone()["id"]
        else:
            grant_id = old["id"]
            conn.execute("update oauth_grants set scopes = %s, client_name = %s, client_host = %s, revoked_at = null "
                         "where id = %s", [scopes, card["client_name"], card["client_host"], grant_id])
            if old["revoked_at"] is not None:  # tokens and codes from before the revocation stay dead
                conn.execute("delete from oauth_tokens where grant_id = %s", [grant_id])
                conn.execute("delete from oauth_auth_codes where grant_id = %s", [grant_id])
        code = accounts.new_token()
        conn.execute("insert into oauth_auth_codes (code_hash, grant_id, redirect_uri, code_challenge, resource, "
                     "scopes, expires_at) values (%s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))",
                     [accounts.token_hash(code), grant_id, row["redirect_uri"], row["code_challenge"],
                      row["resource"], scopes, CODE_SECONDS])
    return _with_query(row["redirect_uri"], code=code, state=row["state"])


def deny(conn: Connection, req: str) -> str:
    row = _take(conn, req)
    return _with_query(row["redirect_uri"], error="access_denied", state=row["state"])


def _issue(conn: Connection, grant_id: int, family_id: str, resource_: str, scopes: list[str]) -> dict:
    access, refresh = accounts.new_token(), accounts.new_token()
    conn.execute("insert into oauth_tokens (token_hash, kind, grant_id, family_id, resource, scopes, expires_at) "
                 "values (%s, 'access', %s, %s, %s, %s, now() + make_interval(secs => %s)), "
                 "(%s, 'refresh', %s, %s, %s, %s, now() + make_interval(secs => %s))",
                 [accounts.token_hash(access), grant_id, family_id, resource_, scopes, ACCESS_SECONDS,
                  accounts.token_hash(refresh), grant_id, family_id, resource_, scopes, REFRESH_SECONDS])
    return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_SECONDS, "refresh_token": refresh,
            "scope": " ".join(s for s in SCOPES if s in scopes)}


def _fields(form, *names: str) -> list[str]:
    values = [form.get(n) or "" for n in names]
    if missing := [n for n, v in zip(names, values) if not v]:
        raise OAuthError("invalid_request", f"Missing {', '.join(missing)}.")
    return values


def _bad(what: str) -> OAuthError:
    return OAuthError("invalid_grant", f"This {what} is not valid: it is unknown, used, expired or revoked.")


def _trade_code(conn: Connection, form) -> dict:
    code, verifier, client_id, redirect_uri = _fields(form, "code", "code_verifier", "client_id", "redirect_uri")
    # One statement marks the code used, so two racing trades cannot both win. A failed check below still burns it.
    row = conn.execute("update oauth_auth_codes c set used_at = now() from oauth_grants g where c.code_hash = %s "
                       "and c.used_at is null and c.expires_at > now() and g.id = c.grant_id and g.revoked_at is null "
                       "returning c.grant_id, c.redirect_uri, c.code_challenge, c.resource, g.client_id, g.scopes",
                       [accounts.token_hash(code)]).fetchone()
    if row is None:
        raise _bad("code")
    if not _PKCE_VERIFIER.fullmatch(verifier):
        raise _bad("code")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    wanted = form.get("resource")
    if (not hmac.compare_digest(challenge, row["code_challenge"].encode()) or client_id != row["client_id"]
            or redirect_uri != row["redirect_uri"] or (wanted and _resource_key(wanted) != row["resource"])):
        raise _bad("code")
    return _issue(conn, row["grant_id"], accounts.new_token(), row["resource"], row["scopes"])


def _rotate(conn: Connection, form) -> dict:
    token, client_id = _fields(form, "refresh_token", "client_id")
    wanted = form.get("resource")
    wanted = _resource_key(wanted) if wanted else None
    digest = accounts.token_hash(token)
    row = conn.execute("update oauth_tokens t set replaced_at = now() from oauth_grants g where t.token_hash = %s "
                       "and t.kind = 'refresh' and t.replaced_at is null and t.revoked_at is null "
                       "and t.expires_at > now() and g.id = t.grant_id and g.revoked_at is null and g.client_id = %s "
                       "and (%s::text is null or t.resource = %s) "
                       "returning t.grant_id, t.family_id, t.resource, g.scopes",
                       [digest, client_id, wanted, wanted]).fetchone()
    if row is None:
        # A refresh token presented again after its rotation was copied: end the whole grant.
        reused = conn.execute("update oauth_grants g set revoked_at = now() from oauth_tokens t "
                              "where t.token_hash = %s and t.kind = 'refresh' and t.replaced_at is not null "
                              "and g.id = t.grant_id and g.revoked_at is null returning g.id, g.team_id, g.user_id",
                              [digest]).fetchone()
        if reused:
            telemetry.record("mcp.oauth_token_reused", level="warning", grant_id=reused["id"],
                             team_id=reused["team_id"], user_id=reused["user_id"])
        raise _bad("refresh token")
    return _issue(conn, row["grant_id"], row["family_id"], row["resource"], row["scopes"])


def token(conn: Connection, form) -> dict:
    """The token endpoint: trades a code (PKCE S256) or rotates a refresh token. Scopes are the grant's current ones."""
    grant_type = form.get("grant_type")
    if not grant_type:
        raise OAuthError("invalid_request", "Missing grant_type.")
    if grant_type == "authorization_code":
        return _trade_code(conn, form)
    if grant_type == "refresh_token":
        return _rotate(conn, form)
    raise OAuthError("unsupported_grant_type", "Only authorization_code and refresh_token are supported.")


def revoke(conn: Connection, token: str) -> None:
    """Ends the grant behind an access or refresh token. Unknown tokens are fine (RFC 7009)."""
    conn.execute("update oauth_grants g set revoked_at = now() from oauth_tokens t where t.token_hash = %s "
                 "and g.id = t.grant_id and g.revoked_at is null", [accounts.token_hash(token)])


def verify(conn: Connection, token: str) -> dict | None:
    """Who a live access token speaks for, with the intersection of token and grant scopes; None when invalid."""
    row = conn.execute("select g.id as grant_id, g.user_id, g.team_id, g.client_name, g.client_host, "
                       "g.scopes as grant_scopes, t.scopes as token_scopes, "
                       "(g.last_used_at is null or g.last_used_at < now() - interval '1 minute') as stale "
                       "from oauth_tokens t join oauth_grants g on g.id = t.grant_id where t.token_hash = %s "
                       "and t.kind = 'access' and t.revoked_at is null and t.expires_at > now() "
                       "and t.resource = %s and g.revoked_at is null",
                       [accounts.token_hash(token), _resource_key(resource())]).fetchone()
    if row is None:
        return None
    grant_scopes = set(row.pop("grant_scopes") or ())
    token_scopes = row.pop("token_scopes") or ()
    row["scopes"] = [s for s in token_scopes if s in grant_scopes]
    if row.pop("stale"):
        conn.execute("update oauth_grants set last_used_at = now() where id = %s "
                     "and (last_used_at is null or last_used_at < now() - interval '1 minute')", [row["grant_id"]])
    accounts.touch_last_seen(conn, row["user_id"])
    return row


# A team's connected apps. No row rules on these tables: every query filters team_id itself.

def team_grants(conn: Connection, team_id: int) -> list[dict]:
    return conn.execute("select id, client_name, client_host, scopes, created_at, last_used_at from oauth_grants "
                        "where team_id = %s and revoked_at is null order by created_at, id", [team_id]).fetchall()


def set_write(conn: Connection, team_id: int, grant_id: int, write: bool) -> bool:
    """Drops mcp:write from a live grant of this team (it reaches live tokens at once). Write is never added here:
    the client must ask for it and the person tick it, so turning it back on means connecting the app again.
    False when the grant is not the team's, or when asked to add write it does not hold."""
    if write:
        return conn.execute("select 1 from oauth_grants where id = %s and team_id = %s and revoked_at is null "
                            "and 'mcp:write' = any(scopes)", [grant_id, team_id]).fetchone() is not None
    row = conn.execute("update oauth_grants set scopes = array_remove(scopes, 'mcp:write') where id = %s "
                       "and team_id = %s and revoked_at is null returning id", [grant_id, team_id]).fetchone()
    return row is not None


def revoke_grant(conn: Connection, team_id: int, grant_id: int) -> bool:
    return conn.execute("update oauth_grants set revoked_at = now() where id = %s and team_id = %s "
                        "and revoked_at is null returning id", [grant_id, team_id]).fetchone() is not None
