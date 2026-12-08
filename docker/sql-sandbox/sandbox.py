"""sql-sandbox: one team's read-only SQL over a DuckDB copy of its data, each query in a worker process killed at its
deadline. It holds no database login and no key, only the bearer the app sends, and its network reaches only the app.

POST /snapshot {team_id, version, tables: {name: {columns: {col: duckdb type}, rows: [{col: value}]}}} saves the copy.
POST /query {team_id, version, query, timeout_ms, memory_mb} answers {"text": ...}, plus "reason" (timeout or oom)
when the query was stopped; 409 when there is no copy of that version, 429 when busy.
python -I sandbox.py --worker runs one query: {path, query, memory_mb} on stdin, {"text": ...} on stdout."""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import resource
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import duckdb
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

MAX_ROWS = 200
MAX_CHARS = 12_000
MAX_SNAPSHOT_BYTES = 64 << 20
CACHE_BYTES = 200 * 1024 * 1024
IDLE_S = 10 * 60
QUERIES_AT_ONCE = 2
# A worker's whole address space. DuckDB's memory_limit leaves a big string outside its buffer pool, so without this
# one query could fill the container's 512 MB and the kernel would kill the largest process: maybe the service.
# The worker starts at about 110 MB of it: one malloc arena (each extra one reserves 64 MB) and one DuckDB thread of
# each kind (else up to four per CPU the host shows, each with an 8 MB stack).
WORKER_ADDRESS_SPACE = 256 << 20
WORKER_ENV = {"MALLOC_ARENA_MAX": "1"}  # and nothing else: the query never sees the bearer
REFUSED = "error: only one read-only statement (select, with, values, table or from) runs here"
STOPPED = "error: query exceeded time or memory limit"
SETTINGS = ("LOAD json", "SET threads = 1", "SET memory_limit = '{memory_mb}MB'", "SET max_temp_directory_size = '0B'",
            "SET enable_external_access = false", "SET autoload_known_extensions = false",
            "SET autoinstall_known_extensions = false", "SET allow_community_extensions = false",
            "SET lock_configuration = true")
NAME = re.compile(r"[a-z_][a-z0-9_]*")
TYPE = re.compile(r"(BIGINT|INTEGER|VARCHAR|BOOLEAN|DOUBLE|JSON|DATE|TIMESTAMPTZ|DECIMAL\(\d{1,2},\d{1,2}\))(\[\])?")
_READS = re.compile(r"(select|with|values|table|from)\b", re.I)


def reads_only(query: str) -> bool:
    """True when the first keyword, after white space, comments (DuckDB's nest, as Postgres's do) and opening
    brackets, is select, with, values, table or from, and no `;` follows but trailing ones."""
    # ponytail: a `;` inside a string literal is refused too; a tokenizer would let `select ';'` through
    if ";" in query.rstrip().rstrip(";"):
        return False
    i, n = 0, len(query)
    while i < n:
        if query[i] in " \t\n\r\f\v(":
            i += 1
        elif query.startswith("--", i):
            while i < n and query[i] not in "\n\r":
                i += 1
        elif query.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if query.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif query.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        else:
            break
    return bool(_READS.match(query, i))


def _cache() -> Path:
    return Path(os.environ.get("SANDBOX_CACHE", "/cache"))


# The worker: a process of its own per query, so a kill at the deadline frees its CPU and memory at once.

def _table(names: list[str], rows: list[tuple]) -> str:
    """As the chat's sql tool: a header line, one line per row, then how many rows."""
    lines = [" | ".join(names)] if names else []
    lines += [" | ".join("" if v is None else str(v) for v in row) for row in rows[:MAX_ROWS]]
    n = len(rows)
    lines.append(f"(cut at {MAX_ROWS} rows)" if n > MAX_ROWS else "(1 row)" if n == 1 else f"({n} rows)")
    text = "\n".join(lines)
    return text if len(text) <= MAX_CHARS else f"{text[:MAX_CHARS]}\n(cut at {MAX_CHARS:,} characters)"


def worker() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (WORKER_ADDRESS_SPACE, WORKER_ADDRESS_SPACE))
    job = json.load(sys.stdin)
    try:
        conn = duckdb.connect(job["path"], read_only=True, config={"threads": 1, "async_threads": 1})
        for line in SETTINGS:
            conn.execute(line.format(memory_mb=int(job["memory_mb"])))
        cur = conn.execute(job["query"])
        rows = cur.fetchmany(MAX_ROWS + 1)
        answer = {"text": _table([d[0] for d in cur.description or []], rows)}
    except duckdb.OutOfMemoryException:
        answer = {"text": STOPPED, "reason": "oom"}
    except duckdb.Error as e:
        answer = {"text": "error: " + (str(e).splitlines() or [type(e).__name__])[0]}
    print(json.dumps(answer))


# Snapshots: one DuckDB file per team, named after the team's data version, kept in RAM (the tmpfs at /cache).

_build_lock = asyncio.Lock()


