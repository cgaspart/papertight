"""The chat agent's tools. Its SQL runs under its team's restricted login (schema.sql, db.agent_role), never the
app's."""
import asyncio
import re
import threading
from dataclasses import dataclass, field

import psycopg
from psycopg import Connection

from classeur import search
from classeur.corrections import (CorrectionError, propose_confirm_payment, propose_correct_record,
                                  propose_merge_entities, propose_retract_fact, propose_state_fact)
from classeur.db import agent_dsn
from classeur.extraction import one_line

SQL_DEADLINE_S = 5.0
MAX_ROWS = 200
MAX_CHARS = 12_000

_INT_TYPE_CODES = {20, 21, 23, 1005, 1007, 1016}  # int8, int2, int4, and their arrays
_SQL_DOC_COLS = {("documents", "id"), ("documents", "parent_id"), ("elements", "document_id"), ("records", "document_id"),
                 ("invoice_payments", "document_id"), ("payment_evidence", "document_id")}
_SQL_ELEM_COLS = {("elements", "id"), ("records", "sources"), ("facts", "source"), ("current_facts", "source"),
                  ("links", "source")}
_COMPUTED_DOC_NAMES = {"document_id", "document_ids", "doc_id", "doc_ids", "parent_id", "doc", "docs", "documents"}
_COMPUTED_ELEM_NAMES = {"element_id", "element_ids", "elem_id", "elem_ids", "elem", "elems", "source", "sources", "src",
                        "elements", "unnest"}
_COMPUTED_EITHER_NAMES = {"id", "ids", "array_agg"}


def open_agent_connection(team: int) -> psycopg.Connection:
    conn = psycopg.connect(agent_dsn(team), connect_timeout=5)
    conn.read_only = True
    return conn


def agent_columns(conn: psycopg.Connection) -> dict[tuple[int, int], tuple[str, str]]:
    """Map (view OID, column number) -> (view name, column name) for the agent's schema."""
    with conn.transaction():
        rows = conn.execute(
            """select c.oid, c.relname, a.attnum, a.attname
               from pg_class c
               join pg_namespace n on n.oid = c.relnamespace
               join pg_attribute a on a.attrelid = c.oid
               where n.nspname = current_schema() and a.attnum > 0 and not a.attisdropped"""
        ).fetchall()
    return {(r[0], r[2]): (r[1], r[3]) for r in rows}


def _cut(text: str) -> str:
    return text if len(text) <= MAX_CHARS else f"{text[:MAX_CHARS]}\n(cut at {MAX_CHARS:,} characters)"


@dataclass
class ToolResult:
    text: str                                               # what the model reads
    summary: str                                            # one line for the page, e.g. "10 hits"
    elements: dict[int, int] = field(default_factory=dict)  # citable element id -> its document id
    documents: set[int] = field(default_factory=set)        # citable document ids
    element_ids: set[int] = field(default_factory=set)      # citable element ids whose document_id isn't known yet (sql)
    proposal: dict | None = None                            # server-stored correction proposal card for /chat
    file: dict | None = None                                # a file made for the user (exports.make): its card
    chart: dict | None = None                               # a chart or tiles payload for /chat (charts.run_tool)


def _col_kind(col, ftable: tuple[int, int], col_map: dict[tuple[int, int], tuple[str, str]]) -> str | None:
    if col.type_code not in _INT_TYPE_CODES:
        return None
    if ftable[0]:
        target = col_map.get(ftable)
        if target in _SQL_DOC_COLS:
            return "d"
        if target in _SQL_ELEM_COLS:
            return "e"
        return None
    name = col.name.lower()
    if name in _COMPUTED_DOC_NAMES:
        return "d"
    if name in _COMPUTED_ELEM_NAMES:
        return "e"
    if name in _COMPUTED_EITHER_NAMES:
        return "both"
    return None


def _visible_ints(value, cell: str, remaining: int) -> list[int]:
    """Integer ids whose complete text survived before MAX_CHARS."""
    if remaining <= 0:
        return []
    if type(value) is int:
        return [value] if len(cell) <= remaining else []
    if isinstance(value, list):
        if len(cell) <= remaining:
            return [x for x in value if type(x) is int]
        # Truncated list representation like "[1, 2, 345" -> only keep numbers terminated by "," or "]".
        cut = cell[:remaining]
        end = max(cut.rfind(","), cut.rfind("]"))
        return [int(n) for n in re.findall(r"-?\d+", cut[:end])] if end > 0 else []
    return []


