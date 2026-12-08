"""Shared search over elements: Harrier vectors on the CPU, and full-text, merged by rank. Both memories use it."""
import os
import re
import sys
import time
from collections.abc import Callable

import httpx
from psycopg import Connection

from classeur import telemetry
from classeur.db import apply_schema, connect, connect_admin, refuse_default_worker_secrets, set_team
from classeur.embed_check import embed_server
from classeur.readers.sheets import _is_value

# Harrier's `web_search_query` prompt. Questions get it; stored text gets none, as Harrier was trained.
QUERY_INSTRUCTION = "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: "
# ponytail: a cut text's tail is found by full-text search only; split long tables if probes miss them.
EMBED_CHARS = 6000  # stays under the embed server's 4,096-token window; 13 tables are longer
EMBED_URL = os.environ.get("EMBED_URL", "http://embed").rstrip("/")
QUERY_EMBED_TIMEOUT_S = 15  # single-query cap for chat/search; backfill keeps embed_server's 300 s batch timeout
EMBED_REQUEST_CHARS = 2000  # text per backfill request: a question queued behind one waits a few seconds at most
_FORMULA = re.compile(r"\s*\(=.*?\)(?=:|$)")  # "-64813.43 (=B103-B114)", "2023-02-01 (=EOMONTH(B5,0)+1): 0"
RETRY_S = 30  # the watcher's wait after the embed server fails
_EMBED_ERROR_COOLDOWN_S = 300
_last_embed_error: tuple[float, str] | None = None


_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "de", "des", "du", "en", "et", "for", "from",
    "in", "is", "it", "la", "le", "les", "of", "on", "or", "per", "the", "to", "un", "une", "vs", "with",
})


def _prepare_for_embed(text: str) -> str:
    """Collapses Docling's multi-space table padding before EMBED_CHARS so bottom total rows stay inside the window."""
    return re.sub(r"[ \t]{2,}", " ", text)[:EMBED_CHARS]


def embed(texts: list[str], *, query: bool = False, url: str | None = None, timeout: float | None = None,
          batch_size: int = 32) -> list[list[float]]:
    """Vectors from the CPU embed server, or from `url` (a rented GPU's embedder through its tunnel), `batch_size`
    texts a request."""
    prefix = QUERY_INSTRUCTION if query else ""
    timeout = timeout or (QUERY_EMBED_TIMEOUT_S if query else None)
    kw = {"timeout": timeout} if timeout else {}
    return embed_server(url or EMBED_URL, [prefix + (t[:EMBED_CHARS] if query else _prepare_for_embed(t)) for t in texts],
                        batch_size=batch_size, **kw)


def embed_text(kind: str, text: str, locator: dict | None) -> str:
    """What an element's vector is made from. A spreadsheet row keeps its words only (sheet, labels, text cells):
    its numbers and formulas tell the model nothing, cost it ~20x the time, and SQL reads them anyway.
    '' for a row without words: it gets no vector and is found by full text."""
    if kind != "row":
        return text
    words = []
    for cell in text.split(" | "):
        cell = _FORMULA.sub("", cell).strip()
        value = cell.rsplit(": ", 1)[-1].strip()  # "Header: value" in a table with a header row
        if value and not _is_value(value):
            words.append(cell)
    sheet = (locator or {}).get("sheet")
    return " | ".join([sheet, *words] if sheet and words else words)


def _by_size(items: list[tuple[int, str]], limit: int = EMBED_REQUEST_CHARS):
    """(key, text) pairs in requests of about `limit` characters, so a question never waits long behind one."""
    chunk, size = [], 0
    for item in items:
        if chunk and size + len(item[1]) > limit:
            yield chunk
            chunk, size = [], 0
        chunk.append(item)
        size += len(item[1])
    if chunk:
        yield chunk


_REUSE = """
update elements e set embedding = s.embedding, embed_key = s.embed_key
from unnest(%s::bigint[], %s::text[]) as k(id, text)
cross join lateral (select embedding, embed_key from elements
                    where embed_key = md5(k.text) and embedding is not null limit 1) s
where e.id = k.id
returning e.id
"""


def backfill(conn: Connection, batch: int = 32, *, embed_fn: Callable = embed, until: float | None = None,
             request_chars: int = EMBED_REQUEST_CHARS) -> int:
    """Vectors for this team's elements: text first and spreadsheet rows last, so one big workbook never keeps a PDF
    out of search for hours. A row without words is marked `embed_skip` instead. A text the team already has a vector
    for (the same template every day) reuses it; the row rules keep that inside the team. Each batch stays locked
    while it is embedded (skip locked), so the CPU worker and a rented GPU share one backlog and never embed the same
    rows twice. `until` (time.monotonic()) ends the round early, after the batch in hand. A GPU passes a big `batch`
    and `request_chars`: the CPU's small requests, sent one by one through a tunnel, held it to ~11 texts a second."""
    done = 0
    for sheet_rows in (False, True):
        last = 0
        while until is None or time.monotonic() < until:
            with conn.transaction():
                found = conn.execute(
                    """select id, kind, text, locator from elements
                       where embedding is null and not embed_skip and btrim(text) <> '' and (kind = 'row') = %s
                         and id > %s
                       order by id limit %s for update skip locked""", [sheet_rows, last, batch]).fetchall()
                if not found:
                    break
                last = found[-1]["id"]
                texts = [(r["id"], embed_text(r["kind"], r["text"], r["locator"])) for r in found]
                if skip := [i for i, t in texts if not t]:
                    conn.execute("update elements set embed_skip = true where id = any(%s)", [skip])
                texts = [(i, t) for i, t in texts if t]
                reused = {r["id"] for r in conn.execute(_REUSE, [[i for i, _ in texts], [t for _, t in texts]])}
                new: dict[str, list[int]] = {}  # each new text once, for every element that has it
                for i, t in texts:
                    if i not in reused:
                        new.setdefault(t, []).append(i)
                for chunk in _by_size([(ids, t) for t, ids in new.items()], request_chars):
                    rows = [(i, t, str(vec)) for (ids, t), vec in zip(chunk, embed_fn([t for _, t in chunk]), strict=True)
                            for i in ids]
                    conn.execute("""update elements e set embedding = v.vec::vector, embed_key = md5(v.text)
                                    from unnest(%s::bigint[], %s::text[], %s::text[]) as v(id, text, vec)
                                    where e.id = v.id""", [list(c) for c in zip(*rows)])
                done += len(texts)
    return done


