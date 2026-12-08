"""Request outcomes and the browser's write-only demo telemetry endpoint."""

import asyncio
import re
import threading
import time
from collections import deque
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from classeur import telemetry

BROWSER_LIMIT = 32 * 1024
ANON_BROWSER_PER_HOUR = 300
AUTH_BROWSER_PER_HOUR = 600
_AUTH_TRACKED_USERS = 4096
_PLAIN_BROWSER_STACK_MAX = 512
_ANON_KINDS = frozenset({"error", "unhandled_rejection", "render_error", "api_error"})
_PAGES = re.compile(r"/(?:chat|corrections|documents(?:/\d+)?|entities(?:/\d+)?|gpu|me|people|sign-in|sign-up|welcome)?")
_QUIET_ROUTES = {"/api/admin/telemetry/query", "/api/telemetry/browser", "/telemetry-browser.js"}
_anon_times: deque[float] = deque()
_anon_warned_until = 0.0
_anon_lock = threading.Lock()
_auth_times: dict[int, deque[float]] = {}
_auth_lock = threading.Lock()


def route_name(scope: Scope) -> str:
    return getattr(scope.get("route"), "path", "<unmatched>")


class RequestTelemetry:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not telemetry.enabled():
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        state["request_id"] = str(uuid4())
        started = time.monotonic()
        status = None
        sending_last_chunk = completed = disconnected = cancelled = failed = False

        async def receive_logged() -> Message:
            nonlocal disconnected
            message = await receive()
            # ASGI 2.3 also reports a disconnect when the response has finished normally.
            if message["type"] == "http.disconnect" and not sending_last_chunk:
                disconnected = True
            return message

        async def send_logged(message: Message) -> None:
            nonlocal status, sending_last_chunk, completed, disconnected
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = state["request_id"]
            sending_last_chunk = message["type"] == "http.response.body" and not message.get("more_body", False)
            try:
                await send(message)
            except OSError:
                disconnected = True
                raise
            if sending_last_chunk and not disconnected:
                completed = True

        with telemetry.bind(state):
            try:
                await self.app(scope, receive_logged, send_logged)
            except ClientDisconnect:
                disconnected = True
                raise
            except asyncio.CancelledError:
                cancelled = not disconnected
                raise
            except Exception as exc:
                if not (disconnected and isinstance(exc, OSError)):
                    failed = True
                    await telemetry.record_exception_async("http.error", exc, method=scope["method"], route=route_name(scope))
                raise
            finally:
                completed = completed and not (failed or disconnected or cancelled)
                if not completed and not (disconnected or cancelled):
                    failed = True
                if status is None and failed:
                    status = 500
                level = "info"
                if failed or (status or 0) >= 500:
                    level = "error"
                elif disconnected or cancelled or (status or 0) >= 400:
                    level = "warning"
                route = route_name(scope)
                routine = route in _QUIET_ROUTES or scope["path"].startswith("/assets/")
                if level != "info" or not routine:
                    await telemetry.record_async("http.request", level=level, method=scope["method"], route=route,
                                                 status=status, completed=completed, disconnected=disconnected,
                                                 cancelled=cancelled, elapsed_ms=telemetry.elapsed_ms(started))


class BrowserEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["error", "unhandled_rejection", "chat_error", "api_error", "render_error", "chat_feedback",
                  "preview_chat_started", "preview_chat_step", "preview_chat_answer", "preview_chat_proposal",
                  "preview_chat_finished", "citation_opened"]
    page: str = Field(max_length=1024)
    message: str | None = Field(default=None, max_length=4000)
    stack: str | None = Field(default=None, max_length=8000)
    related_request_id: UUID | None = None
    conversation_id: UUID | None = None
    turn_id: UUID | None = None
    details: dict | None = None


async def json_body(request: Request, limit: int) -> bytearray:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413)
        body.extend(chunk)
    return body


