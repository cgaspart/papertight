"""Local, indexed telemetry shared by the API and workers on the same host."""

import json
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

RETENTION_DAYS = 30
MAX_DATABASE_BYTES = 512 * 1024 * 1024
_INDEXED = ("time", "event", "level", "team_id", "user_id", "request_id", "related_request_id",
            "conversation_id", "turn_id", "document_id", "job_id")
_INITIALIZED: set[Path] = set()
_INIT_LOCK = threading.Lock()
_SCHEMA = """
create table if not exists events (
    id integer primary key autoincrement,
    time text not null,
    event text not null,
    level text not null,
    team_id integer,
    user_id integer,
    request_id text,
    related_request_id text,
    conversation_id text,
    turn_id text,
    document_id integer,
    job_id integer,
    payload text not null
);
create index if not exists telemetry_time on events(time);
create index if not exists telemetry_team on events(team_id, id);
create index if not exists telemetry_request on events(request_id, id);
create index if not exists telemetry_related_request on events(related_request_id, id);
create index if not exists telemetry_conversation on events(conversation_id, id);
create index if not exists telemetry_event on events(event, id);
"""
_INSERT = f"insert into events ({', '.join(_INDEXED)}, payload) values ({', '.join('?' for _ in range(len(_INDEXED) + 1))})"
_SUMMARY = """
select count(*) as events,
       count(*) filter (where level in ('warning', 'error')) as issues,
       count(*) filter (where event = 'chat.started') as chats,
       count(*) filter (where event = 'http.request') as requests,
       count(distinct request_id) filter (
           where event in ('chat.error', 'chat.incomplete')
              or (event = 'chat.answer' and json_extract(payload, '$.blank'))
              or (event = 'http.request' and json_extract(payload, '$.route') = '/api/chat'
                  and json_extract(payload, '$.method') = 'POST'
                  and (json_extract(payload, '$.disconnected') or json_extract(payload, '$.cancelled')
                       or (json_extract(payload, '$.status') = 200 and not json_extract(payload, '$.completed'))))
       ) as failed_chats,
       count(*) filter (where event = 'browser.chat_feedback') as flagged_chats,
       count(*) filter (where event in ('job.error', 'job.crashed')) as job_errors,
       sum(case when event in ('chat.model_finished', 'chat.model_error')
                 and json_type(payload, '$.cost') in ('integer', 'real')
                then json_extract(payload, '$.cost') end) as chat_cost,
       sum(case when event = 'extract.model_finished'
                 and json_type(payload, '$.cost') in ('integer', 'real')
                then json_extract(payload, '$.cost') end) as extract_cost,
       sum(case when event = 'gpu.returned'
                 and json_type(payload, '$.cost') in ('integer', 'real')
                then json_extract(payload, '$.cost') end) as gpu_returned_cost,
       sum(case when event in ('chat.model_finished', 'chat.model_error', 'extract.model_finished')
                 and json_type(payload, '$.cost') in ('integer', 'real')
                then json_extract(payload, '$.cost') end) as model_cost
from events
"""
_EMPTY = {"events": 0, "issues": 0, "chats": 0, "requests": 0, "failed_chats": 0, "flagged_chats": 0,
          "job_errors": 0, "chat_cost": None, "extract_cost": None, "gpu_returned_cost": None, "model_cost": None}
_OUTCOMES = {"answered": "Answered", "forced": "Tool budget reached", "truncated": "Truncated",
             "timeout": "Timed out", "transport": "Provider error", "error": "Error", "incomplete": "Incomplete"}


def database_path() -> Path:
    return Path(os.environ.get("DATA_DIR", "data")) / "telemetry" / "events.sqlite3"


def now() -> datetime:
    return datetime.now(UTC)


def stamp(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="milliseconds")


def _ensure_initialized(path: Path) -> None:
    if path in _INITIALIZED and path.is_file():
        return
    with _INIT_LOCK:
        if path in _INITIALIZED and path.is_file():
            return
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        for attempt in range(3):
            try:
                with closing(sqlite3.connect(path, timeout=5)) as db:
                    db.execute("pragma journal_mode = wal")
                    db.executescript(_SCHEMA)
                _INITIALIZED.add(path)
                return
            except sqlite3.OperationalError:
                if attempt == 2:
                    raise
                time.sleep(0.05 * (attempt + 1))


def append(entry: dict) -> None:
    path = database_path().resolve()
    _ensure_initialized(path)

    data = json.dumps(entry, ensure_ascii=False, allow_nan=False)
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        page_size = db.execute("pragma page_size").fetchone()[0]
        db.execute(f"pragma max_page_count = {MAX_DATABASE_BYTES // page_size}")
        db.execute(_INSERT, (*[entry.get(key) for key in _INDEXED], data))