def backfill_teams(conn: Connection, **kw) -> int:
    """`backfill` for every team that has elements without a vector, one team at a time on this connection."""
    done = 0
    for row in conn.execute("select team from teams_with_unembedded() as team").fetchall():
        set_team(conn, row["team"])
        done += backfill(conn, **kw)
    return done


def embed_new(conn: Connection) -> float:
    """One round of `watch`: embeds every element still without a vector. Returns the seconds to wait."""
    # ponytail: one element the server always rejects stalls the rest; embed one by one and skip it if that happens.
    global _last_embed_error
    started = time.monotonic()
    try:
        n = backfill_teams(conn)
        if _last_embed_error is not None:
            _last_embed_error = None
            telemetry.record("embed.recovered")
        if n:
            telemetry.record("embed.finished", elements=n, elapsed_ms=telemetry.elapsed_ms(started))
            print(f"embed: {n} element(s) embedded", flush=True)
        return 1
    except httpx.HTTPError as e:
        extra: dict = {}
        if isinstance(e, httpx.HTTPStatusError):
            extra["status"] = e.response.status_code
            if detail := " ".join(e.response.text.split())[:300]:
                extra["detail"] = detail
        err = f"{type(e).__name__}: {extra.get('detail') or e}"
        now = time.monotonic()
        if _last_embed_error is None or _last_embed_error[1] != err or now - _last_embed_error[0] >= _EMBED_ERROR_COOLDOWN_S:
            telemetry.record_exception("embed.error", e, level="warning", retry_in_s=RETRY_S,
                                       elapsed_ms=telemetry.elapsed_ms(started), **extra)
            _last_embed_error = (now, err)
        print(f"embed: the embed server failed ({type(e).__name__}); retrying in {RETRY_S} s", flush=True)
        return RETRY_S


def watch() -> None:
    """Gives every new element its vector (parse, OCR or a re-read), so a new upload is searchable on its own."""
    try:
        refuse_default_worker_secrets()
        if os.environ.get("DATABASE_ADMIN_URL"):
            with connect_admin() as admin:
                apply_schema(admin)
        with connect(application_name="embed-worker") as conn:
            telemetry.record("worker.started", worker="embed", stage="embed")
            while True:
                time.sleep(embed_new(conn))
    except Exception as exc:
        telemetry.record_exception("worker.crashed", exc, stage="embed", worker="embed")
        raise


_SEARCH = """
with tq as (
  select coalesce(array_agg(to_tsquery('simple', w)), array[]::tsquery[]) as arr
  from unnest(%(terms)s::text[]) as w
), kw as (
  select id,
         row_number() over (
           order by (select count(*) from unnest(tq.arr) t where tsv @@ t) desc,
                    ts_rank(tsv, q, 1) desc,
                    id
         ) as r
  from elements, to_tsquery('simple', %(q)s) q, tq
  where tsv @@ q and (%(docs)s::bigint[] is null or document_id = any(%(docs)s::bigint[]))
  order by r limit 50
), vec as (
  select id, rank() over (order by embedding <=> %(v)s::vector) as r
  from elements where embedding is not null and (%(docs)s::bigint[] is null or document_id = any(%(docs)s::bigint[]))
  order by embedding <=> %(v)s::vector, id limit 50
)
select e.id, e.document_id, e.page, e.locator, e.kind, e.text, sum(1.0 / (60 + x.r))::float as score
from (select * from kw union all select * from vec) x join elements e using (id)
group by e.id order by score desc, e.id limit %(k)s
"""


def search(conn: Connection, query: str, vector: list[float], k: int = 10,
           document_ids: list[int] | None = None) -> list[dict]:
    """Best first: top 50 by distinct-term-coverage full-text rank and top 50 by meaning, merged by RRF (k=60).
    `document_ids` limits both sides to those documents."""
    words = list(dict.fromkeys(re.findall(r"\w+", query.lower())))
    content = [w for w in words if len(w) > 1 and w not in _STOPWORDS] or words
    # No words: to_tsquery('simple', '') is an empty query that matches nothing, so only the meaning side ranks.
    return conn.execute(
        _SEARCH,
        {"q": " | ".join(content), "terms": content, "v": str(vector), "k": k, "docs": document_ids},
    ).fetchall()


def main(argv: list[str]) -> int:
    if argv == ["watch"]:
        watch()
    if argv != ["backfill"]:
        print("usage: python -m classeur.search backfill|watch", file=sys.stderr)
        return 2
    t0 = time.perf_counter()
    with connect_admin() as admin:
        apply_schema(admin)  # e.g. a copy restored from before teams
    with connect() as conn:
        n = backfill_teams(conn)
    print(f"embedded {n} elements in {time.perf_counter() - t0:.1f} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
