import asyncio
import gzip
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import asdict
from datetime import date
from functools import lru_cache
from decimal import Decimal
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Query, Request, UploadFile
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from classeur import (accounts, admin_business, admin_people, admin_telemetry, app_sign_in, archive, billing, charts,
                      emails, exports, google, llm as llm_cfg, mail_out, mail_webhooks, mcp_server, missing, oauth,
                      queries, telemetry, telemetry_store, usage, weekly, weekly_actions, xlsx_sandbox)
from classeur.agent import DEFAULT_MODEL, HISTORY_TURNS, MODELS, answer
from classeur.corrections import (ConflictError, CorrectionError, NotFoundError, apply_proposal, conflict_count,
                                  dismiss_proposal, list_corrections, remove_entity, undo_correction)
from classeur.db import apply_schema, connect, connect_admin, refuse_default_secrets, set_team
from classeur.gpu import stub
from classeur.gpu.session import Session, all_sessions, reader_sessions
from classeur.gpu.tunnel import stub_command
from classeur.identity import load_me, parse_identifiers, save_me
from classeur.payments import (PaymentError, confirm_payment, dismiss_payment_suggestion, home_suggested_matches,
                               payment_candidates, payment_detail, undo_payment)
from classeur.queue import enqueue
from classeur.readers.mail import mail_in_domain
from classeur.resolve import LOCK, resolve_all
from classeur.store import UploadTooLargeError, add_file, delete_document, file_path, get_document
from classeur.web_telemetry import RequestTelemetry, browser_event, route_name

LOCAL_HOSTS = ["localhost", "127.0.0.1"]
# Only these are shown in the browser; anything else (HTML, SVG, …) is downloaded, so a file can't run code here.
INLINE = {"application/pdf", "image/png", "image/jpeg", "image/webp"}
COOKIE = "classeur_session"
SESSION_SECONDS = 30 * 24 * 3600  # as long as the sessions table keeps a session (schema.sql)

STUB = Path(stub.__file__)  # piped to the GPU box by /gpu/stream

templates = Jinja2Templates(directory=Path(__file__).with_name("templates"))  # the owner's pages, the Mac app's consent

# "Who I am" keys → the identifiers they fill (identity.normalize_identifiers reads both spellings).
FORM_KEYS = {"siren": "siren", "siret": "siret", "eik": "eik", "vat": "vat", "iban": "iban", "email": "emails",
             "phone": "phones", "domain": "domains"}
INVITE_GONE = "Ask for a new one below."
TOO_MANY_SIGNUPS = "Too many sign-ups just now. Try again in an hour."


class _NoQuery(logging.Filter):
    """uvicorn's access line without the query string, which can hold a search the visitor typed."""
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) >= 3 and isinstance(record.args[2], str):
            record.args = (*record.args[:2], record.args[2].split("?", 1)[0], *record.args[3:])
        return True


def _scrub_telemetry() -> None:
    try:
        telemetry_store.scrub_existing(telemetry.full_teams())
    except Exception as exc:  # the next boot tries again; never stop the app for it
        print(f"telemetry scrub failed: {type(exc).__name__}", flush=True)


def _run_maintenance() -> None:
    try:
        with connect_admin() as admin:
            usage.release_held(admin)
    except Exception as exc:
        telemetry.record_exception("usage.release_failed", exc)
    try:
        with connect_admin() as admin:
            exports.purge_expired(admin)
    except Exception as exc:
        telemetry.record_exception("export.purge_failed", exc)


async def _maintenance_loop() -> None:
    while True:
        await asyncio.sleep(30)
        await asyncio.to_thread(_run_maintenance)


@asynccontextmanager
async def lifespan(app: FastAPI):
    refuse_default_secrets()
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _NoQuery) for f in access.filters):
        access.addFilter(_NoQuery())
    billing.validate_config()
    try:
        with connect_admin() as admin:
            apply_schema(admin)
    except Exception as exc:
        await telemetry.record_exception_async("app.startup_error", exc)
        raise
    scrub = asyncio.create_task(asyncio.to_thread(_scrub_telemetry))  # in the background: serving starts at once
    await telemetry.record_async("app.started")
    # Telemetry forgets after 30 days: once a day its numbers are copied to where the admin page keeps them.
    roll_up = asyncio.create_task(admin_business.roll_up_daily())
    prune = asyncio.create_task(telemetry.prune_periodically())
    weekly_loop = asyncio.create_task(weekly.run_forever())
    maintenance = asyncio.create_task(_maintenance_loop())
    try:
        async with mcp_server.running():
            yield
    finally:
        for task in (roll_up, prune, weekly_loop, maintenance, scrub):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)  # /openapi.json would list /gpu


def allowed_hosts() -> list[str]:
    """localhost, and the names the app is served under: PUBLIC_HOSTS, separated by commas."""
    return LOCAL_HOSTS + [h.strip().lower() for h in os.environ.get("PUBLIC_HOSTS", "").split(",") if h.strip()]


def _our_page(origin: str, request: Request) -> bool:
    """The page that sent this is ours: served from PUBLIC_HOSTS over HTTPS, or from the exact local host/scheme/port
    the request arrived on (so another program on localhost or plain HTTP against an HTTPS origin is refused)."""
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    orig_scheme = parts.scheme.lower()
    if orig_scheme not in ("http", "https"):
        return False
    page = parts.netloc.lower()
    if page in allowed_hosts()[len(LOCAL_HOSTS):]:
        return orig_scheme == "https"
    return page == request.headers.get("host", "").lower() and orig_scheme == request.url.scheme.lower()


# Machine clients (MCP, OAuth) post from anywhere and carry their own credentials, so no cross-site check; browser-based
# ones (MCP Inspector) also need CORS on the discovery and token routes.
_TOKEN_PATHS = {"/mcp", "/oauth/token", "/oauth/revoke", "/oauth/register"}
_CORS = {"/.well-known/oauth-protected-resource": "GET, OPTIONS",
         "/.well-known/oauth-protected-resource/mcp": "GET, OPTIONS",
         "/.well-known/oauth-authorization-server": "GET, OPTIONS",
         "/oauth/token": "POST, OPTIONS", "/oauth/revoke": "POST, OPTIONS", "/oauth/register": "POST, OPTIONS"}


def _cors(response: Response, methods: str) -> Response:
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = methods
    response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, MCP-Protocol-Version"
    return response


@app.middleware("http")
async def refuse_other_hosts_and_cross_site_writes(request: Request, call_next):
    hosts = allowed_hosts()
    # DNS rebinding: a website whose name resolves to this server would otherwise read your documents.
    if request.url.hostname not in hosts:
        await telemetry.record_async("http.rejected", level="warning", reason="Invalid host")
        return PlainTextResponse("Invalid host header", status_code=400)
    # Any website can send a form here; only our own pages may change anything. Polar and Resend webhooks authenticate
    # by HMAC, and one-use email action tokens (/api/w/...) authenticate solely by their secret token (including RFC 8058
    # one-click unsubscribe).
    if (request.method not in ("GET", "HEAD", "OPTIONS")
            and request.url.path not in _TOKEN_PATHS | {"/api/webhooks/polar", "/api/webhooks/resend"}
            and not request.url.path.startswith("/api/w/")):
        origin = request.headers.get("origin")
        if request.headers.get("sec-fetch-site") == "cross-site" or (origin and not _our_page(origin, request)):
            await telemetry.record_async("http.rejected", level="warning", reason="Cross-site write")
            return PlainTextResponse("Cross-site request refused", status_code=403)
    path = request.url.path
    cors = _CORS.get(path)
    if cors and request.method == "OPTIONS" and oauth.enabled():
        return _cors(Response(status_code=204), cors)
    response = await call_next(request)
    if cors:
        _cors(response, cors)
    if path == "/mcp" or path.startswith("/oauth/"):
        response.headers["Cache-Control"] = "no-store"
    elif path.startswith("/api/") or path == "/gpu":
        response.headers.setdefault("Cache-Control", "private, no-store")
    if build := web_build():  # an open tab that sees another build reloads at its next page (web/src/lib/api.ts)
        response.headers["X-Papertight-Build"] = build
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if request.url.hostname not in LOCAL_HOSTS and request.url.scheme == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains; preload")
    return response


_COMPRESSIBLE = (
    "text/html",
    "text/plain",
    "text/css",
    "text/javascript",
    "application/javascript",
    "application/json",
    "application/xml",
    "image/svg+xml",
)


class SafeGZipMiddleware:
    """Compresses HTML, JSON, SVG, CSS, JS, XML, and plain text responses while passing streaming (SSE/NDJSON),
    pre-compressed assets, and binary files through untouched."""

    def __init__(self, app: ASGIApp, minimum_size: int = 500, compresslevel: int = 6) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or "gzip" not in Headers(scope=scope).get("accept-encoding", ""):
            await self.app(scope, receive, send)
            return

        initial_message: Message | None = None
        chunks: list[bytes] = []
        bypass = False
        started = False

        async def send_compressed(message: Message) -> None:
            nonlocal initial_message, bypass, started
            msg_type = message["type"]
            if msg_type == "http.response.start":
                headers = Headers(raw=message.get("headers", []))
                content_type = headers.get("content-type", "").lower()
                if "content-encoding" in headers or not content_type.startswith(_COMPRESSIBLE):
                    bypass = True
                    started = True
                    await send(message)
                else:
                    initial_message = message
                return
            if msg_type == "http.response.body":
                if bypass or started:
                    await send(message)
                    return
                chunks.append(message.get("body", b""))
                if message.get("more_body", False):
                    return
                started = True
                assert initial_message is not None
                body = b"".join(chunks)
                chunks.clear()
                if len(body) >= self.minimum_size:
                    compressed = gzip.compress(body, compresslevel=self.compresslevel)
                    if len(compressed) < len(body):
                        headers = MutableHeaders(raw=initial_message["headers"])
                        headers["Content-Encoding"] = "gzip"
                        headers["Content-Length"] = str(len(compressed))
                        headers.add_vary_header("Accept-Encoding")
                        body = compressed
                await send(initial_message)
                await send({"type": "http.response.body", "body": body, "more_body": False})
                return
            # e.g. http.response.pathsend
            if initial_message is not None and not started:
                started = True
                await send(initial_message)
            await send(message)

        await self.app(scope, receive, send_compressed)


app.add_middleware(SafeGZipMiddleware, minimum_size=500, compresslevel=6)
app.add_middleware(RequestTelemetry)


@app.exception_handler(RequestValidationError)
async def unreadable_request(request: Request, exc: RequestValidationError):
    """`detail` is always one sentence the screen can show, never a list."""
    errors = exc.errors()
    await telemetry.record_async("http.validation_error", level="warning", route=route_name(request.scope),
                     issues=[{"field": list(item["loc"]), "type": item["type"]} for item in errors])
    first = errors[0] if errors else {}
    return JSONResponse({"detail": str(first.get("msg") or "The request could not be read.").removeprefix("Value error, ")},
                        status_code=422)


