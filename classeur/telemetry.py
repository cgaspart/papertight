"""Collect and inspect the demo's private telemetry."""

import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
import sys
import time
import traceback
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from classeur import telemetry_store

_context = ContextVar("telemetry_context", default=None)
_LINKS = ("request_id", "conversation_id", "team_id", "user_id", "job_id", "document_id", "stage", "worker", "attempt")
_CREDENTIAL_NAME = (r"(?:authorization|api[-_]?key|(?:access|refresh|session)[-_]?token|token|password|"
                    r"client[-_]?secret|cookie|classeur_session)")
_CREDENTIAL_KEYS = re.compile(_CREDENTIAL_NAME, re.IGNORECASE)
_CREDENTIAL_FIELDS = re.compile(
    rf"(\b{_CREDENTIAL_NAME}\b[\"']?[ \t]*[:=][ \t]*)(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s&#,;}}]+)",
    re.IGNORECASE,
)
_CREDENTIAL_ENV = (
    "LLM_API_KEY", "OPENROUTER_API_KEY", "VAST_API_KEY", "RUNPOD_API_KEY", "HF_TOKEN",
    "AGENT_DB_PASSWORD", "APP_DB_PASSWORD", "POSTGRES_PASSWORD", "DEMO_TELEMETRY_TOKEN",
    "RESEND_API_KEY", "RESEND_WEBHOOK_SECRET", "SMTP_PASS",
    "POLAR_ACCESS_TOKEN", "POLAR_WEBHOOK_SECRET",
    "GOOGLE_CLIENT_SECRET", "SQL_SANDBOX_SECRET",
)
_SECRETS = re.compile(
    r"\bBearer[ \t]+[^\s,\"']+|\bsk-(?:or-)?[a-z0-9_-]{12,}\b"
    r"|(?<=/invite/)(?!\{token\})[^/\s?#\"')]+"
    r"|(?<=/api/w/)(?!\{token\})[^/\s?#\"')]+"
    r"|(?<=/w/)(?!\{token\})[^/\s?#\"')]+"
    r"|(?<=://)[^\s/@]+:[^\s/@]+(?=@)",
    re.IGNORECASE,
)
_PLAIN_STRINGS = {"method", "route", "stage", "worker", "kind", "model", "plan", "source", "doc_type", "lang",
                  "error_type", "stack", "outcome", "ending", "tool", "nudge", "do", "metric", "page", "path", "status"}
_log = logging.getLogger(__name__)


def full_teams() -> set[int]:
    """Teams whose telemetry keeps content (questions, filenames, errors); empty by default for privacy."""
    raw = os.environ.get("TELEMETRY_FULL_TEAMS") or ""
    return {int(part) for part in re.split(r"[,\s]+", raw) if part.isdigit()}


def plain(entry: dict) -> dict:
    """The entry without anything a person typed or a document held: numbers, flags, ids and known labels only."""
    out = {}
    for key, value in entry.items():
        if key in ("time", "event", "level") or key in _LINKS or key in telemetry_store._INDEXED or value is None or isinstance(value, (int, float, bool)):
            out[key] = value
        elif key in _PLAIN_STRINGS and isinstance(value, str):
            out[key] = value.split("?", 1)[0] if key in ("page", "path") else value
    return out


def enabled() -> bool:
    return os.environ.get("DEMO_TELEMETRY", "off").strip().lower() in ("1", "true", "on", "yes")


@contextmanager
def bind(fields: dict):
    token = _context.set(fields)
    try:
        yield
    finally:
        _context.reset(token)


def elapsed_ms(start: float) -> int:
    return round((time.monotonic() - start) * 1000)