def _used_bytes(db: sqlite3.Connection) -> int:
    page_size = db.execute("pragma page_size").fetchone()[0]
    used_pages = db.execute("pragma page_count").fetchone()[0] - db.execute("pragma freelist_count").fetchone()[0]
    return max(0, used_pages * page_size)


def prune_expired() -> None:
    path = database_path().resolve()
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
        db.execute("pragma secure_delete = on")
        with db:
            db.execute("delete from events where time < ?", [stamp(now() - timedelta(days=RETENTION_DAYS))])
            if _used_bytes(db) >= MAX_DATABASE_BYTES * 0.90:
                total = db.execute("select count(*) from events").fetchone()[0]
                drop = max(1, total // 6)
                db.execute("delete from events where id in (select id from events order by id asc limit ?)", [drop])
        db.execute("pragma wal_checkpoint(truncate)")


def purge_actor(*, team_id: int | None = None, user_id: int | None = None) -> int:
    """Deletes telemetry rows belonging to a closed team or user and overwrites freed SQLite pages."""
    if team_id is None and user_id is None:
        return 0
    path = database_path().resolve()
    if not path.is_file():
        return 0
    clauses, values = [], []
    if team_id is not None:
        clauses.append("team_id = ?")
        values.append(team_id)
    if user_id is not None:
        clauses.append("user_id = ?")
        values.append(user_id)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
        db.execute("pragma secure_delete = on")
        with db:
            deleted = db.execute(f"delete from events where {' or '.join(clauses)}", values).rowcount
        db.execute("pragma wal_checkpoint(truncate)")
    return deleted


def scrub_existing(full: set[int]) -> int:
    """Once: rewrites old rows of teams outside `full` down to their plain fields. Returns the rows rewritten.
    Each batch of 500 commits on its own, so other services' writes get in between; the marker goes in only once
    the whole pass is done (a pass cut short starts over, which plain() makes harmless)."""
    from classeur import telemetry  # telemetry imports this module

    path = database_path().resolve()
    if not path.is_file():
        return 0
    _ensure_initialized(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
        db.execute("create table if not exists meta (key text primary key, value text)")
        if db.execute("select 1 from meta where key = 'scrubbed_v1'").fetchone():
            return 0
        db.execute("pragma secure_delete = on")
        rewritten = last = 0
        while batch := db.execute("select id, payload from events where team_id is not null and id > ? "
                                  "order by id limit 500", [last]).fetchall():
            last = batch[-1][0]
            with db:
                for row_id, payload in batch:
                    try:
                        entry = json.loads(payload)
                        if entry.get("team_id") in full:
                            continue
                        clean = json.dumps(telemetry.plain(entry), ensure_ascii=False, allow_nan=False)
                    except (ValueError, TypeError, AttributeError):  # a payload that isn't an object: left as it is
                        continue
                    if clean != payload:
                        db.execute("update events set payload = ? where id = ?", [clean, row_id])
                        rewritten += 1
        with db:
            db.execute("insert into meta values ('scrubbed_v1', ?)", [stamp(now())])
        db.execute("pragma wal_checkpoint(truncate)")
    return rewritten


@contextmanager
def _reader():
    path = database_path().resolve()
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("begin")
        yield db


def _conditions(filters: dict) -> tuple[str, list]:
    oldest = now() - timedelta(days=RETENTION_DAYS)
    since = filters.get("since")
    clauses, values = ["time >= ?"], [stamp(max(oldest, since) if since is not None else oldest)]
    if until := filters.get("until"):
        clauses.append("time < ?")
        values.append(stamp(until))
    for key in ("event", "level", "team_id", "user_id", "conversation_id", "turn_id", "job_id", "id"):
        if (value := filters.get(key)) is not None:
            clauses.append(f"{key} = ?")
            values.append(str(value) if key in ("conversation_id", "turn_id") else value)
    if request := filters.get("request_id"):
        clauses.append("(request_id = ? or related_request_id = ?)")
        values.extend([str(request), str(request)])
    if (document := filters.get("document_id")) is not None:
        clauses.append("(document_id = ? or exists (select 1 from json_each(payload, '$.cited_documents') where value = ?))")
        values.extend([document, document])
    if text := filters.get("text"):
        clauses.append("instr(lower(payload), lower(?)) > 0")
        values.append(text)
    return " where " + " and ".join(clauses), values


_COSTED = ("chat.model_finished", "chat.model_error", "extract.model_finished", "ocr.read", "auth.signed_in")
_USAGE = f"""
select team_id,
       sum(case when event in ('chat.model_finished', 'chat.model_error') and json_type(payload, '$.cost') in ('integer', 'real')
                then json_extract(payload, '$.cost') end) as chat,
       sum(case when event = 'extract.model_finished' and json_type(payload, '$.cost') in ('integer', 'real')
                then json_extract(payload, '$.cost') end) as reading,
       sum(case when event = 'ocr.read' and json_type(payload, '$.pages') = 'integer'
                then json_extract(payload, '$.pages') end) as gpu_pages,
       max(case when event = 'auth.signed_in' then time end) as last_sign_in
from events where time >= ? and team_id is not null and event in ({', '.join('?' for _ in _COSTED)})
group by team_id
"""


def usage_by_team(since: datetime) -> dict[int, dict]:
    """Per team since `since` (at most RETENTION_DAYS back): model dollars for chat and for reading documents, pages the
    rented GPU read, and the last sign-in. For the admin page's People tab."""
    oldest = now() - timedelta(days=RETENTION_DAYS)
    with _reader() as db:
        if db is None:
            return {}
        return {row["team_id"]: {"chat": row["chat"] or 0.0, "reading": row["reading"] or 0.0,
                                 "gpu_pages": row["gpu_pages"] or 0, "last_sign_in": row["last_sign_in"]}
                for row in db.execute(_USAGE, [stamp(max(oldest, since)), *_COSTED])}


# What a team does that counts as using papertight, under the names the admin page and daily_counts give them.
ACTIVITY = {"chat.started": "questions", "document.uploaded": "uploads", "mail.received": "mails",
            "auth.signed_in": "sign_ins", "browser.citation_opened": "citations",
            "mcp.tool_called": "mcp_calls", "mcp.window_opened": "mcp_windows"}
_MARKS = ", ".join("?" for _ in ACTIVITY)
_TRUE = "coalesce(json_extract(payload, '$.{}'), 0)"  # a JSON true reads as 1, a missing field as 0


def team_activity(since: datetime, until: datetime | None = None) -> dict[int, dict]:
    """Per team between `since` and `until` (at most RETENTION_DAYS back): how many questions, uploads, forwarded
    mails, sign-ins and sources opened, and when it last did any of them. For the admin page's business views."""
    oldest = now() - timedelta(days=RETENTION_DAYS)
    counts = ", ".join(f"count(*) filter (where event = '{event}') as {name}" for event, name in ACTIVITY.items())
    with _reader() as db:
        if db is None:
            return {}
        rows = db.execute(
            f"select team_id, {counts}, max(time) as last_active from events "
            f"where time >= ? and time < ? and team_id is not null and event in ({_MARKS}) group by team_id",
            [stamp(max(oldest, since)), stamp(until or now() + timedelta(days=1)), *ACTIVITY])
        return {row["team_id"]: dict(row) for row in rows}


def daily_counts(since: datetime) -> list[tuple[str, int | None, str, int]]:
    """(day, team, metric, n) since `since`: what each team did each day, and what the public pages saw (no team:
    visits by people who are not signed in, robots, and addresses added to the waiting list). The admin page copies
    these into Postgres, where they outlive the RETENTION_DAYS kept here."""
    names = " ".join(f"when '{event}' then '{name}'" for event, name in ACTIVITY.items())
    start = stamp(max(now() - timedelta(days=RETENTION_DAYS), since))
    with _reader() as db:
        if db is None:
            return []
        rows = db.execute(
            f"select substr(time, 1, 10) as day, team_id, case event {names} end as metric, count(*) as n from events "
            f"where time >= ? and team_id is not null and event in ({_MARKS}) group by 1, 2, 3 "
            "union all "
            f"select substr(time, 1, 10), null, case when {_TRUE.format('bot')} then 'robots' else 'visits' end, count(*) "
            f"from events where time >= ? and event = 'page.viewed' and not {_TRUE.format('member')} group by 1, 3 "
            "union all "
            "select substr(time, 1, 10), null, 'access_requests', count(*) from events "
            "where time >= ? and event = 'access.requested' and json_extract(payload, '$.result') = 'added' group by 1",
            [start, *ACTIVITY, start, start])
        return [(row["day"], row["team_id"], row["metric"], row["n"]) for row in rows]


# The five fields a tracked link can carry, kept as they came (50 characters each): who sent it, by which channel,
# for which campaign, which version of the message, which paid keyword.
UTM = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")


def campaign(fields) -> str | None:
    """A visit's link fields in one line, "bookkeeper · email · feedback-fr · first", or None without any."""
    return " · ".join(fields[key] for key in UTM if fields[key]) or None


def visits(since: datetime, *, hourly: bool = False) -> list[dict]:
    """Public page loads since `since`, counted by hour or day, page, language, referring site, campaign, robot or
    not, signed in or not. Few distinct rows: the admin page folds them into its tables."""
    with _reader() as db:
        if db is None:
            return []
        rows = db.execute(
            f"select substr(time, 1, {13 if hourly else 10}) as bucket, json_extract(payload, '$.page') as page, "
            "json_extract(payload, '$.lang') as lang, json_extract(payload, '$.referrer') as referrer, "
            + "".join(f"json_extract(payload, '$.{key}') as {key}, " for key in UTM)
            + f"{_TRUE.format('bot')} as bot, {_TRUE.format('member')} as member, count(*) as n "
            "from events where time >= ? and event = 'page.viewed' group by "
            # bucket, page, lang, referrer, the link fields, bot, member
            + ", ".join(str(n) for n in range(1, 4 + len(UTM) + 3)),
            [stamp(max(now() - timedelta(days=RETENTION_DAYS), since))])
        return [{**dict(row), "campaign": campaign(row)} for row in rows]


def counts_by(event: str, field: str, since: datetime) -> dict[str, int]:
    """How many `event` since `since`, by the value of one of its fields (None for events without it)."""
    with _reader() as db:
        if db is None:
            return {}
        rows = db.execute("select json_extract(payload, ?) as value, count(*) as n from events "
                          "where time >= ? and event = ? group by 1",
                          [f"$.{field}", stamp(max(now() - timedelta(days=RETENTION_DAYS), since)), event])
        return {row["value"]: row["n"] for row in rows}


def _enrich_chat(db: sqlite3.Connection, entry: dict) -> None:
    request_id = entry.get("request_id")
    if not request_id:
        return
    rows = db.execute(
        "select event, payload from events "
        "where (request_id = ? and event in ('chat.step', 'chat.model_finished', 'chat.answer', 'chat.error', "
        "'chat.incomplete', 'http.request')) "
        "or (related_request_id = ? and event = 'browser.chat_feedback') order by id desc",
        [request_id, request_id],
    ).fetchall()
    tool_calls = 0
    model_cost = 0.0
    has_model_cost = False
    http_elapsed_ms = None
    outcome = None
    seconds = None
    answer_cost = None
    answer_preview = None
    flagged = False
    for row in rows:
        item = json.loads(row["payload"])
        kind = item["event"]
        if kind == "chat.step":
            tool_calls += 1
        elif kind == "chat.model_finished":
            if isinstance(item.get("cost"), (int, float)):
                model_cost += item["cost"]
                has_model_cost = True
        elif kind == "browser.chat_feedback":
            flagged = True
        elif kind == "http.request":
            if http_elapsed_ms is None and isinstance(item.get("elapsed_ms"), (int, float)):
                http_elapsed_ms = item["elapsed_ms"]
            if outcome is None and not item.get("completed"):
                outcome = "Interrupted"
        else:
            if outcome is None:
                default = {"chat.answer": "answered", "chat.error": "error", "chat.incomplete": "incomplete"}
                ending = item.get("ending") or default[kind]
                outcome = "Blank" if item.get("blank") else _OUTCOMES.get(ending, ending.capitalize())
            if seconds is None and isinstance(item.get("seconds"), (int, float)):
                seconds = item["seconds"]
            if answer_cost is None and isinstance(item.get("cost"), (int, float)):
                answer_cost = item["cost"]
            if answer_preview is None and isinstance(item.get("text"), str) and item["text"].strip():
                answer_preview = item["text"].strip()
    if outcome is not None:
        entry["outcome"] = outcome
    if seconds is not None:
        entry["seconds"] = round(seconds, 1)
    elif http_elapsed_ms is not None:
        entry["seconds"] = round(http_elapsed_ms / 1000, 1)
    entry["tool_calls"] = tool_calls
    if answer_cost is not None:
        entry["cost"] = answer_cost
    elif has_model_cost:
        entry["cost"] = model_cost
    if answer_preview:
        entry["answer_preview"] = answer_preview
    if flagged:
        entry["flagged"] = True


def _worker_health(db: sqlite3.Connection) -> dict[str, dict]:
    since = stamp(now() - timedelta(days=7))
    rows = db.execute(
        "select payload from events where time >= ? and event in "
        "('worker.started', 'worker.waiting', 'worker.crashed', 'ocr.unavailable', 'ocr.recovered', "
        "'embed.error', 'embed.recovered') order by id desc limit 200",
        [since],
    ).fetchall()
    seen: dict[str, dict] = {}
    for row in rows:
        item = json.loads(row["payload"])
        ev = item["event"]
        name = item.get("worker") or ("ocr" if ev.startswith("ocr.") else "embed" if ev.startswith("embed.") else None)
        if not name or name in seen:
            continue
        state = "error" if ev == "worker.crashed" else "warning" if item.get("level") == "warning" else "ok"
        seen[name] = {"event": ev, "state": state, "time": item["time"], "reason": item.get("reason") or item.get("message")}
    return seen


def page(filters: dict, *, limit: int, before_id: int | None = None, after_id: int | None = None,
         kinds: tuple[str, ...] = (), issues: bool = False, chart: str | None = None,
         oldest_first: bool = False) -> dict:
    where, values = _conditions(filters)
    with _reader() as db:
        if db is None:
            return {"events": [], "next_before_id": None, "next_after_id": None, "summary": _EMPTY.copy(),
                    "teams": [], "event_names": [], "series": {}, "total": 0, "at_capacity": False,
                    "used_bytes": 0, "max_bytes": MAX_DATABASE_BYTES, "workers": {}}
        summary = dict(db.execute(_SUMMARY + where, values).fetchone())
        series = {}
        teams = []
        event_names = []
        workers = {}
        if chart:
            length = 13 if chart == "hour" else 10
            series = {row["bucket"]: row["chats"] for row in db.execute(
                f"select substr(time, 1, {length}) as bucket, count(*) as chats from events"
                + where + " and event = 'chat.started' group by bucket", values
            )}
            cutoff = [stamp(now() - timedelta(days=RETENTION_DAYS))]
            teams = [row["team_id"] for row in db.execute(
                "select distinct team_id from events where team_id is not null and time >= ? order by team_id", cutoff,
            )]
            event_names = [row["event"] for row in db.execute(
                "select distinct event from events where time >= ? order by event", cutoff,
            )]
            workers = _worker_health(db)
        used = _used_bytes(db)
        if kinds:
            where += f" and event in ({', '.join('?' for _ in kinds)})"
            values.extend(kinds)
        if issues:
            where += " and level in ('warning', 'error')"
        total = db.execute("select count(*) from events" + where, values).fetchone()[0] if kinds or issues else summary["events"]
        if oldest_first:
            if after_id is not None:
                where += " and id > ?"
                values.append(after_id)
            rows = db.execute("select id, payload from events" + where + " order by id asc limit ?",
                              [*values, limit + 1]).fetchall()
            next_before_id = None
            next_after_id = rows[limit - 1]["id"] if len(rows) > limit else None
        else:
            if before_id is not None:
                where += " and id < ?"
                values.append(before_id)
            rows = db.execute("select id, payload from events" + where + " order by id desc limit ?",
                              [*values, limit + 1]).fetchall()
            next_before_id = rows[limit - 1]["id"] if len(rows) > limit else None
            next_after_id = None
        entries = [json.loads(row["payload"]) | {"id": row["id"]} for row in rows[:limit]]
        if not oldest_first:
            for entry in entries:
                if entry["event"] == "chat.started":
                    _enrich_chat(db, entry)
        return {"events": entries, "next_before_id": next_before_id, "next_after_id": next_after_id,
                "summary": summary, "teams": teams, "event_names": event_names, "series": series, "total": total,
                "at_capacity": used >= MAX_DATABASE_BYTES * 0.98, "used_bytes": used, "max_bytes": MAX_DATABASE_BYTES,
                "workers": workers}


def export_rows(filters: dict, *, kinds: tuple[str, ...] = (), issues: bool = False, limit: int = 5000) -> list[dict]:
    where, values = _conditions(filters)
    if kinds:
        where += f" and event in ({', '.join('?' for _ in kinds)})"
        values.extend(kinds)
    if issues:
        where += " and level in ('warning', 'error')"
    with _reader() as db:
        if db is None:
            return []
        rows = db.execute("select id, payload from events" + where + " order by id asc limit ?",
                          [*values, limit]).fetchall()
        return [json.loads(row["payload"]) | {"id": row["id"]} for row in rows]


def history():
    with _reader() as db:
        if db is not None:
            where, values = _conditions({})
            for row in db.execute("select id, payload from events" + where + " order by id", values):
                yield json.loads(row["payload"]) | {"id": row["id"]}