@app.exception_handler(StarletteHTTPException)
async def handled_request_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code >= 400 and isinstance(exc.detail, str):
        # FastAPI calls a body that stopped arriving "an error parsing the body". It is a cut connection (a slow line
        # meeting the proxy's time limit, a closed tab), not a bad request: say so, so it is not read as a bug.
        cut = isinstance(exc.__cause__, ClientDisconnect)
        await telemetry.record_async("http.rejected", level="error" if exc.status_code >= 500 else "warning",
                         route=route_name(request.scope), status=exc.status_code,
                         reason="cut: the connection closed before the whole request arrived" if cut else exc.detail,
                         **({"cut": True} if cut else {}))
    return await http_exception_handler(request, exc)


@app.exception_handler(500)
async def failed_request(request: Request, exc: Exception):
    request_id = getattr(request.state, "request_id", None)
    headers = {"X-Request-ID": request_id} if request_id else None
    return PlainTextResponse("Internal Server Error", status_code=500, headers=headers)


def _record_actor(request: Request, user: dict) -> None:
    request.state.team_id = user["team_id"]
    request.state.user_id = user["id"]


def db(request: Request):
    """A connection inside the signed-in person's team: the database shows it that team's rows only. 401 otherwise."""
    with connect() as conn:
        user = accounts.user_for_session(conn, request.cookies.get(COOKIE))
        if user is None:
            raise HTTPException(401, "Not signed in")
        set_team(conn, user["team_id"])
        request.state.user = user
        _record_actor(request, user)
        yield conn


def optional_actor(request: Request) -> None:
    """Records the signed-in person on request.state when a valid session cookie is present."""
    token = request.cookies.get(COOKIE)
    if not token:
        return
    with connect() as conn:
        user = accounts.user_for_session(conn, token)
    if user is not None:
        request.state.user = user
        _record_actor(request, user)


def owner(request: Request) -> None:
    """Owner pages answer 404 unless the session belongs to an admin."""
    with connect() as conn:
        user = accounts.user_for_session(conn, request.cookies.get(COOKIE))
    if user is None or not user["is_admin"]:
        raise HTTPException(404)
    _record_actor(request, user)


@app.get("/admin", dependencies=[Depends(owner)], include_in_schema=False)
def admin_root():
    return RedirectResponse(admin_telemetry.ROOT, status_code=303)


app.add_api_route(admin_telemetry.ROOT, admin_telemetry.dashboard, methods=["GET"],
                  dependencies=[Depends(owner)], include_in_schema=False)
app.add_api_route(admin_telemetry.EXPORT_PATH, admin_telemetry.export_jsonl, methods=["GET"],
                  dependencies=[Depends(owner)], include_in_schema=False)
app.add_api_route(admin_telemetry.GPU_JS_PATH, admin_telemetry.gpu_live_js, methods=["GET"],
                  dependencies=[Depends(owner)], include_in_schema=False)
app.add_api_route(admin_telemetry.QUERY_PATH, admin_telemetry.agent_query, methods=["POST"], include_in_schema=False)
for path, handler in (("/admin/people/invite", admin_people.invite), ("/admin/people/link", admin_people.new_link),
                      ("/admin/people/plan", admin_people.set_plan), ("/admin/people/remove", admin_people.remove)):
    app.add_api_route(path, handler, methods=["POST"], dependencies=[Depends(owner)], include_in_schema=False)
app.add_api_route("/api/telemetry/browser", browser_event, methods=["POST"], status_code=204,
                  dependencies=[Depends(optional_actor)], include_in_schema=False)


def corrections_enabled() -> bool:
    return os.environ.get("ALLOW_CORRECTIONS", "on").strip().lower() not in ("0", "false", "off", "no")


def signups_enabled() -> bool:
    return os.environ.get("ALLOW_SIGNUPS", "off").strip().lower() in ("1", "true", "on", "yes")


MODEL_LABELS = {"deepseek-1017": "DeepSeek-V4.1-Flash-1017", "deepseek": "DeepSeek-V4.1-Flash", "qwen": "Qwen3.8-27B"}


def _chat_models() -> tuple[dict[str, str], str]:
    override = llm_cfg.chat_model_override()
    if override:
        return {override: override}, override
    return MODEL_LABELS, DEFAULT_MODEL


# Sign-in.

def _session(user: dict) -> dict:
    models, default_model = _chat_models()
    data = {"user": {k: user[k] for k in ("id", "name", "email", "is_admin", "first_visit_done", "has_password")},
            "team": {"id": user["team_id"], "name": user["team_name"]},
            "weekly_email": user["weekly_email"], "digest_every": user["digest_every"],
            "corrections_enabled": corrections_enabled(), "models": models, "default_model": default_model}
    if (os.environ.get("WEEKLY_EMAIL_TEAMS") or "").strip():
        data["weekly_email_enabled"] = True
    snap = billing.billing_snapshot(user)
    if billing.billing_enabled():
        data["billing"] = snap
    if billing.team_has_mail_in(user["team_id"], snap["plan"]):
        data["mail_in"] = f"{user['mail_in']}@{mail_in_domain()}"
    if user.get("team_members", 1) > 1:
        data["shared_team"] = True
    if user["is_admin"]:
        data["telemetry_enabled"] = telemetry.enabled()
    if oauth.enabled() and oauth.team_allowed(user["team_id"]):
        data["mcp_url"] = oauth.resource()
    return data


def _open_session(request: Request, conn, user_id: int) -> tuple[str, dict]:
    """A new session for this person: its cookie value, and the person."""
    token = accounts.open_session(conn, user_id)
    user = accounts.session_user(conn, user_id)
    _record_actor(request, user)
    telemetry.record("auth.signed_in")
    return token, user


def _with_cookie(response: Response, request: Request, token: str) -> Response:
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, path="/", httponly=True, samesite="lax",
                        secure=request.url.hostname not in LOCAL_HOSTS)
    return response


def _signed_in(request: Request, conn, user_id: int) -> Response:
    """Opens a session for this person and answers with it and its cookie."""
    token, user = _open_session(request, conn, user_id)
    return _with_cookie(JSONResponse(_session(user)), request, token)


OAUTH_NEXT = "oauth_next"  # the pending authorization request to come back to after sign-in (/oauth/authorize)


def _oauth_next(request: Request, conn) -> str | None:
    """Where to resume after signing in: the consent card, when the oauth_next cookie names a live pending request.
    The value is only ever looked up, never followed as an address."""
    req = request.cookies.get(OAUTH_NEXT)
    return f"/oauth/authorize?req={req}" if req and oauth.enabled() and oauth.pending(conn, req) else None


def _spend_oauth_next(request: Request, response: Response) -> Response:
    """oauth_next is read once: cleared whether or not it was still good."""
    if OAUTH_NEXT in request.cookies:
        response.delete_cookie(OAUTH_NEXT, path="/")
    return response


class Login(BaseModel):
    email: str
    password: str


class NewPassword(BaseModel):
    password: str
    name: str = ""  # asked only of someone invited from the waiting list, who has none yet


class WeeklyEmailToggle(BaseModel):
    on: bool
    every: Literal["week", "month"] | None = None


