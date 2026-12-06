"""Signing the Mac app in through the browser (the /auth/app routes in app.py). The app opens the browser with an S256
challenge (RFC 7636) and its own state; the person signs in on the web as usual and chooses on the consent page; the
browser hands the app a code at CALLBACK, good once and for 60 seconds; the app trades the code and its verifier for a
session (POST /api/login/app). One row per flow: found by the hash of the browser's cookie until the choice, then by
the hash of the code. Neither secret is stored or logged in the clear."""
import base64
import hashlib
import hmac
import re
import secrets
from urllib.parse import quote

from psycopg import Connection

from classeur.oauth import _counted

CALLBACK = "app.papertight.mac:/auth"  # the Mac app's own address (RFC 8252 7.1), fixed here, never read from a request
COOKIE = "app_sign_in"                 # the browser's flow
FLOW_SECONDS = 600                     # to sign in and choose
CODE_SECONDS = 60                      # for the app to trade the code
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")  # RFC 7636 4.1
_starts: dict = {}                     # address -> times of its recent flows


def s256(verifier: str) -> str:
    """BASE64URL(SHA256(verifier)) without padding: the challenge an app sends for this verifier (RFC 7636 4.2)."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode().rstrip("=")


def valid_challenge(value: str) -> bool:
    """43 base64url characters that are the 32 bytes of a SHA-256, written as s256 writes them."""
    return (re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is not None
            and base64.urlsafe_b64encode(base64.urlsafe_b64decode(value + "=")).decode().rstrip("=") == value)


def valid_state(value: str) -> bool:
    return 0 < len(value) <= 512 and "\x00" not in value  # given back as it came; Postgres text holds no NUL


def start_allowed(ip: str) -> bool:
    """30 flows per address in 10 minutes, as /oauth/authorize allows: each one is a row."""
    return _counted(_starts, ip, 600, 30)


def _bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass")  # a JSON body can hold a lone surrogate: refused, never a 500


def _hash(secret: str) -> str:
    return hashlib.sha256(_bytes(secret)).hexdigest()


def start(conn: Connection, challenge: str, state: str) -> str:
    """A new flow for one browser; the value of the cookie that holds it. Ended flows and codes are swept here."""
    token = secrets.token_urlsafe(32)
    conn.execute("delete from app_sign_ins where expires_at <= now()")
    conn.execute("""insert into app_sign_ins (flow_hash, challenge, state, csrf, expires_at)
                    values (%s, %s, %s, %s, now() + make_interval(secs => %s))""",
                 [_hash(token), challenge, state, secrets.token_urlsafe(32), FLOW_SECONDS])
    return token


def pending(conn: Connection, token: str | None) -> dict | None:
    """The browser's flow while it waits for a choice, with its form token. None once chosen, ended or unknown."""
    if not token:
        return None
    return conn.execute("""select csrf from app_sign_ins
                           where flow_hash = %s and code_hash is null and expires_at > now()""",
                        [_hash(token)]).fetchone()


def callback(**params: str) -> str:
    """CALLBACK with these parameters, each value percent-encoded whole: only RFC 3986 unreserved characters stay."""
    return CALLBACK + "?" + "&".join(f"{name}={quote(value, safe='')}" for name, value in params.items())


def _chosen(conn: Connection, token: str | None, csrf: str) -> bool:
    flow = pending(conn, token)
    return flow is not None and hmac.compare_digest(_bytes(flow["csrf"]), _bytes(csrf))


def approve(conn: Connection, token: str | None, csrf: str, user_id: int) -> str | None:
    """Where the browser hands the app its code, minted for this person and this flow's challenge, or None when the
    flow ended or the form is not this flow's. Of two clicks at once, one gets a code and the other None."""
    if not _chosen(conn, token, csrf):
        return None
    code = secrets.token_urlsafe(32)
    row = conn.execute("""update app_sign_ins set user_id = %s, code_hash = %s,
                                 expires_at = now() + make_interval(secs => %s)
                          where flow_hash = %s and code_hash is null and expires_at > now() returning state""",
                       [user_id, _hash(code), CODE_SECONDS, _hash(token)]).fetchone()
    return None if row is None else callback(code=code, state=row["state"])


def cancel(conn: Connection, token: str | None, csrf: str) -> str | None:
    """Where the browser tells the app it was cancelled, with no code made; None as for approve."""
    if not _chosen(conn, token, csrf):
        return None
    row = conn.execute("delete from app_sign_ins where flow_hash = %s and code_hash is null returning state",
                       [_hash(token)]).fetchone()
    return None if row is None else callback(error="cancelled", state=row["state"])


def redeem(conn: Connection, code: str, verifier: str) -> tuple[int | None, str]:
    """(the person, "ok") for a fresh code and the verifier of its challenge, else (None, why). The attempt uses the
    code up whatever its outcome, in one statement: a code is never tried twice, even by two requests at once."""
    row = conn.execute("""delete from app_sign_ins where code_hash = %s
                          returning user_id, challenge, expires_at > now() as fresh""", [_hash(code)]).fetchone()
    if row is None or row["user_id"] is None:
        return None, "unknown"
    if not row["fresh"]:
        return None, "expired"
    if not _VERIFIER.fullmatch(verifier) or not hmac.compare_digest(s256(verifier), row["challenge"]):
        return None, "verifier"
    return row["user_id"], "ok"
