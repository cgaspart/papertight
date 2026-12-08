"""The admin page: the business views (the funnel, visits, people, subscriptions, email), the system views
(chats, GPU, jobs, requests, issues, logs) and the agent query API."""

import json
import os
import secrets
import sqlite3
import time
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode
from uuid import UUID

from fastapi import HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.concurrency import run_in_threadpool

from classeur import accounts, admin_business, admin_people, telemetry, telemetry_store
from classeur.db import connect, connect_admin
from classeur.gpu import autoscale
from classeur.gpu.session import all_sessions
from classeur.web_telemetry import json_body

templates = Jinja2Templates(directory=Path(__file__).with_name("templates"))
# same-origin, not no-referrer: with no-referrer browsers post this page's forms with "Origin: null", which the app's
# cross-site guard refuses. Other sites still get no referrer.
PRIVATE = {"Cache-Control": "private, no-store", "Referrer-Policy": "same-origin", "X-Content-Type-Options": "nosniff"}
PAGE_HEADERS = PRIVATE | {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; connect-src 'self'; "
                               "style-src 'unsafe-inline'; font-src 'self'; form-action 'self'; "
                               "base-uri 'none'; frame-ancestors 'none'",
}
ROOT = "/admin/telemetry"
EXPORT_PATH = "/admin/telemetry/export"
GPU_JS_PATH = "/admin/telemetry/gpu-live.js"
QUERY_PATH = "/api/admin/telemetry/query"
WINDOWS = {"24h": ("Last 24 hours", 1), "7d": ("Last 7 days", 7), "30d": ("Last 30 days", 30)}
BUSINESS = {"overview": "Overview", "visits": "Visits", "people": "People", "subscriptions": "Subscriptions",
            "email": "Email"}
SYSTEM = {"chats": "Chats", "gpu": "GPU", "jobs": "Jobs", "requests": "Requests", "issues": "Issues", "logs": "Logs"}
TABS = BUSINESS | SYSTEM
# Each view's name and the question it answers, under the page's title.
TITLES = {
    "overview": ("Overview", "Who came, who got in, who uses papertight and who pays. Your own workspace is left out."),
    "visits": ("Visits", "The public pages: who opened them, where they came from, and how many left an address."),
    "people": ("People", "Everyone you let in, what they use and what they cost."),
    "subscriptions": ("Subscriptions", "Who pays, on which plan, and what Polar told us."),
    "email": ("Email", "What papertight sent, what did not leave, and what was forwarded in."),
    "chats": ("Chats", "Every question asked, its answer and what it cost."),
    "gpu": ("GPU", "The GPUs rented, what they read and what they cost."),
    "jobs": ("Jobs", "Documents on their way through reading."),
    "requests": ("Requests", "Every request the server answered."),
    "issues": ("Issues", "Warnings and errors, newest first."),
    "logs": ("Logs", "Every recorded event."),
}
LEVELS = {"": "All severities", "issues": "Warnings & errors", "error": "Errors only",
          "warning": "Warnings only", "info": "Info only"}
Tab = Literal["overview", "visits", "people", "subscriptions", "email", "chats", "gpu", "jobs", "requests", "issues",
              "logs", "events"]
Period = Literal["24h", "7d", "30d"]
LevelFilter = Literal["", "issues", "error", "warning", "info"]
Positive = Annotated[int, Field(gt=0, le=2**63 - 1)]


class TelemetryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    event: str | None = Field(default=None, max_length=80)
    level: Literal["info", "warning", "error"] | None = None
    team_id: Positive | None = None
    user_id: Positive | None = None
    request_id: UUID | None = None
    conversation_id: UUID | None = None
    turn_id: UUID | None = None
    document_id: Positive | None = None
    job_id: Positive | None = None
    id: Positive | None = None
    text: str | None = Field(default=None, max_length=240)
    before_id: Positive | None = None
    limit: int = Field(default=100, ge=1, le=200)

    @model_validator(mode="after")
    def time_range(self):
        if self.since and self.until and self.since >= self.until:
            raise ValueError("since must be earlier than until")
        return self


def gpu_live_js():
    return FileResponse(Path(__file__).with_name("templates") / "admin_gpu_live.js",
                        media_type="text/javascript", headers=PRIVATE)


def _query(filters: dict, **options) -> dict:
    try:
        return telemetry_store.page(filters, **options)
    except (sqlite3.Error, OSError) as exc:
        telemetry.record_exception("telemetry.read_error", exc)
        raise HTTPException(503, "Telemetry is temporarily unavailable.", headers=PRIVATE) from exc