@app.get("/api/auth/config")
def auth_config():
    """Signed-out auth options for the sign-in and sign-up screens."""
    return JSONResponse(
        {
            "signups_enabled": signups_enabled(),
            "google_enabled": google.configured(),
            "mail_out_enabled": mail_out.configured(),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/session")
def session(request: Request, conn=Depends(db)):
    user = request.state.user
    cookie_lang = (request.cookies.get(_LANG_COOKIE) or "").strip().lower()
    if cookie_lang in ("en", "fr") and cookie_lang != user["lang"]:
        accounts.set_lang(conn, user["id"], cookie_lang)
        user["lang"] = cookie_lang
    return JSONResponse(_session(user), headers={"Cache-Control": "no-store"})


@app.put("/api/account/weekly-email")
def set_weekly_email(body: WeeklyEmailToggle, request: Request, conn=Depends(db)):
    accounts.set_weekly_email(conn, request.state.user["id"], body.on, body.every)
    return _session(accounts.session_user(conn, request.state.user["id"]))


@app.get("/api/usage")
def team_usage(request: Request, conn=Depends(db)):
    """This month's documents and questions against the plan, and how many documents wait over the cap."""
    return JSONResponse(usage.of_team(conn, request.state.user["team_id"]), headers={"Cache-Control": "no-store"})


@app.get("/api/founding")
def founding():
    """Signed out too: how many Founding seats are left, for the landing's pricing. `left` is null when it is not offered."""
    left = billing.founding_left() if billing.billing_enabled() else None
    return JSONResponse({"seats": billing.FOUNDING_SEATS, "left": left}, headers={"Cache-Control": "no-store"})


@app.post("/api/session/first-visit")
def first_visit(request: Request, conn=Depends(db)):
    """The first-visit screen was seen (filled in or skipped): it is not shown again."""
    accounts.first_visit_done(conn, request.state.user["id"])
    return _session(accounts.session_user(conn, request.state.user["id"]))


# Limit concurrent scrypt verifications so unauthenticated bursts cannot OOM or starve the sync threadpool.
_SCRYPT_SEM = threading.BoundedSemaphore(6)
_LOGIN_PER_NET_15M = 30
_FORGOT_PER_NET_HOUR = 15
_RATE_LOCK = threading.Lock()
_RATE_MAX_KEYS = 10_000
_login_by_net: dict[str, list[float]] = {}
_forgot_by_net: dict[str, list[float]] = {}


def _consume_net_slot(table: dict[str, list[float]], ip: str, window_s: float, cap: int) -> bool:
    net = _net_key(ip)
    if net is None:
        return True
    now = time.monotonic()
    cutoff = now - window_s
    with _RATE_LOCK:
        if len(table) >= _RATE_MAX_KEYS and net not in table:
            for stale in [k for k, ts in table.items() if not ts or ts[-1] <= cutoff]:
                del table[stale]
            if len(table) >= _RATE_MAX_KEYS:
                oldest = min(table, key=lambda k: table[k][-1] if table[k] else 0.0)
                del table[oldest]
        recent = [t for t in table.get(net, ()) if t > cutoff]
        if len(recent) >= cap:
            table[net] = recent
            return False
        recent.append(now)
        table[net] = recent
        return True


@app.post("/api/login")
def login(body: Login, request: Request):
    if not _consume_net_slot(_login_by_net, _client_ip(request), 900.0, _LOGIN_PER_NET_15M):
        telemetry.record("auth.login_rate_limited", level="warning")
        raise HTTPException(429, "Too many sign-in attempts from this network. Try again in a few minutes.")
    if not _SCRYPT_SEM.acquire(blocking=False):
        telemetry.record("auth.login_busy", level="warning")
        raise HTTPException(429, "Too many sign-in attempts right now. Try again in a moment.")
    try:
        with connect() as conn:
            try:
                user_id = accounts.sign_in(conn, body.email, body.password)
            except accounts.WrongPassword as e:
                telemetry.record("auth.login_failed", level="warning", reason=e.reason, locked=e.locked,
                                 target_user_id=e.user_id, target_team_id=e.team_id)
                raise HTTPException(401, f"Wrong email or password. After several wrong tries, wait "
                                         f"{accounts.LOCK_MINUTES} minutes.") from e
            token, user = _open_session(request, conn, user_id)
            data = _session(user)
            if after := _oauth_next(request, conn) or _app_next(request, conn):
                data["next"] = after
    finally:
        _SCRYPT_SEM.release()
    return _spend_oauth_next(request, _with_cookie(JSONResponse(data), request, token))


class DeleteAccount(BaseModel):
    password: str = ""
    email: str = ""  # typed back by someone with no password (they came in with Google)


@app.post("/api/logout")
def logout(request: Request):
    with connect() as conn:
        accounts.close_session(conn, request.cookies.get(COOKIE))
    response = Response(status_code=204)
    response.delete_cookie(COOKIE, path="/")
    return response


@app.post("/api/account/delete")
def delete_account(body: DeleteAccount, request: Request, background_tasks: BackgroundTasks, conn=Depends(db)):
    """Permanently closes the signed-in person's account (and their workspace when they are its only member)."""
    user = request.state.user
    email = user["email"]  # read now, the row is gone after the deletion
    with connect_admin() as admin:
        try:
            result = accounts.delete_own_account(admin, user["id"], password=body.password, email=body.email)
        except accounts.WrongPassword as e:
            telemetry.record("auth.delete_failed", level="warning", reason=e.reason, locked=e.locked)
            if e.reason == "wrong_email":
                raise HTTPException(403, "That is not your account’s address.") from e
            raise HTTPException(
                403, f"Wrong password. After several wrong tries, wait {accounts.LOCK_MINUTES} minutes."
            ) from e
        except accounts.AccountError as e:
            raise HTTPException(409, str(e)) from e
        except billing.BillingError as e:
            raise HTTPException(e.status, str(e)) from e
    request.state.team_id = None
    request.state.user_id = None
    background_tasks.add_task(emails.deliver, "deleted", email, _lang(request), scope=result["scope"])
    response = JSONResponse(result)
    response.delete_cookie(COOKIE, path="/")
    return response


@app.get("/api/invite/{token}")
def invite(token: str):
    with connect() as conn:
        who = accounts.invite_for(conn, token)
    if who is None:
        raise HTTPException(404, INVITE_GONE)
    return JSONResponse({"name": who["name"], "email": who["email"], "reset": who["reset"]},
                        headers={"Cache-Control": "no-store"})


@app.post("/api/invite/{token}")
def use_invite(token: str, body: NewPassword, request: Request):
    with connect() as conn:
        try:
            user_id = accounts.accept_invite(conn, token, body.password, body.name)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        if user_id is None:
            raise HTTPException(404, INVITE_GONE)
        response = _signed_in(request, conn, user_id)
        telemetry.record("auth.invite_accepted")
        return response


class Forgot(BaseModel):
    email: str


def _send_reset(email: str, lang: str) -> None:
    """The cap is checked before a new link replaces the old one, so a flood of requests cannot kill a working link.
    Runs after the answer: nothing it finds or hits reaches the visitor."""
    if not mail_out.configured():
        return  # nothing can be sent, so the person's working link stays
    try:
        if not emails.can_send(email, "reset"):
            return
        with connect_admin() as admin:
            token = accounts.reset(admin, email)
        if token:
            emails.deliver("reset", email, lang, link=accounts.invite_link(token))
    except Exception as exc:  # e.g. the database gone: a background task has nobody to tell
        telemetry.record_exception("auth.reset_failed", exc)


@app.post("/api/password/forgot")
def forgot_password(body: Forgot, request: Request, background_tasks: BackgroundTasks):
    """The sign-in page's "Forgot your password?". The same 204 whether or not the address has an account, and the
    email goes out after the answer."""
    email = body.email.strip().lower()
    if len(email) > 254 or "@" not in email:
        raise HTTPException(422, "That does not look like an email address.")
    if not _consume_net_slot(_forgot_by_net, _client_ip(request), 3600.0, _FORGOT_PER_NET_HOUR):
        return Response(status_code=204)
    telemetry.record("auth.reset_requested")
    background_tasks.add_task(_send_reset, email, _lang(request))
    return Response(status_code=204)


class SignUp(BaseModel):
    email: str


def _send_signup(email: str, lang: str) -> None:
    """Makes the account and emails its link, or a reset link when the address already has one. Runs after the
    answer, so neither the answer nor its timing says whether the address was known. Counted for the admin funnel as
    access.requested: added (an account was made), known (it had one) or unsent (no email could go, nothing made);
    never the address."""
    result = "unsent"
    try:
        # Checked before the account exists: one that can never be opened is not made.
        if mail_out.configured() and emails.can_send(email, "access"):
            with connect_admin() as admin:
                token = accounts.sign_up(admin, email)
                people = admin.execute("select count(*) as n from users").fetchone()["n"]
            if token is None:
                result = "known"
                _send_reset(email, lang)  # they forgot they have one
            else:
                result = "added"
                emails.deliver("access", email, lang, link=accounts.invite_link(token))
                _signup_alert(email, people)
    except Exception as exc:  # a background task has nobody to tell
        telemetry.record_exception("auth.signup_failed", exc)
    telemetry.record("access.requested", result=result, lang=lang)


def _signup_alert(email: str, people: int) -> None:
    owner = os.environ.get("ADMIN_EMAIL", "").strip()
    if owner:
        emails.deliver("signup_alert", owner, "en", email=email, people=people, admin_url=accounts.public_url("/admin"))


def _signups_full(conn) -> bool:
    """SIGNUPS_PER_HOUR accounts were made in the last hour, by any way in."""
    recent = conn.execute("select count(*) as n from users where created_at > now() - interval '1 hour'").fetchone()
    return recent["n"] >= accounts.SIGNUPS_PER_HOUR


# Landing sign-ups per network in the last hour: monotonic times by _net_key.
# ponytail: per-process window, resets on restart; single uvicorn process today, move to Postgres if workers > 1
_net_signups: dict[str, list[float]] = {}
# Addresses that only ever come from inside (the proxy, Docker, a LAN): no per-network limit, or a proxy that lost the
# visitor's address would make everyone one network.
_INSIDE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]


def _client_ip(request: Request) -> str:
    """The visitor's address as uvicorn saw it: behind the proxy, the one --proxy-headers took from X-Forwarded-For."""
    return request.client.host if request.client else ""


def _net_key(ip: str) -> str | None:
    """One key per network: an IPv4 address as is, an IPv6 address as its /64 (one home or phone gets a whole /64).
    None for what is not an address or only comes from inside."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or any(addr in n for n in _INSIDE):
        return None
    return str(addr) if addr.version == 4 else str(ipaddress.ip_network(f"{addr}/64", strict=False))


@app.post("/api/signup")
def sign_up(body: SignUp, request: Request, background_tasks: BackgroundTasks):
    """Self-service sign-up form. Disabled unless ALLOW_SIGNUPS=on; the account opens from the link it emails."""
    if not signups_enabled():
        raise HTTPException(403, "Sign-ups are invite-only on this instance.")
    try:
        email = accounts.valid_email(body.email)
    except accounts.AccountError as e:
        raise HTTPException(422, str(e)) from e
    with connect() as conn:
        full = _signups_full(conn)
    if full:
        telemetry.record("access.requested", result="full", lang=_lang(request))
        raise HTTPException(429, TOO_MANY_SIGNUPS)
    if not _consume_net_slot(_net_signups, _client_ip(request), 3600.0, accounts.SIGNUPS_PER_NET_HOUR):
        telemetry.record("access.requested", result="limited", lang=_lang(request))
        raise HTTPException(429, TOO_MANY_SIGNUPS)
    background_tasks.add_task(_send_signup, email, _lang(request))
    return Response(status_code=204)


# Continue with Google (classeur/google.py): the button links to /auth/google, Google sends the browser back to the
# callback. Outside /api because these are pages the browser goes to, not calls the app makes.

GOOGLE_STATE = "google_state"  # the random value that proves the callback belongs to a sign-in started here


def _google_redirect_uri() -> str:
    return accounts.public_url("/auth/google/callback")


def _google_refused(reason: str) -> RedirectResponse:
    telemetry.record("auth.google_refused", level="warning", reason=reason)
    response = RedirectResponse(f"/sign-in?google={reason}", status_code=303)
    response.delete_cookie(GOOGLE_STATE, path="/auth/google")
    return response


@app.get("/auth/google", include_in_schema=False)
def google_start(request: Request):
    if not google.configured():
        return _google_refused("failed")
    state = secrets.token_urlsafe(24)
    response = RedirectResponse(google.auth_url(state, _google_redirect_uri()), status_code=303)
    response.set_cookie(GOOGLE_STATE, state, max_age=600, path="/auth/google", httponly=True, samesite="lax",
                        secure=request.url.hostname not in LOCAL_HOSTS)
    return response


@app.get("/auth/google/callback", include_in_schema=False)
def google_callback(request: Request, background_tasks: BackgroundTasks, code: str = "", state: str = "",
                    error: str = ""):
    """Signs in the person Google vouches for: known by their Google ID, else by their address, else a new account
    and team (within SIGNUPS_PER_HOUR). Refusals go back to the sign-in card with ?google=<reason>."""
    if error:
        return _google_refused("cancelled")
    expected = request.cookies.get(GOOGLE_STATE) or ""
    if not (code and expected and hmac.compare_digest(state.encode(), expected.encode())):
        return _google_refused("failed")
    try:
        person = google.exchange(code, _google_redirect_uri())
    except google.Refused as e:
        return _google_refused(e.reason)
    with connect_admin() as admin:
        try:
            user_id = accounts.google_user(admin, person["sub"], person["email"], person["name"],
                                           may_link=google.owns_address(person))
        except accounts.GoogleLinkRefused:
            return _google_refused("link")
        if user_id is None:
            if not signups_enabled():
                telemetry.record("access.requested", result="closed", lang=_lang(request), via="google")
                return _google_refused("closed")
            if _signups_full(admin):
                telemetry.record("access.requested", result="full", lang=_lang(request), via="google")
                return _google_refused("full")
            try:
                user_id = accounts.google_sign_up(admin, person["sub"], person["email"], person["name"],
                                                  may_link=google.owns_address(person))
            except accounts.GoogleLinkRefused:  # the address got an account a moment ago, with another Google ID
                return _google_refused("link")
            if user_id is None:
                return _google_refused("failed")
            people = admin.execute("select count(*) as n from users").fetchone()["n"]
            telemetry.record("access.requested", result="added", lang=_lang(request), via="google")
            background_tasks.add_task(_signup_alert, person["email"], people)
    with connect() as conn:
        token, user = _open_session(request, conn, user_id)
        after = (_oauth_next(request, conn) or _app_next(request, conn)
                 or ("/home" if user["first_visit_done"] else "/welcome"))
    response = _with_cookie(RedirectResponse(after, status_code=303), request, token)
    response.delete_cookie(GOOGLE_STATE, path="/auth/google")
    return _spend_oauth_next(request, response)


# The Mac app's sign-in (classeur/app_sign_in.py): the app opens the browser on /auth/app with its S256 challenge and
# state; the person signs in on the web as usual (password or Google, resumed by _app_next) and chooses on the consent
# page; the browser hands the app a one-use code at app_sign_in.CALLBACK; the app trades it at POST /api/login/app.

APP_CONSENT = "/auth/app/consent"  # the one place sign-in resumes the flow to: never an address from a request
APP_SIGN_IN_ENDED = "That sign-in has expired. Start again from the app."
# No script at all; forms post here, and the post may go on to the app's own address (CSP applies form-action to the
# redirect after a form too).
_APP_CSP = (f"default-src 'none'; style-src 'unsafe-inline'; form-action 'self' {app_sign_in.CALLBACK.split(':')[0]}:; "
            "frame-ancestors 'none'; base-uri 'none'")
_APP_WORDS = {
    "en": {"title": "Sign in to papertight for Mac", "question": "Sign in to papertight for Mac as {email}?",
           "note": "Your browser then asks to open papertight. Only sign in if you just asked for it in the app.",
           "approve": "Sign in", "cancel": "Cancel",
           "incomplete": "This sign-in link is not complete. Start again from the app.",
           "expired": APP_SIGN_IN_ENDED, "busy": "Too many sign-ins from here just now. Try again in a few minutes."},
    "fr": {"title": "Se connecter à papertight pour Mac",
           "question": "Se connecter à papertight pour Mac en tant que {email}\u202f?",
           "note": "Votre navigateur vous proposera ensuite d’ouvrir papertight. Ne vous connectez que si vous venez de le "
                   "demander dans l’app.",
           "approve": "Se connecter", "cancel": "Annuler",
           "incomplete": "Ce lien de connexion est incomplet. Recommencez depuis l’app.",
           "expired": "Cette connexion a expiré. Recommencez depuis l’app.",
           "busy": "Trop de connexions depuis cet endroit. Réessayez dans quelques minutes."},
}


def _app_next(request: Request, conn) -> str | None:
    """Where to resume after signing in: the Mac app's consent, while this browser's flow waits for a choice."""
    return APP_CONSENT if app_sign_in.pending(conn, request.cookies.get(app_sign_in.COOKIE)) else None


def _app_page(request: Request, kind: str, status: int, **values) -> Response:
    """The consent page (kind "consent") or one sentence (incomplete, expired, busy), in the visitor's language."""
    lang = _lang(request)
    words = _APP_WORDS[lang]
    question = words["question"].format(email=values.get("email", ""))
    response = templates.TemplateResponse(request, "app_sign_in.html",
                                          {"lang": lang, "words": words, "kind": kind, "question": question, **values},
                                          status_code=status)
    response.headers.update({"Content-Security-Policy": _APP_CSP, "Cache-Control": "no-store",
                             "X-Robots-Tag": "noindex, nofollow"})
    return response


@app.get("/auth/app", include_in_schema=False)
def app_sign_in_start(request: Request):
    """Where the Mac app opens the browser: ?challenge=<S256>&state=<its own>. Kept in a flow this browser holds, then
    on to the consent page, so the parameters never ride through sign-in."""
    challenge, state = request.query_params.getlist("challenge"), request.query_params.getlist("state")
    if not (len(challenge) == len(state) == 1 and app_sign_in.valid_challenge(challenge[0])
            and app_sign_in.valid_state(state[0])):
        return _app_page(request, "incomplete", 400)
    if not app_sign_in.start_allowed(_client_ip(request)):
        return _app_page(request, "busy", 429)
    with connect() as conn:
        token = app_sign_in.start(conn, challenge[0], state[0])
    response = RedirectResponse(APP_CONSENT, status_code=303)
    response.set_cookie(app_sign_in.COOKIE, token, max_age=app_sign_in.FLOW_SECONDS, path="/", httponly=True,
                        samesite="lax", secure=request.url.hostname not in LOCAL_HOSTS)
    return response


@app.get(APP_CONSENT, include_in_schema=False)
def app_consent(request: Request):
    """Signed in: the question, as the account signed in now. Signed out: the web sign-in, which comes back here."""
    with connect() as conn:
        flow = app_sign_in.pending(conn, request.cookies.get(app_sign_in.COOKIE))
        user = accounts.user_for_session(conn, request.cookies.get(COOKIE)) if flow else None
    if flow is None:
        return _app_page(request, "expired", 400)
    if user is None:
        return RedirectResponse("/sign-in", status_code=303)
    return _app_page(request, "consent", 200, email=user["email"], account=user["id"], csrf=flow["csrf"])


@app.post(APP_CONSENT, include_in_schema=False)
def app_consent_choice(request: Request, action: str = Form(""), csrf: str = Form(""), account: str = Form("")):
    """The consent page's buttons. Only this browser's flow, with its form token, as the account the question named:
    approve mints the code and hands it to the app; cancel tells the app, with no code made."""
    token = request.cookies.get(app_sign_in.COOKIE)
    with connect() as conn:
        if action == "cancel":
            to = app_sign_in.cancel(conn, token, csrf)
        elif action == "approve":
            user = accounts.user_for_session(conn, request.cookies.get(COOKIE))
            if user is None or account != str(user["id"]):  # signed out, or in as someone else, since the question
                return RedirectResponse(APP_CONSENT, status_code=303)
            to = app_sign_in.approve(conn, token, csrf, user["id"])
        else:
            to = None
    if to is None:
        return _app_page(request, "expired", 400)
    telemetry.record("auth.app_" + ("approved" if action == "approve" else "cancelled"))
    response = Response(status_code=303, headers={"Location": to, "Cache-Control": "no-store"})
    response.delete_cookie(app_sign_in.COOKIE, path="/")
    return response


class AppLogin(BaseModel):
    code: str
    verifier: str


@app.post("/api/login/app")
def login_app(body: AppLogin, request: Request):
    """The Mac app trades the code from the consent page and its PKCE verifier for a session, the same as
    POST /api/login answers. The code is used up by the attempt, whatever its outcome."""
    with connect() as conn:
        user_id, outcome = app_sign_in.redeem(conn, body.code, body.verifier)
        if user_id is None:
            telemetry.record("auth.app_refused", level="warning", reason=outcome)
            raise HTTPException(401, APP_SIGN_IN_ENDED)
        return _signed_in(request, conn, user_id)


# Billing (Polar).

class BillingCheckout(BaseModel):
    plan: Literal["essential", "pro", "founding"]
    interval: Literal["month", "year"]
    # Which offer was clicked, for the funnel: the plan card, the meter, held documents, the chat, a near-cap nudge, the landing, or the weekly email.
    source: Literal["plan", "meter", "held", "chat", "nudge", "landing", "weekly_email"] = "plan"


class BillingSync(BaseModel):
    checkout_id: str | None = Field(default=None, max_length=128)


@app.post("/api/billing/checkout")
def billing_checkout(body: BillingCheckout, request: Request, conn=Depends(db)):
    user = request.state.user
    try:
        with connect_admin() as admin:
            url = billing.create_checkout(
                admin,
                team_id=user["team_id"],
                email=user["email"],
                name=user["name"] or user["team_name"],
                plan=body.plan,
                interval=body.interval,
                base_url=billing.public_base_url(request),
                lang=_lang(request),
                source=body.source,
            )
    except billing.BillingError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"url": url}