_READS = re.compile(r"(select|with|values|table)\b", re.I)


def reads_only(query: str) -> bool:
    """True when the statement's first keyword, after white space, comments and opening brackets, is select, with,
    values or table. The database can't give this guard: EXPLAIN plans from statistics over the whole table, so its
    row estimates would count other teams' rows."""
    i, n = 0, len(query)
    while i < n:
        if query[i] in " \t\n\r\f\v(":
            i += 1
        elif query.startswith("--", i):
            while i < n and query[i] not in "\n\r":
                i += 1
        elif query.startswith("/*", i):  # Postgres comments nest: /* /* */ still a comment */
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


def sql_tool(conn: psycopg.Connection, query: str, *, col_map: dict[tuple[int, int], tuple[str, str]] | None = None,
             deadline: float | None = None) -> ToolResult:
    """One statement, read-only, cancelled after `deadline`; returns text plus only the doc/element ids shown."""
    if not reads_only(query):
        return ToolResult("error: only a statement that starts with select, with, values or table runs here", "error")
    limit = SQL_DEADLINE_S if deadline is None else deadline
    # The role's statement_timeout is a backstop only: the session itself could change it.
    timer = threading.Timer(limit, conn.cancel_safe)
    timer.start()
    try:
        with conn.transaction():
            # stream() sends one prepared statement, which Postgres refuses to chain with `;`, and lets us stop at the
            # cap: fetchmany() would first load the whole result into the app (300,000 rows: +593 MB).
            cur = conn.cursor()
            rows, ftables = [], None
            for row in cur.stream(query):
                if ftables is None and cur.description and cur.pgresult:
                    ftables = [(cur.pgresult.ftable(i), cur.pgresult.ftablecol(i)) for i in range(len(cur.description))]
                rows.append(row)
                if len(rows) > MAX_ROWS:
                    break
            desc = list(cur.description or [])
    except psycopg.errors.QueryCanceled:
        return ToolResult(f"error: the query took longer than {limit:g} s and was cancelled", "error")
    except psycopg.Error as e:
        if "multiple commands" in str(e):  # "select …; select …": the model reads this and splits them
            return ToolResult("error: one statement per sql call. Send each query as its own sql call; several calls "
                              "can go in one reply.", "error")
        return ToolResult(f"error: {e.diag.message_primary or e}", "error")
    finally:
        timer.cancel()
    names = [c.name for c in desc]
    if col_map is None and ftables and any(oid for oid, _ in ftables):
        col_map = agent_columns(conn)
    kinds = [_col_kind(c, ft, col_map or {}) for c, ft in zip(desc, ftables or [(0, 0)] * len(desc), strict=True)]
    lines = [" | ".join(names)] if names else []
    documents, element_ids = set(), set()
    pos = len(lines[0]) + 1 if lines else 0
    for row in rows[:MAX_ROWS]:
        cells = ["" if v is None else str(v) for v in row]
        line = " | ".join(cells)
        lines.append(line)
        if pos < MAX_CHARS:
            cell_pos = pos
            for value, cell, kind in zip(row, cells, kinds, strict=True):
                if kind and cell_pos < MAX_CHARS:
                    ids = _visible_ints(value, cell, MAX_CHARS - cell_pos)
                    if kind in ("d", "both"):
                        documents.update(ids)
                    if kind in ("e", "both"):
                        element_ids.update(ids)
                cell_pos += len(cell) + 3
        pos += len(line) + 1
    n = len(rows)
    footer = f"(cut at {MAX_ROWS} rows)" if n > MAX_ROWS else "(1 row)" if n == 1 else f"({n} rows)"
    lines.append(footer)
    return ToolResult(_cut("\n".join(lines)), footer.strip("()"), documents=documents, element_ids=element_ids)


def run_sql(conn: psycopg.Connection, query: str) -> str:
    """One statement, read-only, cancelled after SQL_DEADLINE_S; a database error comes back as text, never raised."""
    return sql_tool(conn, query).text