def _live_health(since: datetime) -> dict | None:
    try:
        with connect_admin() as admin:
            job_rows = admin.execute(
                "select stage, status, count(*) as n from jobs where status in ('queued', 'running', 'failed') "
                "group by stage, status order by stage, status"
            ).fetchall()
            docs = admin.execute(
                "select count(*) as total, "
                "count(*) filter (where status in ('queued', 'parsing', 'ocr', 'extracting')) as reading, "
                "count(*) filter (where status = 'failed') as failed "
                "from documents where parent_id is null"
            ).fetchone()
            ocr_cost_row = admin.execute(
                "select coalesce(sum(((seconds + coalesce(cold_start_s, 0)) / 3600.0) * coalesce(price_per_hr, 0)), 0) as cost, "
                "count(*) as runs, coalesce(sum(pages), 0) as pages "
                "from ocr_runs where ran_at >= %s",
                [since],
            ).fetchone()
    except Exception:
        return None
    jobs = {"queued": 0, "running": 0, "failed": 0, "stages": {}}
    for row in job_rows:
        jobs[row["status"]] += row["n"]
        stage = jobs["stages"].setdefault(row["stage"], {"queued": 0, "running": 0, "failed": 0})
        stage[row["status"]] = row["n"]
    return {
        "jobs": jobs,
        "docs": dict(docs),
        "ocr_runs_cost": float(ocr_cost_row["cost"] or 0.0),
        "ocr_runs_count": int(ocr_cost_row["runs"] or 0),
        "ocr_runs_pages": int(ocr_cost_row["pages"] or 0),
    }


def _jobs_snapshot(team_id: int, q: str) -> dict | None:
    try:
        full = sorted(telemetry.full_teams())
        where = ["true"]
        params: list = []
        if team_id:
            where.append("j.team_id = %s")
            params.append(team_id)
        if text := q.strip():
            where.append("(j.stage ilike %s or (j.team_id = any(%s) and (d.filename ilike %s or coalesce(j.error, '') ilike %s)))")
            like = f"%{text}%"
            params.extend([like, full, like, like])
        cond = " and ".join(where)
        select = (
            "select j.id, j.document_id, j.team_id, j.stage, j.status, j.worker, j.attempts, j.updated_at, "
            "case when j.team_id = any(%s) then j.error when j.error is null then null else 'error (hidden)' end as error, "
            "case when j.team_id = any(%s) then d.filename else 'document #' || d.id end as filename, "
            "t.name as team_name "
            "from jobs j left join documents d on d.id = j.document_id left join teams t on t.id = j.team_id "
        )
        with connect_admin() as admin:
            current = admin.execute(
                f"{select} where j.status in ('running', 'queued') and {cond} "
                "order by (j.status = 'running') desc, j.id asc limit 100",
                [full, full, *params],
            ).fetchall()
            past = admin.execute(
                f"{select} where j.status in ('done', 'failed') and {cond} "
                "order by j.updated_at desc, j.id desc limit 100",
                [full, full, *params],
            ).fetchall()
        return {"current": current, "past": past}
    except Exception:
        return None


def _gpu_snapshot(since: datetime) -> dict:
    now_ts = time.time()
    sessions = all_sessions()
    active = []
    live_cost = 0.0
    burn_rate = 0.0
    for name, s in sessions.items():
        data = asdict(s)
        hours = max(0.0, (now_ts - s.created_at) / 3600) if s.created_at else 0.0
        spent = hours * s.price_per_hr if s.created_at else 0.0
        live_cost += spent
        burn_rate += s.price_per_hr
        active.append({
            **data,
            "name": name,
            "label": name or "main",
            "hours": hours,
            "spent": spent,
            "elapsed": f"{int(hours)}:{int((hours * 60) % 60):02d}:{int((hours * 3600) % 60):02d}" if s.created_at else "-",
        })
    try:
        settings = autoscale.settings_from_env()
        auto_cfg = {
            "enabled": settings.enabled, "gpus": settings.gpus, "tier": settings.tier,
            "engine": settings.engine, "max_price": settings.max_price, "idle_minutes": settings.idle_minutes,
        }
    except Exception:
        auto_cfg = {"enabled": False, "gpus": (), "tier": "", "engine": "", "max_price": None, "idle_minutes": None}

    runs = []
    try:
        with connect_admin() as admin:
            rows = admin.execute(
                "select id, engine, gpu, provider, price_per_hr, pages, seconds, cold_start_s, vram_gb, ran_at "
                "from ocr_runs where ran_at >= %s order by ran_at desc, id desc limit 40",
                [since],
            ).fetchall()
        for row in rows:
            total_s = (row["seconds"] or 0.0) + (row["cold_start_s"] or 0.0)
            rate = float(row["price_per_hr"] or 0.0)
            runs.append({
                **row,
                "cost": (total_s / 3600.0) * rate,
                "ppm": (row["pages"] / row["seconds"] * 60) if row["seconds"] else None,
            })
    except Exception:
        runs = []
    return {"active": active, "live_cost": live_cost, "burn_rate": burn_rate, "autoscale": auto_cfg, "runs": runs}


