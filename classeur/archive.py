"""Browse and count a team's top-level documents in document-date order."""
import re
from datetime import date
from html.parser import HTMLParser

from psycopg import Connection
from psycopg.types.json import Jsonb


_HTML_TABLE = re.compile(r"<table(?:\s|>|/)", re.IGNORECASE)
_MD_SEP_ROW = re.compile(r"^\s*\|?\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)*\|?\s*$")
_MD_BR = re.compile(r"<br\s*/?>", re.IGNORECASE)


class _TableTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0
        self.cells = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "template", "head"):
            self.hidden += 1
        elif self.hidden:
            return
        elif tag in ("td", "th"):
            if self.cells:
                self.parts.append(" | ")
            self.cells += 1
        elif tag == "tr":
            self.parts.append("\n")
            self.cells = 0
        elif tag in ("br", "p", "div", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template", "head"):
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in ("tr", "caption"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _table_plain_text(raw: str) -> str:
    """Turns an HTML or pipe table into a compact plain-text line for archive search excerpts."""
    if _HTML_TABLE.search(raw):
        parser = _TableTextParser()
        parser.feed(raw)
        parser.close()
        rows = [" ".join(line.split()) for line in "".join(parser.parts).splitlines()]
        rows = [row.strip(" |") for row in rows if row.strip(" |")]
        return " · ".join(rows)
    rows = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or ("|" in stripped and _MD_SEP_ROW.fullmatch(stripped)):
            continue
        if "|" in stripped:
            inner = stripped.removeprefix("|")
            if inner.endswith("|") and not inner.endswith(r"\|"):
                inner = inner[:-1]
            cells = [" ".join(_MD_BR.sub(" ", c).replace(r"\|", "|").split())
                     for c in re.split(r"(?<!\\)\|", inner)]
            row = " | ".join(c for c in cells if c)
            if row:
                rows.append(row)
        else:
            rows.append(" ".join(stripped.split()))
    return " · ".join(rows)


def _table_excerpt(raw: str, query: str, limit: int = 300) -> str:
    plain = _table_plain_text(raw)
    if not plain:
        return " ".join(raw.split())[:limit]
    if len(plain) <= limit:
        return plain
    words = list(dict.fromkeys(re.findall(r"\w+", query.lower())))
    tokens = [w for w in words if len(w) > 1] or words
    lower = plain.lower()
    starts = [m.start() for w in tokens for m in re.finditer(re.escape(w), lower)]
    best = 0
    if starts:
        best = max(
            starts,
            key=lambda p: (sum(1 for w in tokens if w in lower[max(0, p - 60):max(0, p - 60) + limit]), -p),
        )
    win_start = max(0, best - 60)
    if win_start > 0:
        space = plain.find(" ", win_start)
        if 0 < space < best:
            win_start = space + 1
    avail = limit - (1 if win_start > 0 else 0)
    win_end = min(len(plain), win_start + avail)
    if win_end < len(plain):
        win_end = max(win_start, win_end - 1)
        space = plain.rfind(" ", win_start, win_end)
        if space > win_start + 20:
            win_end = space
    prefix = "…" if win_start > 0 else ""
    suffix = "…" if win_end < len(plain) else ""
    return f"{prefix}{plain[win_start:win_end].strip()}{suffix}"


FOLDERS = {
    "Invoices": ("invoice", "credit_note"), "Quotes": ("quote",), "Statements": ("bank_statement", "statement"),
    "Contracts": ("contract",), "Receipts": ("receipt",), "Other": (),
}
_FOLDER_OF = {kind: name for name, kinds in FOLDERS.items() for kind in kinds}

# A bank line has its own transaction date and never supplies the type or date of its statement.
MAIN_RECORD = """left join lateral (select r.type, r.direction, r.occurred_at, r.amount_gross, r.currency,
                                           c.name as counterparty_name from records r left join entities c on c.id=r.counterparty
                                    where r.document_id = d.id and r.type <> 'bank_line'
                                    order by r.id limit 1) m on true"""
OPEN_JOB = """left join lateral (select j.stage, j.status, j.updated_at from jobs j
                                 where j.document_id = d.id and j.status in ('queued', 'running')
                                 order by j.id desc limit 1) j on true"""
DOCUMENT_COLUMNS = """d.id, d.filename, d.kind, d.status, d.method, d.error, d.created_at, d.parsed, d.progress,
                      (select count(*) from elements e where e.document_id = d.id) as elements, m.type, m.direction,
                      m.occurred_at, m.amount_gross, m.currency, m.counterparty_name,
                      j.stage as job_stage, j.status as job_status, j.updated_at as job_since"""

# Walk up only from matching files. UNION also terminates on a malformed cycle in imported parent links.
_SEARCH_ROOTS = """owners as (
                       select d.id, d.parent_id, h.element_id from archive_hits(%(q)s) h join documents d on d.id=h.document_id
                       union
                       select p.id, p.parent_id, o.element_id from owners o join documents p on p.id=o.parent_id
                   ), roots as (
                       select id, min(element_id) as element_id from owners where parent_id is null group by id
                   ),"""


def _cursor(value: str | None) -> tuple[date | None, int | None]:
    if value is None:
        return None, None
    match = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.([1-9][0-9]{0,18})", value)
    if match is None or int(match[2]) > 2**63 - 1:
        raise ValueError("Invalid archive cursor")
    try:
        return date.fromisoformat(match[1]), int(match[2])
    except ValueError as exc:
        raise ValueError("Invalid archive cursor") from exc


def page(conn: Connection, q: str, folder: str | None, year: int | None, month: int | None,
         cursor: str | None, limit: int) -> dict:
    if "\x00" in q:
        raise ValueError("A search cannot contain a null character")
    if folder is not None and folder not in FOLDERS:
        raise ValueError("Unknown archive folder")
    if month is not None and year is None:
        raise ValueError("Choose a year for this month")
    before_date, before_id = _cursor(cursor)
    search_join = "join roots h on h.id=d.id" if q else ""
    element_id = "h.element_id" if q else "null::bigint"
    # The facets and page share a snapshot. Only the displayed rows need element counts and job details.
    result = conn.execute(
        f"""with recursive {_SEARCH_ROOTS if q else ''} library as (
                select d.id, m.type, m.direction, m.occurred_at, m.amount_gross, m.currency, m.counterparty_name, {element_id} as element_id,
                       (coalesce(m.occurred_at, d.created_at) at time zone 'UTC')::date as archive_date,
                       case when m.occurred_at is null then 'upload' else 'document' end as date_source,
                       case when d.status = 'done' then coalesce(%(mapping)s::jsonb ->> m.type, 'Other') end as folder
                from documents d {search_join} {MAIN_RECORD} where d.parent_id is null
            ), filed as (
                select * from library where %(folder)s::text is null or folder = %(folder)s
            ), selected as (
                select * from filed
                where (%(year)s::int is null or extract(year from archive_date) = %(year)s)
                  and (%(month)s::int is null or extract(month from archive_date) = %(month)s)
            ), page as (
                select * from selected
                where %(before)s::date is null or (archive_date, id) < (%(before)s::date, %(id)s::bigint)
                order by archive_date desc, id desc limit %(fetch)s
            ), details as (
                select {DOCUMENT_COLUMNS}, m.archive_date, m.date_source,
                       case when e.id is not null then jsonb_build_object(
                           'document_id', e.document_id, 'element_id', e.id,
                           'text', case when e.kind = 'table' or e.text ~* '<table([[:space:]>/]|$)' then null
                                        else left(ts_headline('simple', e.text, plainto_tsquery('simple', %(q)s),
                                            'StartSel="", StopSel="", MinWords=10, MaxWords=28, MaxFragments=1'), 300) end,
                           '_raw', case when e.kind = 'table' or e.text ~* '<table([[:space:]>/]|$)' then e.text end)
                       end as match
                from (select * from page order by archive_date desc, id desc limit %(limit)s) m
                join documents d on d.id = m.id {OPEN_JOB}
                left join elements e on e.id=m.element_id
            ), folders as (
                select folder, count(*) as n from library where folder is not null group by folder
            ), periods as (
                select extract(year from archive_date)::int as year, extract(month from archive_date)::int as month,
                       count(*) as count from filed group by 1, 2
            )
            select (select count(*) from selected) as total,
                   (select count(*) from page) > %(limit)s as has_more,
                   (select jsonb_agg(details order by archive_date desc, id desc) from details) as documents,
                   (select jsonb_object_agg(folder, n) from folders) as folders,
                   (select jsonb_agg(periods order by year desc, month desc) from periods) as periods""",
        {"mapping": Jsonb(_FOLDER_OF), "q": q, "folder": folder, "year": year, "month": month,
         "before": before_date, "id": before_id, "fetch": limit + 1, "limit": limit},
    ).fetchone()
    documents = result["documents"] or []
    for doc in documents:
        match = doc.get("match")
        if match is not None:
            raw = match.pop("_raw", None)
            if raw is not None:
                match["text"] = _table_excerpt(raw, q)
    next_cursor = None
    if result["has_more"]:
        last = documents[-1]
        next_cursor = f"{last['archive_date']}.{last['id']}"
    return {"total": result["total"], "documents": documents, "next_cursor": next_cursor,
            "folders": dict.fromkeys(FOLDERS, 0) | (result["folders"] or {}), "periods": result["periods"] or []}