def _count(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _clamp(value, low: int, high: int) -> int:
    return max(low, min(int(value), high))


_SNIPPET_STOP = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "de", "des", "du", "en", "et", "for", "from",
    "in", "is", "it", "la", "le", "les", "of", "on", "or", "per", "the", "to", "un", "une", "vs", "with",
})


def _loc(e: dict) -> str:
    if e.get("page"):
        return f" p{e['page']}"
    loc = e.get("locator") or {}
    if isinstance(loc, dict):
        sheet, row = loc.get("sheet"), loc.get("row")
        if sheet and row is not None:
            return f" {sheet}!r{row}"
        if sheet:
            return f" {sheet}"
        if row is not None:
            return f" r{row}"
    return ""


def _header(e: dict, filename: str) -> str:
    return f"[e{e['id']}] d{e['document_id']} {filename}{_loc(e)} {e['kind']}: "


def _line(e: dict, filename: str, text: str) -> str:
    return _header(e, filename) + text


def _snippet(text: str, query: str, limit: int = 300) -> str:
    """Returns a `limit`-char snippet, centered around the best query-term cluster when the match sits past the start."""
    flat = one_line(text)
    if len(flat) <= limit:
        return flat
    words = list(dict.fromkeys(re.findall(r"\w+", query.lower())))
    terms = [w for w in words if len(w) > 1 and w not in _SNIPPET_STOP] or words
    if not terms:
        return flat[:limit]
    low = flat.lower()
    # Find all match positions (weighted slightly toward longer, more specific terms).
    hits: list[tuple[int, str]] = []
    for term in terms:
        pos = low.find(term)
        while pos != -1:
            hits.append((pos, term))
            pos = low.find(term, pos + len(term))
    if not hits:
        return flat[:limit]
    hits.sort(key=lambda h: h[0])
    # Pick the window of width `limit - 2` containing the most distinct terms (tiebreak: earliest).
    best_score, best_pos = (-1, -1), 0
    for i, (start_pos, _) in enumerate(hits):
        seen: set[str] = set()
        for j in range(i, len(hits)):
            if hits[j][0] - start_pos > limit - 40:
                break
            seen.add(hits[j][1])
        score = (len(seen), sum(len(t) for t in seen))
        if score > best_score:
            best_score, best_pos = score, start_pos
    if best_pos < 60:
        return flat[:limit]
    win_start = max(0, best_pos - 60)
    avail = limit - (1 if win_start > 0 else 0)
    win_end = min(len(flat), win_start + avail)
    if win_end < len(flat):
        win_end = max(win_start, win_end - 1)
    prefix = "…" if win_start > 0 else ""
    suffix = "…" if win_end < len(flat) else ""
    return f"{prefix}{flat[win_start:win_end]}{suffix}"


def _filenames(conn: Connection, ids: set[int]) -> dict[int, str]:
    rows = conn.execute("select id, filename from documents where id = any(%s)", [list(ids)]).fetchall()
    return {r["id"]: r["filename"] for r in rows}


def _search_docs(document_ids: list[int] | None) -> list[int] | None:
    if document_ids is not None and not isinstance(document_ids, list):
        raise TypeError("document_ids must be a list of integers")
    return [int(d) for d in document_ids] if document_ids is not None else None


def search_tool(conn: Connection, query: str, document_ids: list[int] | None = None, k: int = 10, *,
                vector: list[float] | None = None) -> ToolResult:
    docs = _search_docs(document_ids)
    vec = search.embed([query], query=True)[0] if vector is None else vector
    hits = search.search(conn, query, vec, k=_clamp(k, 1, 25), document_ids=docs)
    names = _filenames(conn, {h["document_id"] for h in hits})
    lines = [_line(h, names.get(h["document_id"], "?"), _snippet(h["text"], query)) for h in hits]
    return ToolResult("\n".join(lines) or "no hits", _count(len(hits), "hit"),
                      elements={h["id"]: h["document_id"] for h in hits}, documents={h["document_id"] for h in hits})