@app.post("/api/billing/portal")
def billing_portal(request: Request, conn=Depends(db)):
    user = request.state.user
    try:
        with connect_admin() as admin:
            url = billing.create_portal_session(
                admin,
                team_id=user["team_id"],
                base_url=billing.public_base_url(request),
            )
    except billing.BillingError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"url": url}


@app.post("/api/billing/sync")
def billing_sync(request: Request, body: BillingSync | None = None, conn=Depends(db)):
    user = request.state.user
    checkout_id = body.checkout_id.strip() if body and body.checkout_id else None
    try:
        with connect_admin() as admin:
            billing.sync_team_billing(admin, team_id=user["team_id"], checkout_id=checkout_id)
    except billing.BillingError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    fresh = accounts.session_user(conn, user["id"])
    return JSONResponse(_session(fresh), headers={"Cache-Control": "no-store"})


async def _read_body_capped(request: Request, limit: int, detail: str = "Payload is too large.") -> bytes:
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > limit:
            raise HTTPException(413, detail)
        buf.extend(chunk)
    return bytes(buf)


@app.post("/api/webhooks/polar", include_in_schema=False)
async def polar_webhook(request: Request):
    raw = await _read_body_capped(request, billing.MAX_WEBHOOK_BYTES, "Webhook payload is too large.")
    try:
        with connect_admin() as admin:
            result = billing.handle_webhook(admin, raw, dict(request.headers))
    except billing.BillingError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"received": True, **result}


def _run_resend_webhook(raw: bytes, headers: dict[str, str]) -> dict:
    with connect_admin() as admin:
        return mail_webhooks.handle_webhook(admin, raw, headers)


@app.post("/api/webhooks/resend", include_in_schema=False)
async def resend_webhook(request: Request):
    raw = await _read_body_capped(request, mail_webhooks.MAX_WEBHOOK_BYTES, "Webhook payload is too large.")
    try:
        result = await asyncio.to_thread(_run_resend_webhook, raw, dict(request.headers))
    except mail_webhooks.MailWebhookError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"received": True, **result}


# Documents.

@app.get("/api/archive")
def document_archive(request: Request, q: str = Query("", max_length=255), folder: str | None = None,
                     year: int | None = Query(None, ge=1, le=9999), month: int | None = Query(None, ge=1, le=12),
                     cursor: str | None = None, limit: int = Query(50, ge=1, le=100), conn=Depends(db)):
    try:
        result = archive.page(conn, q, folder, year, month, cursor, limit)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    queries.list_stages(result["documents"], request.state.user["is_admin"])
    return result


@app.get("/api/documents")
def documents(request: Request, kind: str | None = None, limit: int = Query(500, ge=1, le=500), conn=Depends(db)):
    docs = conn.execute(
        f"""select {archive.DOCUMENT_COLUMNS}
            from documents d {archive.MAIN_RECORD} {archive.OPEN_JOB}
            where case when %(kind)s::text is null then d.parent_id is null else d.kind = %(kind)s end
            order by d.id desc limit %(limit)s""",
        {"kind": kind, "limit": limit},
    ).fetchall()
    queries.list_stages(docs, request.state.user["is_admin"])
    kinds = [r["kind"] for r in conn.execute("select distinct kind from documents where kind is not null order by 1")]
    types = [r["type"] for r in conn.execute(
        f"select distinct m.type from documents d {archive.MAIN_RECORD} where m.type is not null order by 1")]
    counts = conn.execute("""select count(*) filter (where parent_id is null) as total,
                                    count(*) filter (where parent_id is null and status = 'done') as read,
                                    count(*) filter (where selected and status in ('queued', 'parsing')) as work,
                                    count(*) filter (where selected and status = 'ocr') as ocr,
                                    count(*) filter (where selected and status = 'extracting') as extracting
                             from (select parent_id, status, case when %(kind)s::text is null then parent_id is null
                                         else kind = %(kind)s end as selected from documents) d""", {"kind": kind}).fetchone()
    gpu = bool(reader_sessions()) or os.environ.get("GPU_AUTOSCALE", "").strip().lower() == "on"
    llm = llm_cfg.ready()
    # Scans wait for a GPU (unless LOCAL_OCR=on) and extraction waits for an LLM config, so otherwise they don't keep refreshing.
    busy = counts["work"] > 0 or (counts["ocr"] > 0 and gpu) or (counts["extracting"] > 0 and llm)
    return {"documents": docs, "kinds": kinds, "types": types, "kind": kind, "busy": busy,
            "total": counts["total"], "read": counts["read"], "waiting_for_gpu": counts["ocr"] > 0 and not gpu,
            "waiting_for_llm": counts["extracting"] > 0 and not llm}


