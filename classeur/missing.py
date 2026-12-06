"""Missing documents: monthly series detection across invoices, receipts, and bank statements."""
from collections import defaultdict
from datetime import UTC, date, datetime
import json
from statistics import median
import re

from psycopg import Connection

from classeur.corrections import entity_selector, parse_when, resolve_entity_selector

_IBAN_LIKE = re.compile(r"^[A-Za-z]{2}[0-9]{2}[A-Za-z0-9]{8,}$")
_MAX_PERIOD_MONTHS = 60


def _month_index(d: date) -> int:
    return d.year * 12 + (d.month - 1)


def _index_to_date(idx: int) -> date:
    return date(idx // 12, idx % 12 + 1, 1)


def _norm_account(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    compact = "".join(value.split())
    if not compact:
        return ""
    if _IBAN_LIKE.match(compact):
        return compact.upper()
    return " ".join(value.split()).lower()


def _parse_date(value: str | None) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    dt = parse_when(value)
    if dt is not None:
        return dt.astimezone(UTC).date()
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def due_months(seen: set[date], today: date) -> list[date]:
    """Missing months (first day of each) in a monthly series, using the 12 months before today's month."""
    today_idx = _month_index(today)
    window_start = today_idx - 12
    window_end = today_idx - 1

    # Documents in the current month count toward keeping a series alive (not ended), while candidate missing months
    # stay strictly within the completed 12-month window before today's month.
    kept_all = sorted({_month_index(d) for d in seen if window_start <= _month_index(d) <= today_idx})
    kept = [m for m in kept_all if m <= window_end]
    if len(kept) < 3:
        return []
    gaps = [b - a for a, b in zip(kept, kept[1:])]
    if median(gaps) != 1:
        return []

    last_due = today_idx - 1 if today.day >= 10 else today_idx - 2
    if last_due < kept[0]:
        return []

    kept_set = set(kept)
    last_seen = kept_all[-1]
    candidates = [m for m in range(kept[0], min(last_due, window_end) + 1)
                  if m not in kept_set and m >= window_start]
    trailing = [m for m in candidates if m > last_seen]
    if len(trailing) >= 3:
        candidates = [m for m in candidates if m <= last_seen]
    return [_index_to_date(m) for m in candidates]


def _resolve_cached(conn: Connection, selector: dict, cache: dict[str, int | None] | None) -> int | None:
    if cache is not None:
        ck = json.dumps(selector, sort_keys=True, separators=(",", ":"))
        if ck in cache:
            return cache[ck]
        ent, err = resolve_entity_selector(conn, selector)
        eid = ent["id"] if err is None and ent is not None else None
        cache[ck] = eid
        return eid
    ent, err = resolve_entity_selector(conn, selector)
    return ent["id"] if err is None and ent is not None else None


def _series_key(conn: Connection, series: dict | None, *, cache: dict[str, int | None] | None = None) -> tuple | None:
    if not isinstance(series, dict):
        return None
    kind = series.get("kind")
    if kind == "statement":
        acc = _norm_account(series.get("account"))
        return ("statement", acc) if acc else None
    if kind == "invoice":
        direction = series.get("direction")
        if direction not in ("received", "sent"):
            return None
        party_sel = series.get("party")
        if not isinstance(party_sel, dict):
            return None
        party_id = _resolve_cached(conn, party_sel, cache)
        if party_id is None:
            return None
        own_sel = series.get("own")
        own_id: int | None = None
        if own_sel is not None:
            if not isinstance(own_sel, dict):
                return None
            own_id = _resolve_cached(conn, own_sel, cache)
            if own_id is None:
                return None
        return ("invoice", direction, own_id, party_id)
    return None


def same_series(conn: Connection, a: dict, b: dict, *, cache: dict[str, int | None] | None = None) -> bool:
    """Whether two stored series resolve to the same (kind, direction, own entity, party entity, account)."""
    ka = _series_key(conn, a, cache=cache)
    if ka is None:
        return False
    return ka == _series_key(conn, b, cache=cache)


def _statement_months(row: dict) -> set[date]:
    start = _parse_date(row["period_start"])
    end = _parse_date(row["period_end"])
    if start is not None and end is not None and start <= end:
        s_idx, e_idx = _month_index(start), _month_index(end)
        if e_idx - s_idx < _MAX_PERIOD_MONTHS:
            return {_index_to_date(m) for m in range(s_idx, e_idx + 1)}
    if start is not None:
        return {date(start.year, start.month, 1)}
    occ: datetime | None = row["occurred_at"]
    if occ is not None:
        d = occ.astimezone(UTC).date()
        return {date(d.year, d.month, 1)}
    return set()


def find_missing(conn: Connection, today: date) -> list[dict]:
    """Monthly series with missing documents, sorted by name. Each entry has series, name, and YYYY-MM months."""
    sel_cache: dict[str, int | None] = {}
    dismissed: dict[tuple, set[date]] = defaultdict(set)
    for row in conn.execute(
        "select series, month from dismissals where kind = 'gap' and series is not null and month is not null"
    ).fetchall():
        key = _series_key(conn, row["series"], cache=sel_cache)
        if key is not None:
            m = row["month"]
            dismissed[key].add(date(m.year, m.month, 1))

    # 1. Supplier invoices/receipts and client invoices.
    me_rows = conn.execute("select id from entities where is_me").fetchall()
    single_me: int | None = me_rows[0]["id"] if len(me_rows) == 1 else None

    inv_rows = conn.execute(
        """select r.direction, r.own_entity, r.counterparty, r.occurred_at
           from records r
           join entities p on p.id = r.counterparty
           where not p.is_me
             and r.occurred_at is not null
             and ((r.direction = 'received' and r.type in ('invoice', 'receipt'))
                  or (r.direction = 'sent' and r.type = 'invoice'))"""
    ).fetchall()

    # Fold records with null own_entity into the team's sole is_me entity, or into the only non-null own_entity seen
    # for that (direction, counterparty), so mixed records never split a single supplier into two series.
    non_null_own: dict[tuple[str, int], set[int]] = defaultdict(set)
    for row in inv_rows:
        if row["own_entity"] is not None:
            non_null_own[(row["direction"], row["counterparty"])].add(row["own_entity"])

    inv_months: dict[tuple[str, int | None, int], set[date]] = defaultdict(set)
    inv_last_doc: dict[tuple[str, int | None, int], date] = {}
    entity_ids: set[int] = set()
    for row in inv_rows:
        own_id = row["own_entity"]
        if own_id is None:
            if single_me is not None:
                own_id = single_me
            else:
                seen_owns = non_null_own.get((row["direction"], row["counterparty"]))
                if seen_owns and len(seen_owns) == 1:
                    own_id = next(iter(seen_owns))
        g = (row["direction"], own_id, row["counterparty"])
        d = row["occurred_at"].astimezone(UTC).date()
        inv_months[g].add(date(d.year, d.month, 1))
        if g not in inv_last_doc or d > inv_last_doc[g]:
            inv_last_doc[g] = d
        entity_ids.add(row["counterparty"])
        if own_id is not None:
            entity_ids.add(own_id)

    entities: dict[int, dict] = {}
    if entity_ids:
        for ent in conn.execute(
            "select id, kind, name, is_me, identifiers, aliases, attributes from entities where id = any(%s)",
            [list(entity_ids)],
        ).fetchall():
            entities[ent["id"]] = ent

    ended_facts = conn.execute(
        """select subject, object, coalesce(happens_at, stated_at) as ended_at
           from current_facts
           where predicate = 'relationship_ended'"""
    ).fetchall()

    def _is_ended(own_id: int | None, party_id: int, last_doc: date) -> bool:
        for f in ended_facts:
            ended_at = f["ended_at"]
            if ended_at is None:
                continue
            ended_day = ended_at.astimezone(UTC).date() if isinstance(ended_at, datetime) else ended_at
            if ended_day < last_doc:
                continue
            if f["subject"] == party_id and (f["object"] is None or f["object"] == own_id):
                return True
            if own_id is not None and f["subject"] == own_id and f["object"] == party_id:
                return True
        return False

    results: list[dict] = []
    for (direction, own_id, party_id), seen in inv_months.items():
        if _is_ended(own_id, party_id, inv_last_doc[(direction, own_id, party_id)]):
            continue
        missing_dates = due_months(seen, today)
        if not missing_dates:
            continue
        key = ("invoice", direction, own_id, party_id)
        suppressed = dismissed.get(key, set())
        if own_id is not None:
            suppressed = suppressed | dismissed.get(("invoice", direction, None, party_id), set())
        remaining = [m for m in missing_dates if m not in suppressed]
        if not remaining:
            continue
        party = entities[party_id]
        own = entities[own_id] if own_id is not None and own_id in entities else None
        series = {
            "kind": "invoice",
            "direction": direction,
            "own": entity_selector(own) if own is not None else None,
            "party": entity_selector(party),
        }
        results.append({
            "series": series,
            "name": party["name"],
            "months": [f"{m.year:04d}-{m.month:02d}" for m in remaining],
        })

    # 2. Bank statements grouped by IBAN (else account name).
    stmt_rows = conn.execute(
        """select r.occurred_at,
                  nullif(btrim(coalesce(nullif(btrim(r.fields->>'iban'), ''), r.fields->>'account')), '') as account,
                  r.fields->>'period_start' as period_start,
                  r.fields->>'period_end' as period_end
           from records r
           where r.type in ('bank_statement', 'statement')"""
    ).fetchall()

    stmt_months: dict[str, set[date]] = defaultdict(set)
    stmt_display: dict[str, str] = {}
    for row in stmt_rows:
        raw_acc = row["account"]
        norm = _norm_account(raw_acc)
        if not norm:
            continue
        stmt_display.setdefault(norm, raw_acc.strip())
        stmt_months[norm].update(_statement_months(row))

    for norm, seen in stmt_months.items():
        missing_dates = due_months(seen, today)
        if not missing_dates:
            continue
        key = ("statement", norm)
        remaining = [m for m in missing_dates if m not in dismissed.get(key, ())]
        if not remaining:
            continue
        display = stmt_display[norm]
        results.append({
            "series": {"kind": "statement", "account": display},
            "name": display,
            "months": [f"{m.year:04d}-{m.month:02d}" for m in remaining],
        })

    results.sort(key=lambda item: (
        item["name"].lower(),
        item["series"]["kind"],
        item["series"].get("direction") or "",
        (item["series"].get("own") or {}).get("display_name", "").lower(),
    ))
    return results