def _scrub(value, secrets: tuple[str, ...]):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[redacted]")
        value = _SECRETS.sub("[redacted]", value)
        return _CREDENTIAL_FIELDS.sub(r"\1[redacted]", value)
    if isinstance(value, dict):
        return {
            _scrub(key, secrets): "[redacted]" if isinstance(key, str) and _CREDENTIAL_KEYS.fullmatch(key)
            else _scrub(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub(item, secrets) for item in value]
    return value


def record(event: str, *, level: str = "info", scoped: bool = False, **fields) -> None:
    context = _context.get()
    if not enabled() or (scoped and context is None):
        return
    links = {key: context[key] for key in _LINKS if context is not None and context.get(key) is not None}
    try:
        entry = {
            "time": telemetry_store.stamp(telemetry_store.now()), "event": event, "level": level,
            **links, **fields,
        }
        if entry.get("team_id") is not None and entry["team_id"] not in full_teams():
            entry = plain(entry)
        secrets = tuple(value for key in _CREDENTIAL_ENV if len(value := os.environ.get(key, "")) >= 12)
        telemetry_store.append(_scrub(entry, secrets))
    except (OSError, sqlite3.Error, TypeError, ValueError, RecursionError):
        _log.warning("Could not write a demo telemetry event (%s)", event)


def record_exception(event: str, exc: BaseException, *, level: str = "error", scoped: bool = False, **fields) -> None:
    if enabled() and (not scoped or _context.get() is not None):
        record(event, level=level, error_type=type(exc).__name__, message=str(exc)[:4000],
               stack="".join(traceback.format_tb(exc.__traceback__, limit=-16)), **fields)


async def record_async(event: str, *, scoped: bool = False, **fields) -> None:
    if enabled() and (not scoped or _context.get() is not None):
        await asyncio.to_thread(record, event, scoped=scoped, **fields)


async def record_exception_async(event: str, exc: BaseException, *, scoped: bool = False, **fields) -> None:
    if enabled() and (not scoped or _context.get() is not None):
        await asyncio.to_thread(record_exception, event, exc, scoped=scoped, **fields)


async def prune_periodically() -> None:
    while True:
        try:
            await asyncio.to_thread(telemetry_store.prune_expired)
        except (OSError, sqlite3.Error):
            _log.warning("Could not prune expired demo telemetry")
        await asyncio.sleep(86400)


def archived_events(path: Path):
    with path.open(encoding="utf-8") as lines:
        for number, line in enumerate(lines, 1):
            try:
                entry = json.loads(line)
                if isinstance(entry, dict) and {"event", "level"} <= entry.keys():
                    yield entry
                    continue
            except json.JSONDecodeError:
                pass
            print(f"Skipped unreadable telemetry line {number}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect private papertight demo telemetry")
    parser.add_argument("--file", type=Path, help="read an archived JSONL capture instead of the live store")
    parser.add_argument("--request", help="include the request and related browser reports")
    parser.add_argument("--conversation", help="show all turns in a conversation")
    parser.add_argument("--turn", help="show a preview chat turn")
    parser.add_argument("--document", type=int, help="show a document's upload, jobs and chat citations")
    parser.add_argument("--team", type=int, help="show a team's events when team IDs are available")
    parser.add_argument("--errors", action="store_true", help="show warnings and errors only")
    parser.add_argument("--summary", action="store_true", help="count matching events by type and severity")
    args = parser.parse_args()
    events, levels = Counter(), Counter()
    try:
        for entry in archived_events(args.file) if args.file else telemetry_store.history():
            if args.request and args.request not in (entry.get("request_id"), entry.get("related_request_id")):
                continue
            if args.conversation and args.conversation != entry.get("conversation_id"):
                continue
            if args.turn and args.turn != entry.get("turn_id"):
                continue
            if args.document is not None and args.document not in (
                entry.get("document_id"), *entry.get("cited_documents", []),
            ):
                continue
            if args.team is not None and args.team != entry.get("team_id"):
                continue
            if args.errors and entry["level"] not in ("warning", "error"):
                continue
            if args.summary:
                events[entry["event"]] += 1
                levels[entry["level"]] += 1
            else:
                print(json.dumps(entry))
    except (OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Could not read telemetry: {exc}\n")
    if args.summary:
        print(json.dumps({"total": levels.total(), "levels": levels, "events": events}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