def _add_deltas(events: list[dict]) -> None:
    if not events:
        return
    try:
        start = datetime.fromisoformat(events[0]["time"])
    except (KeyError, ValueError):
        return
    for event in events:
        try:
            delta = (datetime.fromisoformat(event["time"]) - start).total_seconds()
            event["delta_s"] = max(0.0, round(delta, 2))
        except (KeyError, ValueError):
            pass


async def agent_query(request: Request):
    configured = os.environ.get("DEMO_TELEMETRY_TOKEN", "")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if (request.url.scheme != "https" or len(configured) < 32 or scheme.lower() != "bearer"
            or not secrets.compare_digest(configured.encode(), token.encode())):
        raise HTTPException(404, headers=PRIVATE)

    body = await json_body(request, 8192)
    try:
        query = TelemetryQuery.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(422, "Invalid telemetry query. Check the filters, time range and limit.", headers=PRIVATE) from exc

    fields = query.model_dump(exclude={"before_id", "limit"}, exclude_none=True)
    result = await run_in_threadpool(_query, fields, before_id=query.before_id, limit=query.limit)
    return JSONResponse({key: result[key] for key in ("events", "next_before_id", "summary", "at_capacity")}, headers=PRIVATE)


def _filters_and_scope(*, tab: Tab, period: Period, team_id: int, q: str, level: LevelFilter, event: str,
                       drill: dict) -> tuple[dict, tuple[str, ...], bool, bool, str, datetime, int]:
    focused = any(value is not None for value in drill.values())
    active_tab = "logs" if focused or tab == "events" else tab
    day_count = WINDOWS[period][1]
    until = telemetry_store.now()
    filters = {
        **drill,
        "team_id": team_id or None,
        "since": until - timedelta(days=day_count),
        "text": q.strip()[:240] or None,
        "event": event.strip()[:80] or None,
        "level": level if level in ("info", "warning", "error") else None,
    }
    kinds = {
        "chats": ("chat.started", "browser.preview_chat_started"),
        "gpu": ("gpu.returned", "ocr.autoscale", "ocr.rental_error", "ocr.unavailable", "ocr.recovered", "ocr.engine_stopped"),
        "jobs": ("document.uploaded", "document.requeued", "document.parsed", "document.extracted",
                 "job.started", "job.finished", "job.error", "job.crashed"),
        "requests": ("http.request", "http.error", "http.rejected", "http.validation_error"),
        "overview": admin_business.FEED, "visits": admin_business.VISITS,
        "subscriptions": admin_business.BILLING, "email": admin_business.MAIL,
    }.get(active_tab, ()) if not filters["event"] else ()
    issues_only = (active_tab == "issues" or level == "issues") and not filters["level"]
    return filters, kinds, issues_only, focused, active_tab, until, day_count


def export_jsonl(
    tab: Tab = "logs",
    period: Period = "24h",
    team_id: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    q: Annotated[str, Query(max_length=240)] = "",
    level: LevelFilter = "",
    event: Annotated[str, Query(max_length=80)] = "",
    request_id: UUID | None = None,
    conversation_id: UUID | None = None,
    turn_id: UUID | None = None,
    document_id: Positive | None = None,
    job_id: Positive | None = None,
    id: Positive | None = None,
):
    drill = {"request_id": request_id, "conversation_id": conversation_id, "turn_id": turn_id,
             "document_id": document_id, "job_id": job_id, "id": id}
    filters, kinds, issues_only, *_ = _filters_and_scope(
        tab=tab, period=period, team_id=team_id, q=q, level=level, event=event, drill=drill,
    )
    try:
        rows = telemetry_store.export_rows(filters, kinds=kinds, issues=issues_only)
    except (sqlite3.Error, OSError) as exc:
        telemetry.record_exception("telemetry.read_error", exc)
        raise HTTPException(503, "Telemetry is temporarily unavailable.", headers=PRIVATE) from exc
    body = "\n".join(json.dumps(row, ensure_ascii=False, allow_nan=False) for row in rows)
    if body:
        body += "\n"
    headers = PRIVATE | {"Content-Disposition": 'attachment; filename="papertight-telemetry.jsonl"'}
    return PlainTextResponse(body, media_type="application/x-ndjson", headers=headers)