@app.post("/api/documents")
def upload(files: list[UploadFile], conn=Depends(db)):
    added = []
    for f in files:
        filename = f.filename or "upload"
        try:
            doc_id, created = add_file(conn, f.file, filename)
        except UploadTooLargeError as exc:
            raise HTTPException(413, str(exc)) from exc
        held = conn.execute("select status = 'held' as h from documents where id = %s", [doc_id]).fetchone()["h"]
        added.append({"id": doc_id, "filename": filename, "created": created, "held": held})
        telemetry.record("document.uploaded", document_id=doc_id, filename=filename, bytes=f.size, created=created)
    return {"documents": added}


@app.post("/api/documents/{doc_id}/retry")
def retry(doc_id: int, conn=Depends(db)):
    """Try again: a failed document is read again from the start, as when the same file is dropped again."""
    with conn.transaction():
        row = conn.execute("update documents set status = 'queued', error = null where id = %s and status = 'failed' "
                           "returning id", [doc_id]).fetchone()
        if row is None:
            if get_document(conn, doc_id) is None:
                raise HTTPException(404)
            raise HTTPException(409, "This document did not fail: there is nothing to try again.")
        enqueue(conn, doc_id, "parse")
    telemetry.record("document.requeued", document_id=doc_id)
    return {"id": doc_id, "status": "queued"}


@app.delete("/api/documents/{doc_id}")
def delete(doc_id: int, conn=Depends(db)):
    """Deletes the document, the files found inside it and everything memory built from them, for good."""
    result = delete_document(conn, doc_id)  # through the row rule: another team's document is not found
    if result is None:
        raise HTTPException(404)
    telemetry.record("document.deleted", document_id=doc_id, documents=result["documents"])
    return {"status": "deleted"} | result


@app.get("/api/documents/{doc_id}")
def document(request: Request, doc_id: int, lang: str | None = None, conn=Depends(db)):
    found = queries.document(conn, doc_id, lang, is_admin=request.state.user["is_admin"])
    if found is None:
        raise HTTPException(404)
    return found

@app.get("/api/files/{doc_id}")
def original(doc_id: int, conn=Depends(db)):
    doc = get_document(conn, doc_id)  # through the row rule: another team's document is not found
    if doc is None:
        raise HTTPException(404)
    path = file_path(doc["sha256"])
    if not path.is_file():
        raise HTTPException(404)
    mime = doc["mime"] or "application/octet-stream"
    inline = mime in INLINE
    return FileResponse(
        path,
        media_type=mime if inline else "application/octet-stream",
        filename=doc["filename"].translate({ord(c): None for c in '"\r\n'}),
        content_disposition_type="inline" if inline else "attachment",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "X-Frame-Options": "SAMEORIGIN" if inline else "DENY",
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'none'; form-action 'none'; frame-ancestors 'self'"
                if inline else "default-src 'none'; sandbox; frame-ancestors 'none'"
            ),
        },
    )


# Who I am.

def _identity(conn) -> dict:
    entities = [{"id": e["id"], "kind": e["kind"], "name": e["name"], "aliases": e["aliases"], "owned_by": e["owned_by"],
                 # one "key: value" per line, as PUT takes them back
                 "identifiers": "\n".join(f"{form_key}: {v}" for form_key, key in FORM_KEYS.items()
                                          if key in e["identifiers"]
                                          for v in ([e["identifiers"][key]] if isinstance(e["identifiers"][key], str)
                                                    else e["identifiers"][key]))}
                for e in load_me(conn)]
    return {"entities": entities, "keys": list(FORM_KEYS)}


class Me(BaseModel):
    kind: str = "company"
    name: str
    aliases: list[str] = []
    identifiers: str = ""   # one per line, "key: value"; emails, IBANs, VAT numbers, phones and domains need no key
    owned_by: str | None = None


class Identity(BaseModel):
    entities: list[Me]


@app.get("/api/identity")
def identity(conn=Depends(db)):
    return _identity(conn)


@app.put("/api/identity")
def save_identity(body: Identity, request: Request, conn=Depends(db)):
    """Takes the whole list: an entry left out (or with an empty name) is removed."""
    entities, errors = [], []
    for e in body.entities:
        if not e.name.strip():
            continue
        parsed, line_errors = parse_identifiers(e.identifiers)
        errors.extend(f"{e.name.strip()}: {err}" for err in line_errors)
        entities.append({"kind": e.kind.strip().lower() or "company", "name": e.name,
                         "aliases": [a for a in e.aliases if a.strip()], "identifiers": parsed,
                         "owned_by": e.owned_by or ""})
    if errors:
        telemetry.record("identity.validation_error", level="warning", error_count=len(errors))
        return JSONResponse({"detail": "Some identifier lines could not be read. Nothing was saved.", "errors": errors},
                            status_code=422)
    with conn.transaction():  # all or nothing, and never while the extract worker is resolving a document
        conn.execute("select pg_advisory_xact_lock(%s, current_team()::int)", [LOCK])
        save_me(conn, entities)
        resolve_all(conn)  # what was read from the documents is re-read against the new profile, with no model call
        conflicts = conflict_count(conn)
    accounts.first_visit_done(conn, request.state.user["id"])
    telemetry.record("identity.saved", level="warning" if conflicts else "info",
                     entity_count=len(entities), conflicts=conflicts)
    return _identity(conn) | {"conflicts": conflicts}


# Companies and people.

@app.get("/api/overview")
def overview(lang: str | None = None, conn=Depends(db)):
    """What the documents add up to, for Home: the invoices you sent in the last 12 months and how much of them was
    paid, the ones still waiting, the dates that come next, and suggested payment matches to check."""
    today = date.today()
    return {**queries.overview(conn, lang, today), "missing": missing.find_missing(conn, today),
            "changes_waiting": len(_email_proposals(conn)),
            "suggested_matches": home_suggested_matches(conn, lang=lang or "en")}


class DismissMissing(BaseModel):
    series: dict
    months: list[str]


class EndedMissing(BaseModel):
    series: dict


class ComingDone(BaseModel):
    fact_key: str = Field(..., min_length=1, max_length=200)


@app.post("/api/missing/dismiss")
def missing_dismiss(body: DismissMissing, request: Request, conn=Depends(db)):
    try:
        weekly_actions.dismiss_gap(conn, request.state.user["id"], body.series, body.months)
    except LookupError as exc:
        raise HTTPException(404, "Series not found.") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    telemetry.record("weekly.action", do="dismiss")
    return {"ok": True}


@app.post("/api/missing/ended")
def missing_ended(body: EndedMissing, request: Request, conn=Depends(db)):
    try:
        weekly_actions.end_relationship(conn, body.series, date.today())
    except LookupError as exc:
        raise HTTPException(404, "Series not found.") from exc
    except (CorrectionError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    telemetry.record("weekly.action", do="ended")
    return {"ok": True}


@app.post("/api/coming/done")
def coming_done(body: ComingDone, request: Request, conn=Depends(db)):
    try:
        weekly_actions.mark_done(conn, request.state.user["id"], body.fact_key)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    telemetry.record("weekly.action", do="done")
    return {"ok": True}


@app.get("/api/w/{token}")
def weekly_action_describe(token: str):
    """Describes an email action token without acting (mail filters open GET links)."""
    with connect_admin() as admin:
        info = weekly_actions.describe(admin, token)
    if info is None:
        raise HTTPException(404, "This link no longer works.")
    return JSONResponse(info, headers={"Cache-Control": "no-store"})


@app.post("/api/w/{token}")
def weekly_action_perform(token: str):
    """Executes an email action token once. Also accepts RFC 8058 List-Unsubscribe=One-Click form POSTs."""
    try:
        result = weekly_actions.perform(token, date.today())
    except LookupError as exc:
        raise HTTPException(404, "This link no longer works.") from exc
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@app.get("/api/entities")
def entities_list(kind: str | None = None, conn=Depends(db)):
    return queries.entities(conn, kind)


@app.get("/api/entities/{entity_id}")
def entity(entity_id: int, lang: str | None = None, conn=Depends(db)):
    found = queries.entity(conn, entity_id, lang)
    if found is None:
        raise HTTPException(404)
    return found


class PaymentConfirmation(BaseModel):
    bank_line_id: int = Field(gt=0)
    amount: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2, allow_inf_nan=False)
    settle_balance: bool = False


class DismissPaymentSuggestion(BaseModel):
    key: str = Field(..., min_length=5, max_length=200)


def _payment_result(operation, *args):
    try:
        return operation(*args)
    except PaymentError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@app.post("/api/payments/suggestions/dismiss")
def payment_suggestion_dismiss(body: DismissPaymentSuggestion, request: Request, conn=Depends(db)):
    _payment_result(dismiss_payment_suggestion, conn, request.state.user["id"], body.key)
    telemetry.record("payment_suggestion.dismissed")
    return {"ok": True}


@app.get("/api/records/{invoice_id}/payments")
def invoice_payment_detail(invoice_id: int, conn=Depends(db)):
    return _payment_result(payment_detail, conn, invoice_id)


@app.get("/api/records/{invoice_id}/payment-candidates")
def invoice_payment_candidates(invoice_id: int, q: str = Query("", max_length=250),
                               offset: int = Query(0, ge=0), conn=Depends(db)):
    return _payment_result(payment_candidates, conn, invoice_id, q, offset)


@app.post("/api/records/{invoice_id}/payments")
def add_invoice_payment(invoice_id: int, body: PaymentConfirmation, conn=Depends(db)):
    return _payment_result(confirm_payment, conn, invoice_id, body.bank_line_id, body.amount, body.settle_balance)


@app.delete("/api/records/{invoice_id}/payments/{confirmation_id}")
def remove_invoice_payment(invoice_id: int, confirmation_id: int, conn=Depends(db)):
    return _payment_result(undo_payment, conn, invoice_id, confirmation_id)


@app.delete("/api/entities/{entity_id}")
def delete_entity(entity_id: int, conn=Depends(db)):
    """Removes a company or person that is not one of yours, and keeps it removed when documents are read again.
    Its documents and records stay. The answer's correction_id undoes it (POST /api/corrections/{id}/undo)."""
    try:
        result = remove_entity(conn, entity_id)
    except NotFoundError as e:
        raise HTTPException(404, str(e)) from e
    except CorrectionError as e:
        raise HTTPException(409, str(e)) from e
    telemetry.record("entity.removed", entity_id=entity_id, correction_id=result["correction_id"],
                     kind=result["entity"]["kind"])
    return result


def _gpu_view(s: Session) -> dict:
    data = asdict(s)
    for secret_key in ("ssh_host", "ssh_user", "ssh_port"):
        data.pop(secret_key, None)
    return data