async def search_tool_async(conn: Connection, query: str, document_ids: list[int] | None = None,
                            k: int = 10) -> ToolResult:
    """Embed before touching `conn`, so a timeout during embed never races on `conn`."""
    docs = _search_docs(document_ids)
    vector = (await asyncio.to_thread(search.embed, [query], query=True))[0]
    return await asyncio.to_thread(search_tool, conn, query, docs, k, vector=vector)


def open_tool(conn: Connection, element_id: int, around: int = 5) -> ToolResult:
    n = _clamp(around, 0, 20)
    target = conn.execute("select document_id from elements where id = %s", [int(element_id)]).fetchone()
    if target is None:
        return ToolResult(f"error: there is no element {element_id}", "not found")
    rows = conn.execute(
        """(select id, document_id, page, locator, kind, text from elements where document_id = %(d)s and id < %(id)s
            order by id desc limit %(n)s)
           union all
           (select id, document_id, page, locator, kind, text from elements where document_id = %(d)s and id >= %(id)s
            order by id limit %(n)s + 1)
           order by id""", {"d": target["document_id"], "id": int(element_id), "n": n}).fetchall()
    name = _filenames(conn, {target["document_id"]}).get(target["document_id"], "?")
    formatted = []
    target_idx = 0
    for idx, r in enumerate(rows):
        if r["id"] == int(element_id):
            target_idx = idx
        prefix = ("> " if r["id"] == int(element_id) else "") + _header(r, name)
        body = one_line(r["text"])
        formatted.append((r, prefix, body, prefix + body))

    # Build the character-budgeted window outward from `element_id` so large preceding pages never chop off the target.
    target_line_len = len(formatted[target_idx][3]) + 1
    chosen = {target_idx}
    used = target_line_len
    before_chars = 0
    max_before = max(0, MAX_CHARS - min(target_line_len, 2500))
    for step in range(1, len(formatted)):
        if used >= MAX_CHARS:
            break
        left = target_idx - step
        if left >= 0:
            llen = len(formatted[left][3]) + 1
            if before_chars + llen <= max_before:
                chosen.add(left)
                used += llen
                before_chars += llen
        right = target_idx + step
        if right < len(formatted) and used < MAX_CHARS:
            rlen = len(formatted[right][3]) + 1
            chosen.add(right)
            used += rlen

    lines, shown_elements, pos = [], {}, 0
    for idx in sorted(chosen):
        r, prefix, body, line = formatted[idx]
        lines.append(line)
        if pos < MAX_CHARS and (pos + len(prefix) < MAX_CHARS or (not body and pos + len(prefix) <= MAX_CHARS)):
            shown_elements[r["id"]] = r["document_id"]
        pos += len(line) + 1
    shown_docs = {target["document_id"]} if shown_elements else set()
    return ToolResult(_cut("\n".join(lines)), f"{_count(len(shown_elements), 'element')} around e{element_id}",
                      elements=shown_elements, documents=shown_docs)


TABLES = ["documents", "elements", "entities", "records", "facts", "links", "current_facts",
          "invoice_payments", "payment_evidence"]
CORRECTION_TOOLS = frozenset({"correct_record", "state_fact", "retract_fact", "merge_entities", "confirm_payment"})


def correction_tool(conn: Connection, name: str, *, evidence: str, **args) -> ToolResult:
    """Validates and creates a pending correction proposal; never mutates Memory A until the user clicks Apply."""
    if "evidence" in args:
        return ToolResult("error: unexpected argument 'evidence'", "error")
    proposers = {
        "correct_record": propose_correct_record,
        "state_fact": propose_state_fact,
        "retract_fact": propose_retract_fact,
        "merge_entities": propose_merge_entities,
        "confirm_payment": propose_confirm_payment,
    }
    fn = proposers.get(name)
    if fn is None:
        return ToolResult(f"error: there is no tool named {name!r}", "error")
    try:
        card = fn(conn, evidence=evidence, **args)
    except (CorrectionError, TypeError, ValueError) as e:
        return ToolResult(f"error: {e}", "error")
    return ToolResult(
        f"Proposal #{card['id']} created ({card['title']}). Pending user approval. It has NOT been applied yet. "
        f"Ask the user to review the Apply card and click Apply.",
        f"proposal #{card['id']}",
        proposal=card,
    )


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required}}}