def _fonts() -> list[tuple[int, str]]:
    """The app's own typeface, from its built files (their names change with each build). None before a build: the
    page then falls back to the system's."""
    from classeur.app import web_dist  # it imports this module

    found = []
    for weight in (400, 500, 600):
        files = sorted((web_dist() / "assets").glob(f"hind-latin-{weight}-normal-*.woff2"))
        if files:
            found.append((weight, f"/assets/{files[0].name}"))
    return found


def _business(active_tab: str, *, own_team: int | None, since: datetime, hourly: bool, buckets: list[tuple[str, str]],
              data: dict, health: dict | None, gpu_total_cost: float, team_names: dict, user_names: dict) -> dict:
    """What the business views show, read as the superuser. The roll-up runs first, so today's numbers are in."""
    out: dict = {"mail_kinds": admin_business.MAIL_KINDS}
    with connect_admin() as admin:
        try:
            admin_business.roll_up(admin)
        except (sqlite3.Error, OSError) as exc:
            telemetry.record_exception("telemetry.read_error", exc)
        teams = admin_business.workspaces(admin, own_team)
        out["money"] = admin_business.money(teams)
        if active_tab in ("overview", "visits"):
            out["reach"] = admin_business.reach(admin, since, hourly, [key for key, _ in buckets])
            out["reach"]["series"] = [(label, people, robots)
                                      for (_, label), (_, people, robots) in zip(buckets, out["reach"]["series"])]
        if active_tab in ("overview", "people"):
            listed = accounts.list_accounts(admin)
            out["waiting"] = accounts.waiting(admin)
            out["people"] = admin_people.rows(listed, telemetry_store.usage_by_team(since), gpu_total_cost)
            out["billing_summary"] = admin_people.plan_summary(out["people"], own_team=own_team)
            out["use"] = {team["team"]: team for team in teams}
            out["window_use"] = telemetry_store.team_activity(since)
        if active_tab == "overview":
            out["funnel"] = admin_business.funnel(teams, since)
            out["nudges"] = admin_business.nudge_funnel(admin)
            out["weeks"] = admin_business.weeks(admin, teams, own_team)
            out["months"] = admin_business.months(admin, own_team)
            mail_failed = admin.execute("select count(*) as n from mail_log where error is not null and sent_at >= %s",
                                        [since]).fetchone()["n"]
            out["needs"] = admin_business.needs_you(
                teams=teams, people=[p for p in out["people"] if p["team"] != own_team], waiting=len(out["waiting"]),
                health=health, summary=data["summary"], mail_failed=mail_failed, enabled=telemetry.enabled(),
                at_capacity=data["at_capacity"])
            out["feed"] = admin_business.feed(data["events"], own_team, team_names, user_names)
        elif active_tab == "subscriptions":
            out["subs"] = admin_business.subscriptions(admin, teams, since)
        elif active_tab == "email":
            out["mail"] = admin_business.mail(admin, since)
    return out