def _gpu_headers(nonce: str) -> dict[str, str]:
    return {
        "Cache-Control": "private, no-store",
        "X-Robots-Tag": "noindex, nofollow",
        "Content-Security-Policy": (
            f"default-src 'self'; script-src 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        ),
    }


@app.get("/gpu", dependencies=[Depends(owner)])
def gpu_page(request: Request, box: str | None = None):
    """Every rental as a card, or one box in full (`?box=` is gpu.json, `?box=<name>` a named rental)."""
    sessions = all_sessions()
    nonce = secrets.token_urlsafe(16)
    headers = _gpu_headers(nonce)
    if box is None:
        return templates.TemplateResponse(
            request, "gpus.html",
            {"boxes": {n: _gpu_view(s) for n, s in sessions.items()}, "csp_nonce": nonce},
            headers=headers,
        )
    if box not in sessions:
        return RedirectResponse("/gpu", status_code=303)  # returned meanwhile: back to the overview
    return templates.TemplateResponse(
        request, "gpu.html",
        {"session": _gpu_view(sessions[box]), "box": box, "csp_nonce": nonce},
        headers=headers,
    )


async def run_lines(cmd: list[str], stdin: Path) -> AsyncIterator[tuple[str, str]]:
    """The command's output as ("data", line) for each line, then ("down", why it stopped)."""
    with open(stdin, "rb") as f:
        proc = await asyncio.create_subprocess_exec(*cmd, stdin=f, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
    try:
        async for line in proc.stdout:
            if line.strip():
                yield "data", line.decode(errors="replace").strip()
        errors = [l for l in (await proc.stderr.read()).decode(errors="replace").splitlines() if l.strip()]
        await proc.wait()
        yield "down", errors[-1] if errors else "ssh exited"
    finally:
        if proc.returncode is None:  # the browser went away mid-stream: don't leave ssh running
            proc.kill()
            await proc.wait()


async def sse(cmd: list[str], stdin: Path) -> AsyncIterator[str]:
    """One box: each line becomes a server-sent event; the exit becomes a `down` event with the reason."""
    yield "retry: 5000\n\n"  # EventSource reconnects by itself, e.g. while SSH isn't up yet
    async with aclosing(run_lines(cmd, stdin)) as lines:
        async for kind, text in lines:
            yield f"data: {text}\n\n" if kind == "data" else f"event: down\ndata: {text}\n\n"


WAITING = "waiting for the instance to start"


def _box_event(name: str, kind: str, text: str) -> str | None:
    if kind == "down":
        return f"event: down\ndata: {json.dumps({'box': name, 'reason': text})}\n\n"
    try:
        return f"data: {json.dumps({'box': name, 'sample': json.loads(text)})}\n\n"
    except ValueError:
        return None  # not a sample: skipped rather than passed on


async def _pump(name: str, s: Session, out: asyncio.Queue) -> None:
    """One box's events into the shared queue; reconnects 5 s after a drop, like EventSource would."""
    while True:
        try:
            if s.ssh_host is None:
                await out.put(_box_event(name, "down", WAITING))
            else:
                async with aclosing(run_lines(stub_command(s), STUB)) as lines:
                    async for kind, text in lines:
                        if event := _box_event(name, kind, text):
                            await out.put(event)
        except Exception as e:  # e.g. an engine this version doesn't know: say so, instead of a card stuck connecting
            await out.put(_box_event(name, "down", f"monitor failed: {e!r}"))
        await asyncio.sleep(5)


async def all_boxes(every: float = 5) -> AsyncIterator[str]:
    """Every rental over one stream: browsers allow only 6 open streams per site, and benchmarks rent more.
    The records are re-read every `every` s, so boxes rented or returned meanwhile start or stop on their own."""
    loop, out, pumps, shown = asyncio.get_running_loop(), asyncio.Queue(), {}, None
    try:
        yield "retry: 5000\n\n"
        while True:
            sessions = all_sessions()
            for name in pumps.keys() - sessions.keys():
                pumps.pop(name)[1].cancel()
            for name, s in sessions.items():
                key = (s.instance_id, s.ssh_host, s.ssh_port)
                if name not in pumps or pumps[name][0] != key:  # new, or SSH just came up, or a new rental
                    if name in pumps:
                        pumps[name][1].cancel()
                    pumps[name] = (key, asyncio.create_task(_pump(name, s, out)))
            ids = {name: s.instance_id for name, s in sessions.items()}  # a re-rental under the same name counts
            if ids != shown:
                shown = ids
                yield f"event: boxes\ndata: {json.dumps(ids)}\n\n"
            deadline = loop.time() + every
            while (left := deadline - loop.time()) > 0:
                try:
                    event = await asyncio.wait_for(out.get(), left)
                except TimeoutError:
                    break
                yield event
    finally:
        for _, task in pumps.values():  # each pump's cancellation kills its ssh
            task.cancel()


@app.get("/gpu/stream", dependencies=[Depends(owner)])
def gpu_stream(box: str | None = None):
    sessions = all_sessions()
    events = {"media_type": "text/event-stream", "headers": {"Cache-Control": "no-cache"}}
    if box is None:
        return StreamingResponse(all_boxes(), **events) if sessions else Response(status_code=204)
    s = sessions.get(box)
    if s is None:
        return Response(status_code=204)  # EventSource stops retrying on 204
    if s.ssh_host is None:
        return Response(f"retry: 5000\n\nevent: down\ndata: {WAITING}\n\n", media_type="text/event-stream")
    return StreamingResponse(sse(stub_command(s), STUB), **events)


HISTORY_CHARS = 8000
CHAT_FAILED = "Something went wrong while answering. Please try again."
QUESTIONS_USED_UP = "Your questions are used up for now."


class ChatRequest(BaseModel):
    question: str
    model: str = DEFAULT_MODEL
    history: list = []
    conversation_id: UUID | None = None

    @field_validator("question")
    @classmethod
    def _question(cls, v: str) -> str:
        v = v.strip()
        # Room for a pasted brief or page of text; the web ask box stops at the same length (QUESTION_MAX).
        if not 1 <= len(v) <= 20000:
            raise ValueError("a question is 1 to 20,000 characters")
        return v

    @field_validator("model")
    @classmethod
    def _model(cls, v: str) -> str:
        override = llm_cfg.chat_model_override()
        if override and v == override:
            return v
        # The built-in ids are OpenRouter ids: another endpoint only serves the CHAT_MODEL it names.
        builtin = list(MODELS) if llm_cfg.is_openrouter() or not override else []
        if v not in builtin:
            allowed = ([override] if override else []) + builtin
            raise ValueError(f"model is one of {', '.join(allowed)}")
        return v


def _turns(history: list) -> list[dict]:
    """Only well-formed question/answer pairs from the page reach the model, as the user's and its own words."""
    turns = [{"question": t["question"][:HISTORY_CHARS], "answer": t["answer"][:HISTORY_CHARS]} for t in history
             if isinstance(t, dict) and isinstance(t.get("question"), str) and isinstance(t.get("answer"), str)]
    return turns[-HISTORY_TURNS:]


_OWNERS_ONLY = ("result", "cost", "tokens")  # a tool's raw output, and what the answer cost


def _for_the_screen(conn, event: dict, *, admin: bool) -> dict:
    """An agent event as the screen gets it: which document each citation and each `open` step is in, the cited
    documents' file names, and for a guest nothing raw (a tool's output, a database or provider error) and no price."""
    kind = event.get("type")
    if kind == "answer":
        # Both through the team's row rules: an id from another team gets no document and no name.
        cited = event.get("cited_elements") or []
        rows = conn.execute("select id, document_id from elements where id = any(%s)", [cited]).fetchall() if cited else []
        ids = sorted({r["document_id"] for r in rows} | set(event.get("cited_documents") or []))
        names = conn.execute("select id, filename from documents where id = any(%s)", [ids]).fetchall() if ids else []
        event = event | {"element_documents": {str(r["id"]): r["document_id"] for r in rows},
                         "document_names": {str(r["id"]): r["filename"] for r in names}}
    elif kind == "step" and event.get("tool") == "open" and isinstance(event.get("args", {}).get("element_id"), int):
        doc = conn.execute("""select d.id, d.filename from elements e join documents d on d.id = e.document_id
                              where e.id = %s""", [event["args"]["element_id"]]).fetchone()
        event = event | {"document": doc}
    if admin:
        return event
    if kind == "error":
        print(f"chat: {event.get('ending') or 'error'}", flush=True)  # the raw text stays in the owner's telemetry
        event = event | {"text": CHAT_FAILED}
    elif kind == "answer" and event.get("blank"):
        print(f"chat: {event.get('ending') or 'blank'}", flush=True)
        event = event | {"text": CHAT_FAILED, "html": CHAT_FAILED}
    return {k: v for k, v in event.items() if k not in _OWNERS_ONLY}


@app.post("/api/chat")
def chat(req: ChatRequest, request: Request, conn=Depends(db)):
    history = _turns(req.history)
    allow_corrections = corrections_enabled()
    user = request.state.user
    if not usage.ask(conn, user["team_id"]):
        raise HTTPException(402, QUESTIONS_USED_UP)
    if req.conversation_id is not None:
        request.state.conversation_id = str(req.conversation_id)
    telemetry.record("chat.started", question=req.question, model=req.model, history=history,
                     corrections_enabled=allow_corrections)

    lang, base_url = _lang(request), billing.public_base_url(request)

    async def events() -> AsyncIterator[str]:
        terminal = False
        # Its own connection, inside the same team: the request's one closes before the stream ends.
        with connect(team=user["team_id"]) as own:
            make_xlsx = (exports.tool_spec(), lambda args: exports.run_tool(
                own, args, team_id=user["team_id"], user_id=user["id"], lang=lang, base_url=base_url))
            show_chart = charts.make_tool(user["team_id"])
            make_zip = (exports.zip_tool_spec(), lambda args: exports.run_zip_tool(
                own, args, team_id=user["team_id"], user_id=user["id"]))
            tools = {exports.TOOL_NAME: make_xlsx, exports.ZIP_TOOL_NAME: make_zip, charts.TOOL_NAME: show_chart}
            if xlsx_sandbox.enabled():  # custom files only where the sandbox container runs (XLSX_SANDBOX=on)
                tools[exports.CUSTOM_TOOL_NAME] = (exports.custom_tool_spec(), lambda args: exports.run_custom_tool(
                    own, args, team_id=user["team_id"], user_id=user["id"], lang=lang, base_url=base_url))
            async with aclosing(answer(req.question, model=req.model, history=history, conn=own,
                                       allow_corrections=allow_corrections, extra_tools=tools)) as stream:
                async for event in stream:
                    kind = event["type"]
                    terminal |= kind in ("answer", "error")
                    warning = event.get("failed") or event.get("cut") or event.get("blank")
                    level = "error" if kind == "error" else "warning" if warning else "info"
                    await telemetry.record_async(f"chat.{kind}", level=level,
                                     **{key: value for key, value in event.items() if key not in ("type", "html")})
                    shown = _for_the_screen(own, event, admin=user["is_admin"])
                    yield json.dumps(shown, ensure_ascii=False, allow_nan=False) + "\n"
        if not terminal:
            await telemetry.record_async("chat.incomplete", level="error", reason="Stream ended before an answer or error")

    return StreamingResponse(events(), media_type="application/x-ndjson")


# Files the chat made (classeur/exports.py).

@app.get("/api/exports")
def list_exports(request: Request, conn=Depends(db)):
    return {"files": exports.list_files(conn), "left": exports.files_left(conn, request.state.user["team_id"])}


_EXPORT_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"}


def _download_name(name: str) -> str:
    return name.translate({ord(c): None for c in '"\r\n'})


@app.get("/api/exports/{export_id}")
def download_export(export_id: str, conn=Depends(db)):
    """The file, through the team's row rule: another team's, an expired or a removed one are all 404."""
    row = exports.get_file(conn, export_id)
    if row is None:
        raise HTTPException(404, "This file is no longer available. Ask the chat to make it again.")
    telemetry.record("export.downloaded", kind=row["kind"])
    return FileResponse(exports.export_path(row["id"]), media_type=exports.ZIP if row["kind"] == "zip" else exports.XLSX,
                        filename=_download_name(row["filename"]), content_disposition_type="attachment",
                        headers=_EXPORT_HEADERS)


@app.get("/api/exports/{export_id}/documents.zip")
def download_export_documents(export_id: str, background_tasks: BackgroundTasks, conn=Depends(db)):
    """The documents the file read, numbered as its File # column, each read again through the team's row rule."""
    row = exports.get_file(conn, export_id)
    if row is None:
        raise HTTPException(404, "This file is no longer available. Ask the chat to make it again.")
    exports.exports_dir().mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=exports.exports_dir(), suffix=".zip.part")
    os.close(fd)
    tmp = Path(name)
    try:
        exports.documents_zip(conn, row, tmp)
    except exports.ExportError as exc:
        tmp.unlink(missing_ok=True)
        raise HTTPException(413, str(exc)) from exc
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    background_tasks.add_task(tmp.unlink, missing_ok=True)
    telemetry.record("export.documents_downloaded", kind=row["kind"], documents=len(row["sources"]))
    return FileResponse(tmp, media_type="application/zip",
                        filename=_download_name(row["filename"].removesuffix(".xlsx") + " - documents.zip"),
                        content_disposition_type="attachment", headers=_EXPORT_HEADERS)


# Corrections.

def _email_proposals(conn) -> list[dict]:
    """Pending correction proposals created from unverified weekly email replies for this team."""
    rows = conn.execute(
        """select cp.id, cp.kind, cp.card
           from correction_proposals cp
           where cp.status = 'pending'
             and cp.id in (
                 select (elem)::bigint
                 from weekly_replies wr,
                      jsonb_array_elements_text(coalesce(wr.result->'waiting', '[]'::jsonb)) as elem
                 where wr.status = 'done'
             )
           order by cp.created_at desc, cp.id desc"""
    ).fetchall()
    return [{"id": r["id"], "kind": r["kind"], "status": "pending", **(r["card"] or {})} for r in rows]


@app.get("/api/corrections")
def corrections(conn=Depends(db)):
    conflicts, entries = list_corrections(conn)
    return {"conflicts": conflicts, "entries": entries, "from_email": _email_proposals(conn)}


def _corrected(change, conn, target_id: int) -> dict:
    try:
        return change(conn, target_id)
    except NotFoundError as e:  # also another team's proposal or correction: the row rule hides it
        raise HTTPException(404, str(e)) from e
    except ConflictError as e:
        raise HTTPException(409, str(e)) from e


@app.post("/api/corrections/proposals/{proposal_id}/apply")
def apply_correction_proposal(proposal_id: int, conn=Depends(db)):
    result = _corrected(apply_proposal, conn, proposal_id)
    telemetry.record("correction.applied", **result)
    return result


@app.post("/api/corrections/proposals/{proposal_id}/dismiss")
def dismiss_correction_proposal(proposal_id: int, conn=Depends(db)):
    result = _corrected(dismiss_proposal, conn, proposal_id)
    telemetry.record("correction.dismissed", **result)
    return result


@app.post("/api/corrections/{correction_id}/undo")
def undo_correction_route(correction_id: int, conn=Depends(db)):
    result = _corrected(undo_correction, conn, correction_id)
    telemetry.record("correction.undone", level="warning" if result["conflicts"] else "info", **result)
    return result


# OAuth authorization server for MCP (classeur/oauth.py). Off unless MCP_ENABLED.

def _oauth_on() -> None:
    if not oauth.enabled():
        raise HTTPException(404)


def _oauth_error(e: oauth.OAuthError) -> JSONResponse:
    return JSONResponse({"error": e.error, "error_description": e.description}, status_code=e.status)


@app.get("/.well-known/oauth-protected-resource", include_in_schema=False)
@app.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
def oauth_protected_resource():
    _oauth_on()
    return {"resource": oauth.resource(), "authorization_servers": [oauth.issuer()],
            "scopes_supported": ["mcp:read", "mcp:write"], "bearer_methods_supported": ["header"]}


@app.get("/.well-known/oauth-authorization-server", include_in_schema=False)
def oauth_server_metadata():
    _oauth_on()
    base = oauth.issuer()
    return {"issuer": base, "authorization_endpoint": f"{base}/oauth/authorize", "token_endpoint": f"{base}/oauth/token",
            "revocation_endpoint": f"{base}/oauth/revoke", "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["mcp:read", "mcp:write"], "client_id_metadata_document_supported": True}


@app.post("/oauth/register", include_in_schema=False)
async def oauth_register(request: Request):
    _oauth_on()
    try:
        metadata = await request.json()
    except ValueError:
        metadata = None
    if not isinstance(metadata, dict):
        return _oauth_error(oauth.OAuthError("invalid_client_metadata", "The body must be a JSON object."))
    ip = request.client.host if request.client else ""

    def run():
        with connect() as conn:
            return oauth.register_client(conn, metadata, ip=ip)
    try:
        client = await asyncio.to_thread(run)
    except oauth.OAuthError as e:
        return _oauth_error(e)
    return JSONResponse(client, status_code=201)


@app.post("/oauth/token", include_in_schema=False)
async def oauth_token(request: Request):
    _oauth_on()
    form = dict(await request.form())

    def run():
        with connect() as conn:
            return oauth.token(conn, form)
    try:
        return await asyncio.to_thread(run)
    except oauth.OAuthError as e:
        return _oauth_error(e)


@app.post("/oauth/revoke", include_in_schema=False)
async def oauth_revoke(request: Request):
    _oauth_on()
    token = (await request.form()).get("token")
    if not isinstance(token, str) or not token:
        return _oauth_error(oauth.OAuthError("invalid_request", "The token field is required."))

    def run():
        with connect() as conn:
            oauth.revoke(conn, token)
    await asyncio.to_thread(run)
    await telemetry.record_async("mcp.oauth_revoked", via="revoke_endpoint")
    return Response(status_code=200)


@app.get("/oauth/authorize", include_in_schema=False)
def oauth_authorize(request: Request):
    """Where an app sends the browser. Its request is checked and kept, then the browser comes back with ?req= alone,
    so the app's parameters never ride through sign-in. Signed in, ?req= is the app's consent card; signed out, it is
    remembered in oauth_next while the person signs in."""
    _oauth_on()
    req = request.query_params.get("req")
    if req is None:
        if not oauth.authorize_allowed(request.client.host if request.client else ""):
            return PlainTextResponse("Too many authorization requests from this address. Try again in a few minutes.",
                                     status_code=429)
        try:
            with connect() as conn:
                req = oauth.start_request(conn, request.query_params)
        except oauth.OAuthError as e:  # never redirected: see oauth.start_request
            return PlainTextResponse(e.description, status_code=e.status)
        return RedirectResponse(f"/oauth/authorize?req={req}", status_code=303)
    with connect() as conn:
        signed_in = accounts.user_for_session(conn, request.cookies.get(COOKIE)) is not None
    if signed_in:
        return _app_shell(request, "oauth/authorize")
    response = RedirectResponse("/sign-in", status_code=303)
    response.set_cookie(OAUTH_NEXT, req, max_age=oauth.REQUEST_SECONDS, path="/", httponly=True, samesite="lax",
                        secure=request.url.hostname not in LOCAL_HOSTS)
    return response


# The consent card (web/src) and the connected apps on the account page. Signed in first, then 404 while MCP is off.

REQUEST_ENDED = "This authorization request has expired. Start again from your AI app."
REFUSALS = {"team": "This workspace cannot connect AI apps yet.",
            "apps": "You have reached your plan's number of connected apps. Revoke one on your account page or upgrade."}


class WriteAccess(BaseModel):
    write: bool


def _pending(conn, req: str) -> dict:
    """The live request as its consent card shows it. 404 while MCP is off, or once the request has ended."""
    _oauth_on()
    if (card := oauth.pending(conn, req)) is None:
        raise HTTPException(404, REQUEST_ENDED)
    return card


def _refused(conn, team_id: int, card: dict) -> str | None:
    if not oauth.team_allowed(team_id):
        return "team"
    if not oauth.app_room(conn, team_id, card["client_id"], name=card["client_name"], host=card["client_host"]):
        return "apps"
    return None


@app.get("/api/oauth/requests/{req}")
def oauth_request(req: str, request: Request, conn=Depends(db)):
    user = request.state.user
    card = _pending(conn, req)
    return {"client_name": card["client_name"], "client_host": card["client_host"], "email": user["email"],
            "write_offered": card["write_offered"], "refused": _refused(conn, user["team_id"], card)}


@app.post("/api/oauth/requests/{req}/approve")
def oauth_approve(req: str, body: WriteAccess, request: Request, conn=Depends(db)):
    user = request.state.user
    card = _pending(conn, req)
    if refused := _refused(conn, user["team_id"], card):
        if refused == "apps":
            telemetry.record("mcp.limit_reached", kind="connected_apps", plan=billing.team_plan(conn, user["team_id"]))
        raise HTTPException(403, REFUSALS[refused])
    try:
        redirect = oauth.approve(conn, req, user_id=user["id"], team_id=user["team_id"], write=body.write)
    except oauth.OAuthError as e:  # approved/denied in another tab, or raced past connected-app cap
        if e.status == 403:
            telemetry.record("mcp.limit_reached", kind="connected_apps", plan=billing.team_plan(conn, user["team_id"]))
            raise HTTPException(403, REFUSALS["apps"]) from e
        raise HTTPException(404, REQUEST_ENDED) from e
    telemetry.record("mcp.oauth_authorized", client_host=card["client_host"], write=body.write and card["write_offered"])
    return {"redirect": redirect}


@app.post("/api/oauth/requests/{req}/deny")
def oauth_deny(req: str, conn=Depends(db)):
    card = _pending(conn, req)
    try:
        redirect = oauth.deny(conn, req)
    except oauth.OAuthError as e:
        raise HTTPException(404, REQUEST_ENDED) from e
    telemetry.record("mcp.oauth_denied", client_host=card["client_host"])
    return {"redirect": redirect}


@app.get("/api/oauth/grants")
def oauth_grants(request: Request, conn=Depends(db)):
    _oauth_on()
    return {"grants": oauth.team_grants(conn, request.state.user["team_id"])}


@app.patch("/api/oauth/grants/{grant_id}")
def oauth_grant_write(grant_id: int, body: WriteAccess, request: Request, conn=Depends(db)):
    """Turns write off. Turning it on needs the app to ask again (oauth.set_write), so that is a 409 here."""
    _oauth_on()
    team_id = request.state.user["team_id"]
    grant = next((g for g in oauth.team_grants(conn, team_id) if g["id"] == grant_id), None)
    if grant is None:
        raise HTTPException(404)
    if body.write and "mcp:write" not in grant["scopes"]:
        raise HTTPException(409, "Write access needs a new authorization from the app.")
    if not oauth.set_write(conn, team_id, grant_id, body.write):
        raise HTTPException(404)  # revoked a moment ago
    if not body.write:
        grant["scopes"] = [s for s in grant["scopes"] if s != "mcp:write"]
    return grant


@app.delete("/api/oauth/grants/{grant_id}")
def oauth_grant_revoke(grant_id: int, request: Request, conn=Depends(db)):
    _oauth_on()
    if not oauth.revoke_grant(conn, request.state.user["team_id"], grant_id):
        raise HTTPException(404)
    telemetry.record("mcp.oauth_revoked", via="me", grant_id=grant_id)
    return {"status": "revoked"}


# The MCP endpoint (classeur/mcp_server.py): its guard answers 404 while MCP is off.
app.add_route("/mcp", mcp_server.Guard(), methods=["GET", "POST", "DELETE"])


# The React app (web/, built into web/dist).

def web_dist() -> Path:
    return Path(os.environ.get("WEB_DIST") or Path(__file__).parent.parent / "web" / "dist")


def web_build() -> str | None:
    """Names the web app being served. index.html names the hashed bundles, so a deploy that changes the app changes
    this, and one that changes only the server does not."""
    try:
        index = web_dist() / "index.html"
        stat = index.stat()
        return _file_hash(index, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


@lru_cache(maxsize=1)
def _file_hash(path: Path, mtime_ns: int, size: int) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


_TELEMETRY_JS = Path(__file__).with_name("templates") / "telemetry_browser.js"
# Matches every executable <script> tag while leaving <script type="application/ld+json"> untouched.
_EXEC_SCRIPT = re.compile(r"<script(?![^>]*\btype=[\"']application/ld\+json[\"'])(?=[\s>])", re.I)


def _telemetry_version() -> str:
    stat = _TELEMETRY_JS.stat()
    return _file_hash(_TELEMETRY_JS, stat.st_mtime_ns, stat.st_size)


@app.get("/telemetry-browser.js", include_in_schema=False)
def browser_reporter(v: str | None = None):
    cache = "public, max-age=31536000, immutable" if v and v == _telemetry_version() else "public, max-age=86400"
    return FileResponse(_TELEMETRY_JS, media_type="text/javascript",
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": cache})


_CRAWLER_MEDIA = {
    "robots.txt": "text/plain; charset=utf-8",
    "llms.txt": "text/plain; charset=utf-8",
    "sitemap.xml": "application/xml; charset=utf-8",
}
_LANG_COOKIE = "papertight_lang"  # set by the app when someone picks EN or FR (web/src/lib/lang.ts)


def _lang(request: Request) -> str:
    """The visitor's language: a shared ?lang= link, then their last choice, then the first language their browser
    asks for. English unless one of them says French."""
    for chosen in (request.query_params.get("lang"), request.cookies.get(_LANG_COOKIE)):
        if chosen in ("en", "fr"):
            return chosen
    first = (request.headers.get("accept-language") or "").split(",", 1)[0].split(";", 1)[0].strip().lower()
    return "fr" if first.startswith("fr") else "en"


NOT_BUILT = "papertight's web app is not built yet: run `npm run build` in web/."


def noindex_site() -> bool:
    return os.environ.get("NOINDEX", "").strip().lower() in ("1", "true", "on", "yes")


def _html_csp(nonce: str) -> str:
    return (
        f"default-src 'self'; "
        f"script-src 'nonce-{nonce}' 'strict-dynamic' 'self'; "
        f"style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data:; "
        f"font-src 'self'; "
        f"connect-src 'self'; "
        f"frame-src 'self'; "
        f"object-src 'none'; "
        f"base-uri 'none'; "
        f"frame-ancestors 'none'; "
        f"form-action 'self'; "
        f"require-trusted-types-for 'script'"
    )


def _html_response(html: str, *, noindex: bool = False) -> HTMLResponse:
    noindex = noindex or noindex_site()
    if noindex:
        html = re.sub(r'(<meta name="robots" content=")[^"]*', r"\g<1>noindex, nofollow", html)
    if telemetry.enabled():
        html = html.replace("<head>", f'<head><script defer src="/telemetry-browser.js?v={_telemetry_version()}"></script>', 1)
    nonce = secrets.token_urlsafe(16)
    html = _EXEC_SCRIPT.sub(rf'\g<0> nonce="{nonce}"', html)
    # no-cache so a new build is picked up; Vary because the same address answers in English or French.
    headers = {
        "Cache-Control": "no-cache",
        "Vary": "Accept-Language, Cookie",
        "Content-Security-Policy": _html_csp(nonce),
    }
    if noindex:
        headers["X-Robots-Tag"] = "noindex, nofollow"
    return HTMLResponse(html, headers=headers)


def _prerendered(file: Path, lang: str) -> Path:
    """The French copy of a prerendered page (landing.fr.html, invoices/index.fr.html) when there is one."""
    french = file.with_suffix(".fr.html")
    return french if lang == "fr" and french.is_file() else file


# ponytail: a word list, not a bot database; a crawler that hides its name counts as a visitor.
_BOT = re.compile(r"bot|crawl|spider|slurp|preview|facebookexternalhit|headless|curl|wget|python|go-http|httpx", re.I)


def _viewed(request: Request, page: str, lang: str) -> None:
    """One visit to a public page: which page, in which language, sent by which site or campaign (the link's five utm_
    fields), and whether a robot asked. Neither the address nor the browser's full name is kept."""
    try:
        referrer = urlsplit(request.headers.get("referer") or "").hostname
    except ValueError:
        referrer = None
    telemetry.record("page.viewed", page=page, lang=lang,
                     referrer=None if referrer in (None, request.url.hostname) else referrer[:100],
                     **{key: (request.query_params.get(key) or "")[:50] or None for key in telemetry_store.UTM},
                     bot=bool(_BOT.search(request.headers.get("user-agent") or "")),
                     member=bool(request.cookies.get(COOKIE)))


@app.get("/{path:path}", include_in_schema=False)
def web(path: str, request: Request):
    """Serves built static files, optional prerendered public pages, crawler files, and the SPA index.html for app
    routes. Pages come in the visitor's language (_lang)."""
    if path.split("/", 1)[0] in ("api", "gpu", "admin", "oauth", "mcp"):
        raise HTTPException(404)
    if path == "robots.txt":
        if noindex_site():
            return PlainTextResponse("User-agent: *\nDisallow: /\n", media_type=_CRAWLER_MEDIA["robots.txt"],
                                     headers={"X-Robots-Tag": "noindex, nofollow"})
        if not (web_dist().resolve() / "robots.txt").is_file():
            return PlainTextResponse("User-agent: *\nDisallow: /\n", media_type=_CRAWLER_MEDIA["robots.txt"])
    dist = web_dist().resolve()
    if not (dist / "index.html").is_file():
        return PlainTextResponse(NOT_BUILT, status_code=503)

    # Built files inside web/dist (assets, favicon, og.jpg, robots.txt, sitemap.xml, llms.txt), never HTML templates
    # directly (every HTML response must go through _html_response for CSP nonces and noindex handling).
    file = (dist / path).resolve()
    if (path and file.suffix.lower() not in (".html", ".htm") and file.suffix.lower() != ".map"
            and file.is_file() and file.is_relative_to(dist)):
        if file.parent == dist / "assets":
            # The build names each file after its content, so a name always holds the same bytes: kept a year, and
            # sent gzipped when a pre-compressed copy exists and the browser accepts gzip.
            headers = {"Cache-Control": "public, max-age=31536000, immutable", "Vary": "Accept-Encoding"}
            packed = file.with_name(file.name + ".gz")
            if packed.is_file() and "gzip" in request.headers.get("accept-encoding", ""):
                return FileResponse(packed, headers={**headers, "Content-Encoding": "gzip"})  # typed by its name: .js.gz is a script
            return FileResponse(file, headers=headers)
        media_type = _CRAWLER_MEDIA.get(path)
        if media_type:
            headers = {"Cache-Control": "public, max-age=3600"}
            if noindex_site():
                headers["X-Robots-Tag"] = "noindex, nofollow"
            return FileResponse(file, media_type=media_type, headers=headers)
        return FileResponse(file, headers={"Cache-Control": "public, max-age=31536000"})

    # Well-known discovery probes (e.g. /.well-known/ard.json) must return 404 when absent, never the SPA HTML shell.
    if path.split("/", 1)[0] == ".well-known":
        raise HTTPException(404)

    clean = path.strip("/")
    lang = _lang(request)
    if not clean:
        landing = dist / "landing.html"
        has_cookie = bool(request.cookies.get(COOKIE))
        if not has_cookie and landing.is_file():
            _viewed(request, "/", lang)
            return _html_response(_prerendered(landing, lang).read_text(encoding="utf-8"))
        return _app_shell(request, clean)

    # Prerendered public topic pages (e.g. /invoices → dist/invoices/index.html). Canonicalize trailing slashes.
    topic = (dist / clean / "index.html").resolve()
    if topic.is_file() and topic.is_relative_to(dist):
        if path != clean:
            return RedirectResponse(f"/{clean}", status_code=301)
        _viewed(request, f"/{clean}", lang)
        return _html_response(_prerendered(topic, lang).read_text(encoding="utf-8"))

    return _app_shell(request, clean)


def _app_shell(request: Request, clean: str) -> Response:
    """The app's index.html for private screens, sign-in and invite links, in the visitor's language, never indexed."""
    index = web_dist().resolve() / "index.html"
    if not index.is_file():
        return PlainTextResponse(NOT_BUILT, status_code=503)
    html = index.read_text(encoding="utf-8")
    french = _lang(request) == "fr"
    if french:
        html = html.replace('<html lang="en">', '<html lang="fr">', 1)
    if clean.startswith("invite/"):  # the card a chat app shows for a shared invite link; index.html holds the rest
        title = "Votre invitation à papertight" if french else "You’re invited to papertight"
        html = re.sub(r'(property="og:title" content=")[^"]*', rf"\g<1>{title}", html)
        html = re.sub(r"<title>[^<]*</title>", f"<title>{title}</title>", html, count=1)
    elif clean == "sign-in":
        title = "Connexion · papertight" if french else "Sign in · papertight"
        html = re.sub(r"<title>[^<]*</title>", f"<title>{title}</title>", html, count=1)
    elif clean == "sign-up":
        title = "Créer un compte · papertight" if french else "Create an account · papertight"
        html = re.sub(r"<title>[^<]*</title>", f"<title>{title}</title>", html, count=1)
    return _html_response(html, noindex=True)