def tools_for(*, allow_corrections: bool = False) -> list[dict]:
    tools = [
        _tool("sql", f"Run one read-only Postgres query (a single statement, no `;` between queries: make one sql "
                     f"call per query) on these tables: {', '.join(TABLES)}. Every number in "
                     f"your answer comes from here. At most {MAX_ROWS} rows come back; it stops after "
                     f"{SQL_DEADLINE_S:g} s.", {"query": {"type": "string"}}, ["query"]),
        _tool("search", "Search document elements by keywords and meaning. Use your own words in the document's "
                        "language. Optionally only inside some documents (find their ids with sql first).",
              {"query": {"type": "string"}, "document_ids": {"type": "array", "items": {"type": "integer"}},
               "k": {"type": "integer", "description": "how many hits, 1–25 (default 10)"}}, ["query"]),
        _tool("open", "Read an element with the elements around it in its document (table rows, nearby lines).",
              {"element_id": {"type": "integer"},
               "around": {"type": "integer", "description": "elements before and after, 0–20 (default 5)"}},
              ["element_id"]),
    ]
    if allow_corrections:
        tools.extend([
            _tool("correct_record",
                  "Propose a correction to allowlisted fields of a Memory A record (requires user Apply). "
                  "Inspect the record via sql first. Only pass fields you want to change.",
                  {"record_id": {"type": "integer"},
                   "occurred_at": {"type": ["string", "null"], "description": "ISO 8601 date/datetime, or null"},
                   "direction": {"type": ["string", "null"], "enum": ["sent", "received", None]},
                   "counterparty_id": {"type": ["integer", "null"], "description": "existing entities.id, or null"},
                   "own_entity_id": {"type": ["integer", "null"],
                                     "description": "which of the user's own companies the record is for: an "
                                                    "entities.id with is_me = true, or null"},
                   "amount_net": {"type": ["number", "null"]},
                   "amount_tax": {"type": ["number", "null"]},
                   "amount_gross": {"type": ["number", "null"]},
                   "currency": {"type": ["string", "null"], "description": "3-letter ISO currency code"}},
                  ["record_id"]),
            _tool("state_fact",
                  "Propose adding a new dated fact about an existing entity (append-only; requires user Apply). "
                  "Inspect entities via sql first.",
                  {"subject_id": {"type": "integer"},
                   "predicate": {"type": "string", "description": "short snake_case predicate"},
                   "title": {"type": ["string", "null"],
                             "description": "short headline in sentence case for Coming up (optional)"},
                   "value": {"type": "string", "description": "the fact description in plain words"},
                   "object_id": {"type": ["integer", "null"]},
                   "happens_at": {"type": ["string", "null"], "description": "ISO 8601 date the fact is about"},
                   "stated_at": {"type": ["string", "null"], "description": "ISO 8601 date stated (defaults to now)"}},
                  ["subject_id", "predicate", "value"]),
            _tool("retract_fact",
                  "Propose retracting an incorrect fact from facts/current_facts (requires user Apply). "
                  "Inspect facts via sql first.",
                  {"fact_id": {"type": "integer"}},
                  ["fact_id"]),
            _tool("merge_entities",
                  "Propose merging a duplicate non-is_me entity (source_entity_id) into a surviving non-is_me entity "
                  "(target_entity_id). Requires user Apply. Never use for the user's own entities (use /me).",
                  {"source_entity_id": {"type": "integer", "description": "duplicate entity id to absorb"},
                   "target_entity_id": {"type": "integer", "description": "surviving entity id to keep"}},
                  ["source_entity_id", "target_entity_id"]),
            _tool("confirm_payment",
                  "Propose confirming that a bank_line record pays an invoice or receipt record (writes to "
                  "payment_confirmations on user Apply and teaches future matching). Inspect both records via sql "
                  "first. Always use this instead of state_fact when the user confirms a payment match.",
                  {"invoice_id": {"type": "integer", "description": "records.id of the invoice or receipt"},
                   "bank_line_id": {"type": "integer", "description": "records.id of the bank_line transaction"},
                   "amount": {"type": ["number", "null"],
                              "description": "optional amount applied in the invoice's currency; omit or null to "
                                             "settle the full open balance (or the available bank line amount)"}},
                  ["invoice_id", "bank_line_id"]),
        ])
    return tools