def dashboard(
    request: Request,
    tab: Tab = "overview",
    period: Period | None = None,
    team_id: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    q: Annotated[str, Query(max_length=240)] = "",
    level: LevelFilter = "",
    event: Annotated[str, Query(max_length=80)] = "",
    refresh: Annotated[int, Query(ge=0, le=300)] = 0,
    request_id: UUID | None = None,
    conversation_id: UUID | None = None,
    turn_id: UUID | None = None,
    document_id: Positive | None = None,
    job_id: Positive | None = None,
    id: Positive | None = None,
    before_id: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
    after_id: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
):
    drill = {"request_id": request_id, "conversation_id": conversation_id, "turn_id": turn_id,
             "document_id": document_id, "job_id": job_id, "id": id}
    period = period or ("7d" if tab in BUSINESS else "24h")  # a week of business, a day of machinery
    filters, kinds, issues_only, focused, active_tab, until, day_count = _filters_and_scope(
        tab=tab, period=period, team_id=team_id, q=q, level=level, event=event, drill=drill,
    )
    data = _query(
        filters,
        limit=100 if focused else 60 if tab == "overview" else 40,
        before_id=None if focused else before_id,
        after_id=after_id if focused else None,
        kinds=kinds,
        issues=issues_only,
        chart=("hour" if period == "24h" else "day") if not focused else None,
        oldest_first=focused,
    )
    if focused:
        _add_deltas(data["events"])
    with connect() as conn:
        team_names = {row["id"]: row["name"] for row in conn.execute("select id, name from teams")}
        user_names = {row["id"]: row["name"] for row in conn.execute("select id, name from users")}
    since = filters["since"]
    health = None if focused else _live_health(since)
    gpu = None if focused else _gpu_snapshot(since)
    jobs_data = _jobs_snapshot(team_id, q) if not focused and active_tab == "jobs" else None

    summary = data["summary"]
    chat_cost = float(summary.get("chat_cost") or 0.0)
    extract_cost = float(summary.get("extract_cost") or 0.0)
    model_cost = float(summary.get("model_cost") or 0.0)
    gpu_live_cost = gpu["live_cost"] if gpu else 0.0
    gpu_returned_cost = float(summary.get("gpu_returned_cost") or 0.0)
    gpu_ocr_cost = health["ocr_runs_cost"] if health else 0.0
    gpu_history_cost = max(gpu_returned_cost, gpu_ocr_cost)
    gpu_total_cost = gpu_live_cost + gpu_history_cost
    costs = {
        "chat": chat_cost,
        "extract": extract_cost,
        "model": model_cost,
        "gpu_live": gpu_live_cost,
        "gpu_history": gpu_history_cost,
        "gpu_total": gpu_total_cost,
        "burn_rate": gpu["burn_rate"] if gpu else 0.0,
        "total": model_cost + gpu_total_cost,
        "any": (summary.get("model_cost") is not None) or gpu_total_cost > 0,
    }

    hourly = period == "24h"
    buckets = admin_business.bucket_keys(until, hourly, day_count)
    own_team = getattr(request.state, "team_id", None)
    business = {"people": None, "waiting": [], "billing_summary": None}
    if not focused and active_tab in BUSINESS:
        business |= _business(active_tab, own_team=own_team, since=since, hourly=hourly, buckets=buckets, data=data,
                              health=health, gpu_total_cost=gpu_total_cost, team_names=team_names, user_names=user_names)

    def _query_dict(**changes):
        params = {
            "period": period, "tab": active_tab, "team_id": team_id or None,
            "q": q.strip() or None, "level": level or None, "event": event.strip() or None,
            "refresh": refresh or None, **drill, **changes,
        }
        return {key: value for key, value in params.items() if value is not None}

    def url(**changes):
        return ROOT + "?" + urlencode(_query_dict(**changes))

    def export_url(**changes):
        params = _query_dict(refresh=None, before_id=None, after_id=None, **changes)
        return EXPORT_PATH + "?" + urlencode(params)

    def trace_url(**target):
        return ROOT + "?" + urlencode({"period": "30d", **target})

    bars = [(label, data["series"].get(key, 0)) for key, label in buckets]

    used_mib = data["used_bytes"] / (1024 * 1024)
    max_mib = data["max_bytes"] / (1024 * 1024)
    has_filters = bool(team_id or q.strip() or level or event.strip())

    return templates.TemplateResponse(request, "admin_telemetry.html", {
        **data, **business, "enabled": telemetry.enabled(), "tabs": TABS, "business_tabs": BUSINESS,
        "system_tabs": SYSTEM, "titles": TITLES, "fonts": _fonts(), "windows": WINDOWS, "levels": LEVELS,
        "tab": active_tab, "period": period, "team_id": team_id, "q": q, "level": level, "event_filter": event,
        "refresh": refresh, "has_filters": has_filters, "health": health, "gpu": gpu, "jobs_data": jobs_data,
        "costs": costs, "used_mib": used_mib, "max_mib": max_mib,
        "team_names": team_names, "user_names": user_names, "focused": focused,
        "target": next((f"{'Event' if key == 'id' else key.replace('_id', '').capitalize()} {value}" for key, value in drill.items()
                        if value is not None), None),
        "bars": bars, "peak": max(1, *(c for _, c in bars)), "hourly": hourly,
        "url": url, "export_url": export_url, "trace_url": trace_url,
        "before_id": before_id, "after_id": after_id, "gpu_js_path": GPU_JS_PATH,
        "notice": getattr(request.state, "people_notice", None), "own_team": own_team,
        "admin_csrf": admin_people.csrf_token(request),
    }, headers=PAGE_HEADERS)