def _evict() -> None:
    """Drops the copies unused for IDLE_S, then the least recently used ones until the rest fit in CACHE_BYTES."""
    files = sorted(((p.stat(), p) for p in _cache().glob("t*_v*.duckdb")), key=lambda f: f[0].st_mtime, reverse=True)
    kept, now = 0, time.time()
    for stat, path in files:
        kept += stat.st_size
        if now - stat.st_mtime > IDLE_S or kept > CACHE_BYTES:
            path.unlink(missing_ok=True)


def _build(raw: bytes) -> None:
    """Writes each table's rows to a JSON file DuckDB reads with the types the app sent, in a .tmp file renamed when
    complete, then drops the team's older versions."""
    # ponytail: the whole body is parsed in memory (512 MB container); stream it per table if snapshots grow past ~50 MB
    body = json.loads(raw)
    team, version = int(body["team_id"]), int(body["version"])
    final = _cache() / f"t{team}_v{version}.duckdb"
    if final.exists():
        return
    tmp = final.with_name(final.name + ".tmp")
    tmp.unlink(missing_ok=True)
    try:
        with duckdb.connect(str(tmp)) as conn:
            for name, table in body["tables"].items():
                columns = table["columns"]
                names_ok = NAME.fullmatch(name) and all(NAME.fullmatch(c) for c in columns)
                if not (names_ok and all(TYPE.fullmatch(t) for t in columns.values())):
                    raise ValueError(f"refused table {name!r}")
                rows = _cache() / f"t{team}_v{version}.{name}.json"
                rows.write_text(json.dumps(table["rows"]))
                try:
                    types = ", ".join(f"'{c}': '{t}'" for c, t in columns.items())
                    conn.execute(f"create table \"{name}\" as select * from read_json(?, format = 'array', "
                                 f"columns = {{{types}}})", [str(rows)])
                finally:
                    rows.unlink()
        tmp.rename(final)
    finally:
        tmp.unlink(missing_ok=True)
    for old in _cache().glob(f"t{team}_v*.duckdb"):
        if (found := re.fullmatch(rf"t{team}_v(\d+)\.duckdb", old.name)) and int(found[1]) < version:
            old.unlink(missing_ok=True)
    _evict()


# The HTTP side.

_running: set[int] = set()  # teams with a query running


def _refused(request: Request) -> JSONResponse | None:
    secret = os.environ.get("SQL_SANDBOX_SECRET", "").strip()
    if not secret:
        if os.environ.get("SQL_SANDBOX_ALLOW_UNAUTH") == "1":
            return None
        return JSONResponse({"error": "unauthorized"}, 401)
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return JSONResponse({"error": "unauthorized"}, 401)
    sent = auth[len("Bearer "):].strip()
    if not hmac.compare_digest(sent.encode(), secret.encode()):
        return JSONResponse({"error": "unauthorized"}, 401)
    return None


async def snapshot(request: Request) -> JSONResponse:
    if refusal := _refused(request):
        return refusal
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > MAX_SNAPSHOT_BYTES:
            return JSONResponse({"error": "snapshot_too_large"}, 413)
    raw = bytes(buf)
    async with _build_lock:  # one build at a time: the container has one CPU, and two of one team would share a .tmp
        await asyncio.to_thread(_build, raw)
    return JSONResponse({"ok": True})


async def query(request: Request) -> JSONResponse:
    if refusal := _refused(request):
        return refusal
    job = await request.json()
    if not reads_only(job["query"]):
        return JSONResponse({"text": REFUSED})
    team = int(job["team_id"])
    path = _cache() / f"t{team}_v{int(job['version'])}.duckdb"
    try:
        os.utime(path)  # its last use, for _evict
    except FileNotFoundError:
        return JSONResponse({"error": "snapshot_missing"}, 409)
    if len(_running) >= QUERIES_AT_ONCE or team in _running:
        return JSONResponse({"error": "busy"}, 429)
    _running.add(team)
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", __file__, "--worker", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=WORKER_ENV)
        work = json.dumps({"path": str(path), "query": job["query"], "memory_mb": int(job["memory_mb"])}).encode()
        try:
            out, _ = await asyncio.wait_for(proc.communicate(work), int(job["timeout_ms"]) / 1000)
        except TimeoutError:
            proc.kill()  # SIGKILL: nothing to wait for, its memory comes back at once
            await proc.wait()
            return JSONResponse({"text": STOPPED, "reason": "timeout"})
    finally:
        _running.discard(team)
    if proc.returncode != 0:  # the kernel's OOM killer, or a crash
        return JSONResponse({"text": STOPPED, "reason": "oom"})
    return JSONResponse(json.loads(out))


async def _sweep() -> None:
    while True:
        await asyncio.sleep(60)
        async with _build_lock:  # builds and evictions delete files: one at a time
            await asyncio.to_thread(_evict)


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(_sweep())
    yield
    task.cancel()


app = Starlette(routes=[Route("/snapshot", snapshot, methods=["POST"]), Route("/query", query, methods=["POST"])],
                lifespan=lifespan)

if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    worker()