def _consume_anon_slot() -> tuple[bool, bool]:
    """Allow up to ANON_BROWSER_PER_HOUR signed-out error reports per sliding hour.
    Returns (allowed, should_warn_rate_limited)."""
    global _anon_warned_until
    now = time.monotonic()
    cutoff = now - 3600.0
    with _anon_lock:
        while _anon_times and _anon_times[0] <= cutoff:
            _anon_times.popleft()
        if len(_anon_times) >= ANON_BROWSER_PER_HOUR:
            warn = now >= _anon_warned_until
            if warn:
                _anon_warned_until = now + 3600.0
            return False, warn
        _anon_times.append(now)
        return True, False


def _consume_auth_slot(user_id: int) -> bool:
    """Allow up to AUTH_BROWSER_PER_HOUR browser telemetry events per authenticated user per sliding hour."""
    now = time.monotonic()
    cutoff = now - 3600.0
    with _auth_lock:
        if len(_auth_times) >= _AUTH_TRACKED_USERS and user_id not in _auth_times:
            for stale in [uid for uid, times in _auth_times.items() if not times or times[-1] <= cutoff]:
                del _auth_times[stale]
            if len(_auth_times) >= _AUTH_TRACKED_USERS:
                oldest = min(_auth_times, key=lambda uid: _auth_times[uid][-1] if _auth_times[uid] else 0.0)
                del _auth_times[oldest]
        times = _auth_times.setdefault(user_id, deque())
        while times and times[0] <= cutoff:
            times.popleft()
        if len(times) >= AUTH_BROWSER_PER_HOUR:
            return False
        times.append(now)
        return True


async def browser_event(request: Request) -> Response:
    if not telemetry.enabled():
        return Response(status_code=204)
    body = await json_body(request, BROWSER_LIMIT)
    try:
        event = BrowserEvent.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Invalid browser telemetry") from None
    user_id = getattr(request.state, "user_id", None)
    authenticated = user_id is not None
    if not authenticated:
        if event.kind not in _ANON_KINDS:
            raise HTTPException(401, "Not signed in")
        allowed, warn = _consume_anon_slot()
        if not allowed:
            if warn:
                await telemetry.record_async("telemetry.browser_rate_limited", level="warning",
                                             cap_per_hour=ANON_BROWSER_PER_HOUR)
            return Response(status_code=204)
    elif not _consume_auth_slot(int(user_id)):
        return Response(status_code=204)
    page = event.page.split("?", 1)[0].split("#", 1)[0]
    page = "/invite/{token}" if page.startswith("/invite/") else page if _PAGES.fullmatch(page) else "<other>"
    preview = event.kind.startswith("preview_chat_")
    feedback = event.kind == "chat_feedback"
    data = event.model_dump(mode="json", exclude={"kind", "page"}, exclude_none=True)
    if not authenticated:
        data.pop("conversation_id", None)
        data.pop("turn_id", None)
    team_id = getattr(request.state, "team_id", None)
    if isinstance(data.get("stack"), str) and team_id not in telemetry.full_teams():
        data["stack"] = data["stack"][:_PLAIN_BROWSER_STACK_MAX]
    if event.kind == "api_error" and isinstance(data.get("details"), dict):
        data["details"] = {k: data["details"][k] for k in ("method", "path", "status") if k in data["details"]}
    elif event.kind == "citation_opened":  # which document, and from where in the answer: nothing it says
        data["details"] = {k: v for k, v in (data.get("details") or {}).items()
                           if k in ("document_id", "where") and isinstance(v, (int, str)) and len(str(v)) <= 20}
    elif not (preview or feedback):  # the browser error payload does not include session or application state
        data.pop("details", None)
    level = "info" if preview or event.kind == "citation_opened" else "warning" if feedback else "error"
    await telemetry.record_async(f"browser.{event.kind}", level=level, page=page, **data)
    return Response(status_code=204)
