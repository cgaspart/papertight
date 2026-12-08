"""Chat corrections for Memory A: stable keys, entity selectors, proposals, atomic apply/undo, and replay."""
import hashlib
import json
import math
import re
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur.identity import match_keys, norm_name, normalize_identifiers
from classeur.payments import (PaymentError, _available_lines, _confirm_payment_in_tx, _invoice, match_payments)

LOCK = 4243  # shared with resolve.py and "who I am": serializes resolution, apply, dismiss and undo, inside one team
PATCHABLE_RECORD_FIELDS = frozenset({
    "occurred_at", "direction", "counterparty_id", "own_entity_id", "amount_net", "amount_tax", "amount_gross",
    "currency",
})
# own_entity too: a payment only matches an invoice of the same one of your companies (payment_evidence_rows).
PAYMENT_RECORD_FIELDS = frozenset({"occurred_at", "direction", "counterparty", "own_entity", "amount_gross", "currency"})
# Fields that name an entity: stored as a selector, so a correction survives the entities being rebuilt.
_ENTITY_FIELDS = ("counterparty", "own_entity")
_AMOUNT_FIELDS = ("amount_net", "amount_tax", "amount_gross")
_RECORD_COL_SQL = {
    "occurred_at": "occurred_at = %s",
    "direction": "direction = %s",
    "counterparty": "counterparty = %s",
    "own_entity": "own_entity = %s",
    "amount_net": "amount_net = %s",
    "amount_tax": "amount_tax = %s",
    "amount_gross": "amount_gross = %s",
    "currency": "currency = %s",
}


class CorrectionError(ValueError):
    """Invalid correction request or arguments (returned to the agent as a tool error)."""


class ConflictError(RuntimeError):
    """Target changed or proposal state conflicted (mapped to HTTP 409)."""


class NotFoundError(LookupError):
    """Proposal or correction does not exist (mapped to HTTP 404)."""


def parse_when(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.strip())
    except (AttributeError, TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def money_decimal(value) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        d = value if value.is_finite() else None
    elif isinstance(value, (int, float)) and math.isfinite(value):
        d = Decimal(str(value))
    else:
        return None
    if d is None:
        return None
    # PostgreSQL numeric(14,2) caps at 999,999,999,999.99 after rounding; reject out-of-range values before quantize.
    if abs(d) >= Decimal("1e12") or abs(d.quantize(Decimal("0.01"))) >= Decimal("1e12"):
        return None
    return d


def currency_code(value) -> str | None:
    code = (value or "").strip().upper() if isinstance(value, str) else ""
    return code if re.fullmatch(r"[A-Z]{3}", code) else None


def entity_names(entity: dict) -> set[str]:
    return {norm_name(n) for n in [entity.get("name") or "", *(entity.get("aliases") or [])]} - {""}


def merge_identifiers(old: dict, new: dict) -> dict:
    merged = dict(old or {})
    for k, v in (new or {}).items():
        merged[k] = sorted(set(merged.get(k, [])) | set(v)) if isinstance(v, list) else merged.get(k) or v
    return normalize_identifiers(merged)


def _iso_utc(dt: datetime | None) -> str:
    return dt.astimezone(UTC).isoformat() if dt else ""


def _norm_ws(text: str | None) -> str:
    return " ".join((text or "").split())


def _hash_parts(parts: list[str]) -> str:
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def record_key(doc_sha256: str) -> str:
    return f"doc:{doc_sha256}:main"


def bank_line_signature(line: dict) -> str:
    when = _iso_utc(parse_when(line.get("date")))
    amt = money_decimal(line.get("amount"))
    amt_str = f"{amt.quantize(Decimal('0.01'))}" if amt is not None else ""
    cur = currency_code(line.get("currency")) or ""
    label = _norm_ws(line.get("label"))
    return _hash_parts([when, amt_str, cur, label])


def bank_line_key(doc_sha256: str, line: dict, occurrence: int) -> str:
    return f"doc:{doc_sha256}:bank:{bank_line_signature(line)}:{occurrence}"


def fact_text(fact: dict) -> tuple[str | None, str | None]:
    """Returns (title, value) from either the structured (title, description) or legacy (value) fact shape."""
    title = _norm_ws(fact.get("title")) or None
    desc = _norm_ws(fact.get("description")) or None
    if title is not None:
        body = desc if desc is not None else (_norm_ws(fact.get("value")) or None)
        return title, body or title
    if desc is not None:
        return None, desc
    return None, _norm_ws(fact.get("value")) or None


def fact_translations(fact: dict) -> dict | None:
    """Extracts normalized per-language translations (e.g. {'fr': {'title': ..., 'description': ...}}) from a fact."""
    out: dict[str, dict[str, str | None]] = {}
    for code in ("fr",):
        raw = fact.get(code)
        if not isinstance(raw, dict):
            nested = fact.get("translations")
            raw = nested.get(code) if isinstance(nested, dict) else None
        if not isinstance(raw, dict):
            continue
        title = _norm_ws(raw.get("title")) or None
        desc = _norm_ws(raw.get("description")) or None
        if desc and title and desc.lower() == title.lower():
            desc = None
        if title:
            out[code] = {"title": title, "description": desc}
    return out or None


def fact_signature(fact: dict) -> str:
    subj = norm_name(fact.get("subject") or "")
    pred = (fact.get("predicate") or "").strip().lower()
    obj = norm_name(fact.get("object") or "")
    when = _iso_utc(parse_when(fact.get("happens_at")))
    title, val = fact_text(fact)
    if title is not None:
        return _hash_parts([subj, pred, obj, title, val or "", when])
    return _hash_parts([subj, pred, obj, val or "", when])


def fact_key(doc_sha256: str, fact: dict, occurrence: int) -> str:
    return f"doc:{doc_sha256}:fact:{fact_signature(fact)}:{occurrence}"


def stated_fact_key(correction_id: int) -> str:
    return f"corr:{correction_id}"


def entity_selector(entity: dict) -> dict:
    kind = (entity.get("kind") or "other").strip().lower() or "other"
    return {
        "kind": kind,
        "is_me": bool(entity.get("is_me", False)),
        "match_keys": sorted(match_keys(entity.get("identifiers") or {}, kind)),
        "names": sorted(entity_names(entity)),
        "display_name": (entity.get("name") or "").strip(),
    }


def resolve_entity_selector(conn: Connection, selector: dict, *,
                            rows: list[dict] | None = None) -> tuple[dict | None, str | None]:
    """Resolves a stored entity selector against live entities. Returns (entity, None) or (None, error_code)."""
    kind = (selector.get("kind") or "other").strip().lower() or "other"
    is_me = bool(selector.get("is_me", False))
    sel_keys = set(selector.get("match_keys") or [])
    sel_names = set(selector.get("names") or [])
    if rows is None:
        rows = conn.execute(
            "select id, kind, name, is_me, identifiers, aliases, attributes from entities where is_me = %s order by id",
            [is_me],
        ).fetchall()
    else:
        rows = [e for e in rows if bool(e.get("is_me")) == is_me]
    same = (lambda e: True) if kind == "other" else (lambda e: e["kind"] in (kind, "other"))
    primary = [e for e in rows if same(e)]
    if sel_keys:
        by_id = [e for e in primary if sel_keys & match_keys(e["identifiers"], e["kind"])]
        if len(by_id) == 1:
            return by_id[0], None
        if len(by_id) > 1:
            if sel_names:
                narrowed = [e for e in by_id if sel_names & entity_names(e)]
                if len(narrowed) == 1:
                    return narrowed[0], None
            return None, "target_ambiguous"
    if sel_names:
        by_name = [e for e in primary if sel_names & entity_names(e)]
        if len(by_name) == 1:
            return by_name[0], None
        if len(by_name) > 1:
            return None, "target_ambiguous"
    # Cross-kind fallback when a previous merge absorbed an entity (named or unnamed) into another kind.
    if sel_keys or sel_names:
        other_kind = [
            e for e in rows if not same(e)
            and ((sel_keys and (sel_keys & match_keys(e["identifiers"], e["kind"])))
                 or (sel_names and (sel_names & entity_names(e))))
        ]
        if len(other_kind) == 1:
            return other_kind[0], None
        if len(other_kind) > 1:
            return None, "target_ambiguous"
    return None, "target_missing"


def _doc_bank_keys(sha256: str, lines: list[dict]) -> list[str]:
    counts: Counter[str] = Counter()
    keys = []
    for line in lines:
        sig = bank_line_signature(line)
        keys.append(f"doc:{sha256}:bank:{sig}:{counts[sig]}")
        counts[sig] += 1
    return keys


def _doc_fact_entries(sha256: str, facts: list[dict]) -> list[tuple[str, dict]]:
    """Keys for the exact subset of extraction facts that resolve._resolve inserts."""
    counts: Counter[str] = Counter()
    entries = []
    for f in facts:
        if not norm_name(f.get("subject") or "") or not (f.get("predicate") or "").strip():
            continue
        sig = fact_signature(f)
        entries.append((f"doc:{sha256}:fact:{sig}:{counts[sig]}", f))
        counts[sig] += 1
    return entries


def backfill_stable_keys(conn: Connection) -> int:
    """Fills NULL stable_key values on pre-5c rows (e.g. restored dumps) in place without renumbering any row."""
    updated = 0
    docs = conn.execute(
        """select d.id, d.sha256, d.extraction from documents d
           where d.extraction is not null
             and (exists (select 1 from records r where r.document_id = d.id and r.stable_key is null)
                  or exists (select 1 from facts f join records r on r.id = f.record_id
                             where r.document_id = d.id and f.stable_key is null))
           order by d.id"""
    ).fetchall()
    for doc in docs:
        sha = doc["sha256"]
        out = (doc["extraction"] or {}).get("output") or {}

        # Primary record (at most one per document in resolve._resolve).
        primaries = conn.execute(
            "select id, stable_key from records where document_id = %s and type <> 'bank_line' order by id",
            [doc["id"]],
        ).fetchall()
        if len(primaries) == 1 and primaries[0]["stable_key"] is None:
            conn.execute("update records set stable_key = %s where id = %s", [record_key(sha), primaries[0]["id"]])
            updated += 1

        # Bank lines.
        db_lines = conn.execute(
            "select id, occurred_at, amount_gross, currency, fields, stable_key from records "
            "where document_id = %s and type = 'bank_line' order by id",
            [doc["id"]],
        ).fetchall()
        if any(r["stable_key"] is None for r in db_lines):
            raw_lines = out.get("bank_lines") or []
            keys = _doc_bank_keys(sha, raw_lines)
            if len(db_lines) == len(keys):
                for row, key in zip(db_lines, keys, strict=True):
                    if row["stable_key"] is None:
                        conn.execute("update records set stable_key = %s where id = %s", [key, row["id"]])
                        updated += 1
            else:
                remaining = list(zip(keys, raw_lines, strict=True))
                for row in db_lines:
                    if row["stable_key"] is not None:
                        continue
                    row_sig = (
                        _iso_utc(row["occurred_at"]),
                        f"{row['amount_gross'].quantize(Decimal('0.01'))}" if row["amount_gross"] is not None else "",
                        (row["currency"] or "").strip().upper(),
                        _norm_ws((row["fields"] or {}).get("label")),
                    )
                    for idx, (key, raw) in enumerate(remaining):
                        amt = money_decimal(raw.get("amount"))
                        cand_sig = (
                            _iso_utc(parse_when(raw.get("date"))),
                            f"{amt.quantize(Decimal('0.01'))}" if amt is not None else "",
                            currency_code(raw.get("currency")) or "",
                            _norm_ws(raw.get("label")),
                        )
                        if cand_sig == row_sig:
                            conn.execute("update records set stable_key = %s where id = %s", [key, row["id"]])
                            remaining.pop(idx)
                            updated += 1
                            break

        # Extracted facts.
        db_facts = conn.execute(
            """select f.id, f.predicate, f.title, f.value, f.happens_at, f.stable_key
               from facts f join records r on r.id = f.record_id
               where r.document_id = %s order by f.id""",
            [doc["id"]],
        ).fetchall()
        if any(r["stable_key"] is None for r in db_facts):
            entries = _doc_fact_entries(sha, out.get("facts") or [])
            if len(db_facts) == len(entries):
                for row, (key, _) in zip(db_facts, entries, strict=True):
                    if row["stable_key"] is None:
                        conn.execute("update facts set stable_key = %s where id = %s", [key, row["id"]])
                        updated += 1
            else:
                remaining = list(entries)
                for row in db_facts:
                    if row["stable_key"] is not None:
                        continue
                    row_sig = (row["predicate"], _norm_ws(row["title"]), _norm_ws(row["value"]),
                               _iso_utc(row["happens_at"]))
                    for idx, (key, raw) in enumerate(remaining):
                        cand_title, cand_val = fact_text(raw)
                        cand_sig = ((raw.get("predicate") or "").strip().lower(), _norm_ws(cand_title),
                                    _norm_ws(cand_val), _iso_utc(parse_when(raw.get("happens_at"))))
                        if cand_sig == row_sig:
                            conn.execute("update facts set stable_key = %s where id = %s", [key, row["id"]])
                            remaining.pop(idx)
                            updated += 1
                            break
    return updated


def _require_int(value, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise CorrectionError(f"{name} must be a positive integer")
    return value


def _fmt_money(amount: str | Decimal | None, currency: str | None = None) -> str:
    if amount is None:
        return "-"
    d = Decimal(amount) if isinstance(amount, str) else amount
    return f"{d:,.2f} {currency or ''}".strip()


def _fmt_day(iso_or_dt: str | datetime | None) -> str:
    if not iso_or_dt:
        return "-"
    dt = parse_when(iso_or_dt) if isinstance(iso_or_dt, str) else iso_or_dt
    return dt.date().isoformat() if dt else "-"


def _fmt_ids(identifiers: dict | None) -> str:
    if not identifiers:
        return ""
    parts = [f"{k}: {v if isinstance(v, str) else ', '.join(v)}" for k, v in identifiers.items() if v]
    return " · ".join(parts)


def _money_str(value: Decimal | None) -> str | None:
    return f"{value.quantize(Decimal('0.01'))}" if value is not None else None


def _ensure_record_row(conn: Connection, record_id: int) -> dict:
    sql = """select r.*, d.sha256 as doc_sha256, d.filename as doc_filename, e.name as counterparty_name
             from records r join documents d on d.id = r.document_id
             left join entities e on e.id = r.counterparty
             where r.id = %s"""
    row = conn.execute(sql, [record_id]).fetchone()
    if row is None:
        raise CorrectionError(f"There is no record {record_id}.")
    if row["stable_key"] is None:
        backfill_stable_keys(conn)
        row = conn.execute(sql, [record_id]).fetchone()
        if row["stable_key"] is None and row["type"] != "bank_line":
            n = conn.execute("select count(*) as n from records where document_id = %s and type <> 'bank_line'",
                             [row["document_id"]]).fetchone()["n"]
            if n == 1:
                key = record_key(row["doc_sha256"])
                conn.execute("update records set stable_key = %s where id = %s", [key, record_id])
                row = conn.execute(sql, [record_id]).fetchone()
    if row["stable_key"] is None:
        raise CorrectionError(f"Record {record_id} has no stable key and cannot be corrected.")
    return row


def _ensure_fact_row(conn: Connection, fact_id: int) -> dict:
    sql = """select f.*, s.name as subject_name, o.name as object_name, r.document_id
             from facts f join entities s on s.id = f.subject
             left join entities o on o.id = f.object
             left join records r on r.id = f.record_id
             where f.id = %s"""
    row = conn.execute(sql, [fact_id]).fetchone()
    if row is None:
        raise CorrectionError(f"There is no fact {fact_id}.")
    if row["stable_key"] is None:
        backfill_stable_keys(conn)
        row = conn.execute(sql, [fact_id]).fetchone()
    if row["stable_key"] is None:
        raise CorrectionError(f"Fact {fact_id} has no stable key and cannot be retracted.")
    return row


def _get_entity(conn: Connection, entity_id: int, label: str = "entity") -> dict:
    row = conn.execute(
        "select id, kind, name, is_me, identifiers, aliases, attributes from entities where id = %s",
        [entity_id],
    ).fetchone()
    if row is None:
        raise CorrectionError(f"There is no {label} with id {entity_id}.")
    return row


def _insert_proposal(conn: Connection, *, kind: str, target_key: str | None, payload: dict, prior: dict,
                     card: dict, evidence: str) -> dict:
    pid = conn.execute(
        """insert into correction_proposals (kind, target_key, payload, prior, card, evidence)
           values (%s, %s, %s, %s, %s, %s) returning id""",
        [kind, target_key, Jsonb(payload), Jsonb(prior), Jsonb(card), evidence],
    ).fetchone()["id"]
    return {"id": pid, "kind": kind, "status": "pending", **card}


def propose_correct_record(conn: Connection, *, record_id: int, evidence: str, **patch) -> dict:
    rid = _require_int(record_id, "record_id")
    unknown = set(patch) - PATCHABLE_RECORD_FIELDS
    if unknown:
        raise CorrectionError(f"Unsupported record fields: {', '.join(sorted(unknown))}")
    if not patch:
        raise CorrectionError("Provide at least one field to correct.")

    rec = _ensure_record_row(conn, rid)
    changes: dict = {}
    prior: dict = {}
    rows: list[dict] = []
    links: list[dict] = [{"label": rec["doc_filename"], "href": f"/documents/{rec['document_id']}"}]

    # Validate each supplied field and build canonical before/after values.
    new_amounts = {k: rec[k] for k in _AMOUNT_FIELDS}
    new_currency = rec["currency"]

    if "occurred_at" in patch:
        raw = patch["occurred_at"]
        if raw is None:
            new_dt = None
        elif isinstance(raw, str):
            new_dt = parse_when(raw)
            if new_dt is None:
                raise CorrectionError(f"Invalid occurred_at date: {raw!r}")
        else:
            raise CorrectionError("occurred_at must be an ISO date string or null")
        cur_iso, new_iso = (_iso_utc(rec["occurred_at"]) or None), (_iso_utc(new_dt) or None)
        if cur_iso != new_iso:
            changes["occurred_at"] = new_iso
            prior["occurred_at"] = cur_iso
            rows.append({"field": "occurred_at", "before": _fmt_day(cur_iso), "after": _fmt_day(new_iso)})

    if "direction" in patch:
        raw = patch["direction"]
        if raw is not None and raw not in ("sent", "received"):
            raise CorrectionError("direction must be 'sent', 'received', or null")
        if rec["direction"] != raw:
            changes["direction"] = raw
            prior["direction"] = rec["direction"]
            rows.append({"field": "direction", "before": rec["direction"] or "-", "after": raw or "-"})

    if "counterparty_id" in patch:
        raw = patch["counterparty_id"]
        if raw is None:
            new_cp = None
        else:
            cp_id = _require_int(raw, "counterparty_id")
            new_cp = _get_entity(conn, cp_id, "counterparty")
        old_cp = _get_entity(conn, rec["counterparty"]) if rec["counterparty"] is not None else None
        new_cp_id = new_cp["id"] if new_cp else None
        if rec["counterparty"] != new_cp_id:
            changes["counterparty"] = entity_selector(new_cp) if new_cp else None
            prior["counterparty"] = entity_selector(old_cp) if old_cp else None
            rows.append({
                "field": "counterparty",
                "before": old_cp["name"] if old_cp else "-",
                "after": new_cp["name"] if new_cp else "-",
            })
            if old_cp:
                links.append({"label": old_cp["name"], "href": f"/entities/{old_cp['id']}"})
            if new_cp:
                links.append({"label": new_cp["name"], "href": f"/entities/{new_cp['id']}"})

    if "own_entity_id" in patch:
        # Which of your companies the record is for: only one of your own entities (is_me), or none.
        raw = patch["own_entity_id"]
        new_own = None if raw is None else _get_entity(conn, _require_int(raw, "own_entity_id"), "company of yours")
        if new_own is not None and not new_own["is_me"]:
            raise CorrectionError("own_entity_id must be one of the user's own companies (an entity with is_me).")
        old_own = _get_entity(conn, rec["own_entity"]) if rec["own_entity"] is not None else None
        if rec["own_entity"] != (new_own["id"] if new_own else None):
            changes["own_entity"] = entity_selector(new_own) if new_own else None
            prior["own_entity"] = entity_selector(old_own) if old_own else None
            rows.append({"field": "own_entity", "before": old_own["name"] if old_own else "-",
                         "after": new_own["name"] if new_own else "-"})

    for field in _AMOUNT_FIELDS:
        if field in patch:
            raw = patch[field]
            if raw is None:
                val = None
            else:
                val = money_decimal(raw)
                if val is None:
                    raise CorrectionError(f"Invalid {field}: must be a finite number under 1e12 or null")
                val = val.quantize(Decimal("0.01"))
            new_amounts[field] = val

    if "currency" in patch:
        raw = patch["currency"]
        if raw is None:
            new_currency = None
        else:
            code = currency_code(raw)
            if code is None:
                raise CorrectionError(f"Invalid currency {raw!r}: must be a 3-letter ISO code or null")
            new_currency = code

    # Currency invariant on resulting record.
    if any(v is not None for v in new_amounts.values()) and new_currency is None:
        raise CorrectionError("Amounts require a 3-letter currency code.")

    for field in _AMOUNT_FIELDS:
        if field in patch:
            cur_s, new_s = _money_str(rec[field]), _money_str(new_amounts[field])
            if cur_s != new_s:
                changes[field] = new_s
                prior[field] = cur_s
                rows.append({
                    "field": field,
                    "before": _fmt_money(cur_s, rec["currency"]),
                    "after": _fmt_money(new_s, new_currency),
                })

    if "currency" in patch and rec["currency"] != new_currency:
        changes["currency"] = new_currency
        prior["currency"] = rec["currency"]
        rows.append({"field": "currency", "before": rec["currency"] or "-", "after": new_currency or "-"})

    if not changes:
        raise CorrectionError("No changes proposed: the record already has those values.")

    card = {
        "title": f"Correct {rec['type']} on {rec['doc_filename']}",
        "links": links,
        "rows": rows,
        "note": None,
        "counts": None,
    }
    return _insert_proposal(conn, kind="correct_record", target_key=rec["stable_key"],
                            payload={"changes": changes}, prior=prior, card=card, evidence=evidence)


def propose_state_fact(conn: Connection, *, subject_id: int, predicate: str, value: str, evidence: str,
                       object_id: int | None = None, happens_at: str | None = None,
                       stated_at: str | None = None, title: str | None = None) -> dict:
    sid = _require_int(subject_id, "subject_id")
    subj = _get_entity(conn, sid, "subject entity")
    obj = None
    if object_id is not None:
        oid = _require_int(object_id, "object_id")
        obj = _get_entity(conn, oid, "object entity")

    if not isinstance(predicate, str) or not predicate.strip():
        raise CorrectionError("predicate must be a non-empty string")
    pred = re.sub(r"\s+", "_", predicate.strip().lower())
    if len(pred) > 80 or any(ord(c) < 32 for c in pred):
        raise CorrectionError("predicate must be at most 80 printable characters")

    clean_title = None
    if title is not None:
        if not isinstance(title, str) or not title.strip():
            raise CorrectionError("title must be a non-empty string or null")
        clean_title = _norm_ws(title)
        if len(clean_title) > 200 or any(ord(c) < 32 for c in clean_title):
            raise CorrectionError("title must be at most 200 printable characters")

    if not isinstance(value, str) or not value.strip():
        raise CorrectionError("value must be a non-empty string")
    val = value.strip()
    if len(val) > 1000:
        raise CorrectionError("value must be at most 1,000 characters")

    happens_dt = None
    if happens_at is not None:
        if not isinstance(happens_at, str) or (happens_dt := parse_when(happens_at)) is None:
            raise CorrectionError(f"Invalid happens_at date: {happens_at!r}")

    if stated_at is not None:
        if not isinstance(stated_at, str) or (stated_dt := parse_when(stated_at)) is None:
            raise CorrectionError(f"Invalid stated_at date: {stated_at!r}")
    else:
        stated_dt = datetime.now(UTC).replace(microsecond=0)

    # Check current latest fact from DB (for display on Apply card).
    if obj is None:
        prev = conn.execute(
            "select title, value, happens_at, stated_at from current_facts where subject = %s and predicate = %s and object is null",
            [subj["id"], pred],
        ).fetchone()
    else:
        prev = conn.execute(
            "select title, value, happens_at, stated_at from current_facts where subject = %s and predicate = %s and object = %s",
            [subj["id"], pred, obj["id"]],
        ).fetchone()

    subj_sel = entity_selector(subj)
    obj_sel = entity_selector(obj) if obj else None
    payload = {
        "subject": subj_sel,
        "object": obj_sel,
        "predicate": pred,
        "value": val,
        "happens_at": _iso_utc(happens_dt) or None,
        "stated_at": _iso_utc(stated_dt),
    }
    if clean_title is not None:
        payload["title"] = clean_title
    prior = {
        "subject": subj_sel,
        "object": obj_sel,
        "subject_id": subj["id"],
        "object_id": obj["id"] if obj else None,
    }
    links = [{"label": subj["name"], "href": f"/entities/{subj['id']}"}]
    rows = [{"field": "subject", "before": "-", "after": subj["name"]},
            {"field": "predicate", "before": "-", "after": pred}]
    if obj:
        links.append({"label": obj["name"], "href": f"/entities/{obj['id']}"})
        rows.append({"field": "object", "before": "-", "after": obj["name"]})
    if clean_title is not None:
        rows.append({"field": "title", "before": prev["title"] if prev and prev["title"] else "-", "after": clean_title})
    rows.append({"field": "value", "before": prev["value"] if prev and prev["value"] else "-", "after": val})
    if happens_dt:
        rows.append({"field": "happens_at", "before": _fmt_day(prev["happens_at"]) if prev else "-",
                     "after": _fmt_day(happens_dt)})
    rows.append({"field": "stated_at", "before": _fmt_day(prev["stated_at"]) if prev else "-",
                 "after": _fmt_day(stated_dt)})
    note = (f"Current latest in DB: {prev['value'] or '-'} (stated {_fmt_day(prev['stated_at'])}); stays in timeline."
            if prev else "Appends a new fact to the timeline.")
    card = {"title": f"Add fact on {subj['name']}", "links": links, "rows": rows, "note": note, "counts": None}
    return _insert_proposal(conn, kind="state_fact", target_key=None, payload=payload, prior=prior,
                            card=card, evidence=evidence)


def propose_retract_fact(conn: Connection, *, fact_id: int, evidence: str) -> dict:
    fid = _require_int(fact_id, "fact_id")
    fact = _ensure_fact_row(conn, fid)
    subj = _get_entity(conn, fact["subject"], "subject entity")
    obj = _get_entity(conn, fact["object"], "object entity") if fact["object"] is not None else None

    prior = {
        "subject": entity_selector(subj),
        "object": entity_selector(obj) if obj else None,
        "predicate": fact["predicate"],
        "title": fact["title"],
        "value": fact["value"],
        "happens_at": _iso_utc(fact["happens_at"]) or None,
        "stated_at": _iso_utc(fact["stated_at"]) or None,
    }
    links = [{"label": subj["name"], "href": f"/entities/{subj['id']}"}]
    if obj:
        links.append({"label": obj["name"], "href": f"/entities/{obj['id']}"})
    if fact["document_id"]:
        anchor = f"#e{fact['source']}" if fact["source"] else ""
        links.append({"label": f"document d{fact['document_id']}", "href": f"/documents/{fact['document_id']}{anchor}"})
    rows = [
        {"field": "subject", "before": subj["name"], "after": "(removed)"},
        {"field": "predicate", "before": fact["predicate"], "after": "(removed)"},
    ]
    if obj:
        rows.append({"field": "object", "before": obj["name"], "after": "(removed)"})
    if fact["title"]:
        rows.append({"field": "title", "before": fact["title"], "after": "(removed)"})
    rows.append({"field": "value", "before": fact["value"] or "-", "after": "(removed)"})
    if fact["happens_at"]:
        rows.append({"field": "happens_at", "before": _fmt_day(fact["happens_at"]), "after": "(removed)"})
    if fact["stated_at"]:
        rows.append({"field": "stated_at", "before": _fmt_day(fact["stated_at"]), "after": "(removed)"})
    card = {
        "title": f"Retract fact on {subj['name']}",
        "links": links,
        "rows": rows,
        "note": "Will be removed from facts and current_facts.",
        "counts": None,
    }
    return _insert_proposal(conn, kind="retract_fact", target_key=fact["stable_key"], payload={}, prior=prior,
                            card=card, evidence=evidence)


def propose_merge_entities(conn: Connection, *, source_entity_id: int, target_entity_id: int, evidence: str) -> dict:
    sid = _require_int(source_entity_id, "source_entity_id")
    tid = _require_int(target_entity_id, "target_entity_id")
    if sid == tid:
        raise CorrectionError("source_entity_id and target_entity_id must be different.")
    src = _get_entity(conn, sid, "source entity")
    tgt = _get_entity(conn, tid, "target entity")
    if src["is_me"] or tgt["is_me"]:
        raise CorrectionError("Your own entities are managed on the /me page and cannot be merged here.")

    n_rec = conn.execute("select count(*) as n from records where counterparty = %s", [sid]).fetchone()["n"]
    n_fact = conn.execute("select count(*) as n from facts where subject = %s or object = %s", [sid, sid]).fetchone()["n"]
    n_link = conn.execute("select count(*) as n from links where from_entity = %s or to_entity = %s",
                          [sid, sid]).fetchone()["n"]

    payload = {"source": entity_selector(src), "target": entity_selector(tgt)}
    prior = {
        "source_id": src["id"],
        "target_id": tgt["id"],
        "source_name": src["name"],
        "target_name": tgt["name"],
        "source_kind": src["kind"],
        "target_kind": tgt["kind"],
        "source_identifiers": src["identifiers"],
        "target_identifiers": tgt["identifiers"],
        "source_aliases": src["aliases"],
        "target_aliases": tgt["aliases"],
    }
    src_desc = f"{src['name']} ({src['kind']})" + (f" · {_fmt_ids(src['identifiers'])}" if src["identifiers"] else "")
    tgt_desc = f"{tgt['name']} ({tgt['kind']})" + (f" · {_fmt_ids(tgt['identifiers'])}" if tgt["identifiers"] else "")
    counts = {"records": n_rec, "facts": n_fact, "links": n_link}
    card = {
        "title": f"Merge {src['name']} into {tgt['name']}",
        "links": [
            {"label": src["name"], "href": f"/entities/{src['id']}"},
            {"label": tgt["name"], "href": f"/entities/{tgt['id']}"},
        ],
        "rows": [{"field": "entity", "before": src_desc, "after": tgt_desc}],
        "note": f"{n_rec} record(s), {n_fact} fact(s), and {n_link} link(s) will move to {tgt['name']}.",
        "counts": counts,
    }
    return _insert_proposal(conn, kind="merge_entities", target_key=None, payload=payload, prior=prior,
                            card=card, evidence=evidence)


def propose_confirm_payment(conn: Connection, *, invoice_id: int, bank_line_id: int,
                            amount: float | int | Decimal | None = None, evidence: str) -> dict:
    inv_id = _require_int(invoice_id, "invoice_id")
    line_id = _require_int(bank_line_id, "bank_line_id")
    try:
        invoice = _invoice(conn, inv_id)
    except PaymentError as e:
        raise CorrectionError(str(e)) from e
    remaining = invoice["remaining_amount"]
    if not remaining or not invoice["currency"] or not invoice["direction"]:
        raise CorrectionError("This invoice has no open balance available to reconcile.")
    inv_meta = conn.execute(
        """select r.occurred_at, r.amount_gross, r.fields->>'number' as number, d.filename,
                  coalesce(e.name, r.fields->'parties'->>0) as counterparty_name
           from records r join documents d on d.id = r.document_id
           left join entities e on e.id = r.counterparty
           where r.id = %s""",
        [inv_id],
    ).fetchone()
    lines = _available_lines(conn, invoice, line_id=line_id)
    if not lines:
        raw_line = conn.execute(
            "select id, own_entity, amount_gross, currency from records where id = %s and type = 'bank_line'",
            [line_id],
        ).fetchone()
        if raw_line is None:
            raise CorrectionError(f"Bank line {line_id} does not exist.")
        if raw_line["own_entity"] and invoice["own_entity"] and raw_line["own_entity"] != invoice["own_entity"]:
            raise CorrectionError(
                "This bank line belongs to a different own entity than the invoice. "
                "Fix own_entity_id with correct_record first if they belong to the same company."
            )
        raise CorrectionError("This bank line is already allocated or does not match the invoice direction.")
    line = lines[0]
    same_currency = invoice["currency"] == line["bank_currency"]
    if amount is None:
        if same_currency:
            applied = min(remaining, line["available_amount"]).quantize(Decimal("0.01"))
            settle_balance = applied == remaining
        else:
            if line["available_amount"] != abs(line["bank_amount"]):
                raise CorrectionError("A foreign-currency confirmation needs an unallocated bank line.")
            applied = remaining.quantize(Decimal("0.01"))
            settle_balance = True
    else:
        dec = money_decimal(amount)
        if dec is None or dec <= 0:
            raise CorrectionError("amount must be a positive number or null.")
        dec = dec.quantize(Decimal("0.01"))
        if dec > remaining:
            raise CorrectionError(f"amount ({dec}) cannot exceed the open balance ({remaining}).")
        if same_currency and dec > line["available_amount"]:
            raise CorrectionError(f"amount ({dec}) exceeds the unallocated bank amount ({line['available_amount']}).")
        if not same_currency and line["available_amount"] != abs(line["bank_amount"]):
            raise CorrectionError("A foreign-currency confirmation needs an unallocated bank line.")
        applied = dec
        settle_balance = False

    cp_or_doc = inv_meta["counterparty_name"] or inv_meta["filename"]
    inv_bits = [cp_or_doc]
    if inv_meta["number"]:
        inv_bits.append(f"#{inv_meta['number']}")
    if inv_meta["occurred_at"]:
        inv_bits.append(_fmt_day(inv_meta["occurred_at"]))
    inv_desc = " · ".join(inv_bits)
    bank_label = _norm_ws(line["label"]) or line["filename"]
    bank_bits = [bank_label[:80], _fmt_money(_money_str(line["bank_amount"]), line["bank_currency"])]
    if line["occurred_at"]:
        bank_bits.append(_fmt_day(line["occurred_at"]))
    bank_desc = " · ".join(bank_bits)

    payload = {
        "invoice_id": inv_id,
        "bank_line_id": line_id,
        "invoice_document": invoice["document_id"],
        "bank_document": line["document_id"],
        "invoice_label": inv_desc,
        "bank_label": bank_label,
        "amount": None if settle_balance else str(applied),
        "settle_balance": settle_balance,
        "applied_amount": str(applied),
        "invoice_currency": invoice["currency"],
        "bank_amount": _money_str(line["bank_amount"]),
        "bank_currency": line["bank_currency"],
    }
    prior = {
        "invoice_id": inv_id,
        "bank_line_id": line_id,
        "remaining_amount": str(remaining),
        "available_amount": str(line["available_amount"]),
        "bank_amount": _money_str(line["bank_amount"]),
        "bank_currency": line["bank_currency"],
        "invoice_currency": invoice["currency"],
    }
    card = {
        "title": f"Confirm payment for {cp_or_doc}",
        "links": [
            {"label": inv_meta["filename"], "href": f"/documents/{invoice['document_id']}"},
            {"label": line["filename"], "href": f"/documents/{line['document_id']}#bank-{line_id}"},
        ],
        "rows": [
            {"field": "invoice", "before": f"{_fmt_money(str(remaining), invoice['currency'])}", "after": inv_desc},
            {"field": "bank_line", "before": "-", "after": bank_desc},
            {"field": "amount", "before": "-", "after": _fmt_money(str(applied), invoice["currency"])},
        ],
        "note": "Marks this invoice paid by this bank transaction and teaches future matching.",
        "counts": None,
    }
    return _insert_proposal(conn, kind="confirm_payment", target_key=None, payload=payload, prior=prior,
                            card=card, evidence=evidence)


def _record_field_matches(conn: Connection, row: dict, field: str, expected) -> bool:
    if field in _ENTITY_FIELDS:
        if expected is None:
            return row[field] is None
        ent, err = resolve_entity_selector(conn, expected)
        return err is None and row[field] == ent["id"]
    if field == "occurred_at":
        return (_iso_utc(row["occurred_at"]) or None) == expected
    if field in _AMOUNT_FIELDS:
        return _money_str(row[field]) == expected
    return row[field] == expected


def _apply_record_changes(conn: Connection, record_id: int, changes: dict) -> tuple[bool, str | None]:
    sets, params = [], []
    for field, val in changes.items():
        if field not in _RECORD_COL_SQL:
            return False, f"unsupported_field:{field}"
        if field in _ENTITY_FIELDS:
            if val is None:
                db_val = None
            else:
                ent, err = resolve_entity_selector(conn, val)
                if err is not None:
                    return False, err
                db_val = ent["id"]
        elif field == "occurred_at":
            db_val = parse_when(val) if val is not None else None
        elif field in _AMOUNT_FIELDS:
            db_val = Decimal(val) if val is not None else None
        else:
            db_val = val
        sets.append(_RECORD_COL_SQL[field])
        params.append(db_val)
    params.append(record_id)
    conn.execute(f"update records set {', '.join(sets)} where id = %s", params)
    return True, None


def _apply_state_fact(conn: Connection, correction_id: int, payload: dict) -> tuple[bool, str | None]:
    skey = stated_fact_key(correction_id)
    if conn.execute("select 1 from facts where stable_key = %s limit 1", [skey]).fetchone():
        return True, None  # idempotent on repeated replay
    subj, err = resolve_entity_selector(conn, payload["subject"])
    if err is not None:
        return False, err
    obj_id = None
    if payload.get("object") is not None:
        obj, err = resolve_entity_selector(conn, payload["object"])
        if err is not None:
            return False, err
        obj_id = obj["id"]
    conn.execute(
        """insert into facts (subject, predicate, object, title, value, happens_at, stated_at, record_id, source,
                              confidence, stable_key)
           values (%s, %s, %s, %s, %s, %s, %s, null, null, 1.0, %s)""",
        [subj["id"], payload["predicate"], obj_id, payload.get("title"), payload["value"],
         parse_when(payload.get("happens_at")), parse_when(payload.get("stated_at")),
         skey],
    )
    return True, None


def _apply_merge(conn: Connection, source_id: int, target_id: int) -> None:
    src = conn.execute("select * from entities where id = %s", [source_id]).fetchone()
    tgt = conn.execute("select * from entities where id = %s", [target_id]).fetchone()
    new_aliases = list(dict.fromkeys(
        a for a in [*(tgt["aliases"] or []), src["name"], *(src["aliases"] or [])]
        if a and a != tgt["name"]
    ))
    new_ids = merge_identifiers(tgt["identifiers"], src["identifiers"])
    new_attrs = {**(src["attributes"] or {}), **(tgt["attributes"] or {})}
    new_kind = src["kind"] if tgt["kind"] == "other" and src["kind"] != "other" else tgt["kind"]
    conn.execute("update entities set kind = %s, aliases = %s, identifiers = %s, attributes = %s where id = %s",
                 [new_kind, new_aliases, Jsonb(new_ids), Jsonb(new_attrs), target_id])
    conn.execute("update records set counterparty = %s where counterparty = %s", [target_id, source_id])
    conn.execute("update facts set subject = %s where subject = %s", [target_id, source_id])
    conn.execute("update facts set object = %s where object = %s", [target_id, source_id])
    conn.execute("update links set from_entity = %s where from_entity = %s", [target_id, source_id])
    conn.execute("update links set to_entity = %s where to_entity = %s", [target_id, source_id])
    conn.execute("delete from links where from_entity = %s and to_entity = %s", [target_id, target_id])
    # Scope deduplication strictly to links touching target_id.
    conn.execute(
        """delete from links a using links b
           where a.id > b.id
             and (a.from_entity = %(t)s or a.to_entity = %(t)s)
             and (b.from_entity = %(t)s or b.to_entity = %(t)s)
             and a.type = b.type
             and a.from_entity is not distinct from b.from_entity
             and a.from_record is not distinct from b.from_record
             and a.to_entity is not distinct from b.to_entity
             and a.to_record is not distinct from b.to_record
             and a.record_id is not distinct from b.record_id""",
        {"t": target_id},
    )
    conn.execute("delete from entities where id = %s", [source_id])


def apply_proposal(conn: Connection, proposal_id: int) -> dict:
    """Atomically and idempotently verifies prior values, appends to corrections, and applies in-place."""
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, current_team()::int)", [LOCK])
        prop = conn.execute("select * from correction_proposals where id = %s for update", [proposal_id]).fetchone()
        if prop is None:
            raise NotFoundError(f"Proposal {proposal_id} does not exist.")
        if prop["status"] == "applied":
            return {"status": "applied", "proposal_id": proposal_id, "correction_id": prop["correction_id"],
                    "already_applied": True}
        if prop["status"] == "dismissed":
            raise ConflictError("This proposal was already dismissed.")

        kind = prop["kind"]
        target_key = prop["target_key"]
        payload = prop["payload"] or {}
        prior = prop["prior"] or {}

        if kind == "correct_record":
            matches = conn.execute("select * from records where stable_key = %s", [target_key]).fetchall()
            if len(matches) != 1:
                raise ConflictError("The target record no longer exists uniquely.")
            rec = matches[0]
            for field, expected in prior.items():
                if not _record_field_matches(conn, rec, field, expected):
                    raise ConflictError(f"Record changed since proposal ({field} no longer matches expected prior).")
            changes = payload.get("changes") or {}
            res_cur = changes["currency"] if "currency" in changes else rec["currency"]
            res_amts = [changes[f] if f in changes else _money_str(rec[f]) for f in _AMOUNT_FIELDS]
            if any(v is not None for v in res_amts) and res_cur is None:
                raise ConflictError("Cannot apply: record would have an amount without a currency.")
            for field in _ENTITY_FIELDS:
                if changes.get(field) is not None:
                    _, err = resolve_entity_selector(conn, changes[field])
                    if err is not None:
                        raise ConflictError(f"Target {field} could not be resolved ({err}).")
            cid = conn.execute(
                """insert into corrections (kind, target_key, payload, prior, evidence)
                   values (%s, %s, %s, %s, %s) returning id""",
                [kind, target_key, Jsonb(payload), Jsonb(prior), prop["evidence"]],
            ).fetchone()["id"]
            ok, err = _apply_record_changes(conn, rec["id"], changes)
            if not ok:
                raise ConflictError(f"Could not apply record change ({err}).")
            if set(changes) & PAYMENT_RECORD_FIELDS:
                match_payments(conn)

        elif kind == "state_fact":
            subj = conn.execute("select * from entities where id = %s", [prior.get("subject_id")]).fetchone()
            resolved_subj, err = resolve_entity_selector(conn, payload["subject"])
            if subj is None or err is not None or resolved_subj["id"] != subj["id"]:
                raise ConflictError("Subject entity changed since this proposal was created.")
            if payload.get("object") is not None:
                obj = conn.execute("select * from entities where id = %s", [prior.get("object_id")]).fetchone()
                resolved_obj, err = resolve_entity_selector(conn, payload["object"])
                if obj is None or err is not None or resolved_obj["id"] != obj["id"]:
                    raise ConflictError("Object entity changed since this proposal was created.")
            cid = conn.execute(
                """insert into corrections (kind, target_key, payload, prior, evidence)
                   values (%s, null, %s, %s, %s) returning id""",
                [kind, Jsonb(payload), Jsonb(prior), prop["evidence"]],
            ).fetchone()["id"]
            ok, err = _apply_state_fact(conn, cid, payload)
            if not ok:
                raise ConflictError(f"Could not state fact ({err}).")

        elif kind == "retract_fact":
            matches = conn.execute("select * from facts where stable_key = %s", [target_key]).fetchall()
            if len(matches) != 1:
                raise ConflictError("The target fact no longer exists uniquely.")
            fact = matches[0]
            subj, err = resolve_entity_selector(conn, prior["subject"])
            if err is not None or fact["subject"] != subj["id"]:
                raise ConflictError("The target fact's subject changed since this proposal was created.")
            if prior.get("object") is None:
                if fact["object"] is not None:
                    raise ConflictError("The target fact changed since this proposal was created.")
            else:
                obj, err = resolve_entity_selector(conn, prior["object"])
                if err is not None or fact["object"] != obj["id"]:
                    raise ConflictError("The target fact's object changed since this proposal was created.")
            if (fact["predicate"] != prior.get("predicate")
                    or fact["title"] != prior.get("title")
                    or fact["value"] != prior.get("value")
                    or (_iso_utc(fact["happens_at"]) or None) != prior.get("happens_at")
                    or (_iso_utc(fact["stated_at"]) or None) != prior.get("stated_at")):
                raise ConflictError("The target fact changed since this proposal was created.")
            cid = conn.execute(
                """insert into corrections (kind, target_key, payload, prior, evidence)
                   values (%s, %s, %s, %s, %s) returning id""",
                [kind, target_key, Jsonb(payload), Jsonb(prior), prop["evidence"]],
            ).fetchone()["id"]
            conn.execute("delete from facts where id = %s", [fact["id"]])

        elif kind == "merge_entities":
            src = conn.execute("select * from entities where id = %s", [prior.get("source_id")]).fetchone()
            tgt = conn.execute("select * from entities where id = %s", [prior.get("target_id")]).fetchone()
            if src is None or tgt is None or src["id"] == tgt["id"]:
                raise ConflictError("One of the entities no longer exists.")
            if src["is_me"] or tgt["is_me"]:
                raise ConflictError("Your own entities cannot be merged here.")
            if ((src["name"], src["kind"], src["identifiers"], src["aliases"]) !=
                    (prior["source_name"], prior["source_kind"], prior["source_identifiers"], prior["source_aliases"])
                    or (tgt["name"], tgt["kind"], tgt["identifiers"], tgt["aliases"]) !=
                    (prior["target_name"], prior["target_kind"], prior["target_identifiers"], prior["target_aliases"])):
                raise ConflictError("One of the entities changed since this proposal was created.")
            cid = conn.execute(
                """insert into corrections (kind, target_key, payload, prior, evidence)
                   values (%s, null, %s, %s, %s) returning id""",
                [kind, Jsonb(payload), Jsonb(prior), prop["evidence"]],
            ).fetchone()["id"]
            _apply_merge(conn, src["id"], tgt["id"])
            match_payments(conn)

        elif kind == "confirm_payment":
            inv_id = int(payload["invoice_id"])
            line_id = int(payload["bank_line_id"])
            settle = bool(payload.get("settle_balance", False))
            amt = None if settle else Decimal(str(payload["amount"]))
            # Verify the invoice and bank line amounts/currencies have not drifted since the approval card was shown.
            if prior:
                try:
                    cur_inv = _invoice(conn, inv_id)
                except PaymentError as e:
                    raise ConflictError(str(e)) from e
                if prior.get("remaining_amount") is not None:
                    expected_rem = Decimal(str(prior["remaining_amount"]))
                    if (cur_inv.get("remaining_amount") is None
                            or abs(cur_inv["remaining_amount"] - expected_rem) > Decimal("0.01")):
                        raise ConflictError("The invoice's remaining balance changed since this payment was proposed.")
                if prior.get("invoice_currency") is not None and cur_inv.get("currency") != prior["invoice_currency"]:
                    raise ConflictError("The invoice's currency changed since this payment was proposed.")
                cur_lines = _available_lines(conn, cur_inv, line_id=line_id)
                if not cur_lines:
                    raise ConflictError("The bank line changed or is no longer available since this payment was proposed.")
                cur_line = cur_lines[0]
                if prior.get("available_amount") is not None:
                    expected_avail = Decimal(str(prior["available_amount"]))
                    if abs(cur_line["available_amount"] - expected_avail) > Decimal("0.01"):
                        raise ConflictError("The bank line's available amount changed since this payment was proposed.")
                if prior.get("bank_amount") is not None:
                    expected_bank = Decimal(str(prior["bank_amount"]))
                    if abs(cur_line["bank_amount"] - expected_bank) > Decimal("0.01"):
                        raise ConflictError("The bank line's amount changed since this payment was proposed.")
                if prior.get("bank_currency") is not None and cur_line.get("bank_currency") != prior["bank_currency"]:
                    raise ConflictError("The bank line's currency changed since this payment was proposed.")
            try:
                conf_id, _ = _confirm_payment_in_tx(conn, inv_id, line_id, amt, settle)
            except PaymentError as e:
                raise ConflictError(str(e)) from e
            stored_payload = {**payload, "confirmation_id": conf_id}
            cid = conn.execute(
                """insert into corrections (kind, target_key, payload, prior, evidence)
                   values (%s, null, %s, %s, %s) returning id""",
                [kind, Jsonb(stored_payload), Jsonb(prior), prop["evidence"]],
            ).fetchone()["id"]

        else:
            raise ConflictError(f"Unknown proposal kind: {kind}")

        conn.execute(
            "update correction_proposals set status = 'applied', correction_id = %s, resolved_at = now() where id = %s",
            [cid, proposal_id],
        )
        return {"status": "applied", "proposal_id": proposal_id, "correction_id": cid, "already_applied": False}


def dismiss_proposal(conn: Connection, proposal_id: int) -> dict:
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, current_team()::int)", [LOCK])
        prop = conn.execute("select status from correction_proposals where id = %s for update", [proposal_id]).fetchone()
        if prop is None:
            raise NotFoundError(f"Proposal {proposal_id} does not exist.")
        if prop["status"] == "dismissed":
            return {"status": "dismissed", "proposal_id": proposal_id, "already_dismissed": True}
        if prop["status"] == "applied":
            raise ConflictError("This proposal was already applied; use Undo on the correction instead.")
        conn.execute("update correction_proposals set status = 'dismissed', resolved_at = now() where id = %s",
                     [proposal_id])
        return {"status": "dismissed", "proposal_id": proposal_id, "already_dismissed": False}


def _active_corrections(conn: Connection) -> list[dict]:
    return conn.execute(
        """select c.* from corrections c
           where c.kind <> 'revoke'
             and not exists (select 1 from corrections r where r.kind = 'revoke' and r.replaces_id = c.id)
           order by c.id"""
    ).fetchall()


def _save_conflict(conn: Connection, correction_id: int, code: str, message: str) -> dict:
    conn.execute(
        """insert into correction_conflicts (correction_id, code, message, recorded_at)
           values (%s, %s, %s, now())
           on conflict (correction_id) do update
             set code = excluded.code, message = excluded.message, recorded_at = excluded.recorded_at""",
        [correction_id, code, message],
    )
    return {"correction_id": correction_id, "code": code, "message": message}


def _clear_conflict(conn: Connection, correction_id: int) -> None:
    conn.execute("delete from correction_conflicts where correction_id = %s", [correction_id])


def _replay_merge(conn: Connection, c: dict) -> dict | None:
    cid = c["id"]
    payload = c["payload"] or {}
    src_sel, tgt_sel = payload["source"], payload["target"]
    src, s_err = resolve_entity_selector(conn, src_sel)
    if s_err is not None:
        return _save_conflict(conn, cid, s_err,
                              f"Correction #{cid} (merge_entities): source '{src_sel.get('display_name')}' ({s_err}).")
    tgt, t_err = resolve_entity_selector(conn, tgt_sel)
    if t_err is not None:
        return _save_conflict(conn, cid, t_err,
                              f"Correction #{cid} (merge_entities): target '{tgt_sel.get('display_name')}' ({t_err}).")
    if src["is_me"] or tgt["is_me"]:
        return _save_conflict(conn, cid, "cannot_merge_me",
                              f"Correction #{cid} (merge_entities): cannot merge your own entity.")
    if src["id"] == tgt["id"]:
        _clear_conflict(conn, cid)
        return None
    _apply_merge(conn, src["id"], tgt["id"])
    _clear_conflict(conn, cid)
    return None


def remove_entity(conn: Connection, entity_id: int) -> dict:
    """Removes a company or person that is not one of yours, from the Companies & people screen, and writes it in the
    ledger so that it is removed again each time documents are read (replay). Its records stay, without a
    counterparty; its facts and links go with it. Undo it like any correction."""
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, current_team()::int)", [LOCK])
        entity = conn.execute("select id, kind, name, is_me, identifiers, aliases from entities where id = %s",
                              [_require_int(entity_id, "entity_id")]).fetchone()
        if entity is None:
            raise NotFoundError(f"Entity {entity_id} does not exist.")
        if entity["is_me"]:
            raise CorrectionError(f"{entity['name']} is one of your own entries: remove it on Who I am instead.")
        cid = conn.execute(
            """insert into corrections (kind, payload, prior, evidence)
               values ('remove_entity', %s, %s, 'Removed on Companies & people') returning id""",
            [Jsonb({"entity": entity_selector(entity)}),
             Jsonb({"entity_id": entity["id"], "name": entity["name"], "kind": entity["kind"]})]).fetchone()["id"]
        conn.execute("delete from entities where id = %s", [entity["id"]])
        match_payments(conn)  # a bank line's match reads the counterparty's name
    return {"status": "removed", "correction_id": cid,
            "entity": {"id": entity["id"], "name": entity["name"], "kind": entity["kind"]}}


def _is_removed(removed: list[dict], selector: dict) -> bool:
    """True when an active removal is about this entity: they share an identifier or a name."""
    return any(set(r.get("match_keys") or []) & set(selector.get("match_keys") or [])
               or set(r.get("names") or []) & set(selector.get("names") or []) for r in removed)


def _replay_removal(conn: Connection, c: dict) -> None:
    """Removes every entity that is the removed one: the same kind (or none yet), sharing an identifier or a name.
    None left is not a conflict: the documents simply no longer mention it."""
    selector = c["payload"]["entity"]
    kind = selector.get("kind") or "other"
    for e in conn.execute("select id, kind, name, identifiers, aliases from entities where not is_me").fetchall():
        if (kind == "other" or e["kind"] in (kind, "other")) and _is_removed([selector], entity_selector(e)):
            conn.execute("delete from entities where id = %s", [e["id"]])
    _clear_conflict(conn, c["id"])


def _replay_merges(conn: Connection, active: list[dict]) -> list[dict]:
    """Entity merges, first. A merge into an entity the user later removed is left out: there is nothing to merge
    into, and the removal (whose identity includes what was merged in) takes both."""
    removed = [c["payload"]["entity"] for c in active if c["kind"] == "remove_entity"]
    conflicts = []
    for c in active:
        if c["kind"] != "merge_entities":
            continue
        if _is_removed(removed, c["payload"]["target"]):
            _clear_conflict(conn, c["id"])
        elif err := _replay_merge(conn, c):
            conflicts.append(err)
    return conflicts


def _replay_stage_b(conn: Connection, c: dict) -> dict | None:
    cid, kind = c["id"], c["kind"]
    payload, prior = c["payload"] or {}, c["prior"] or {}
    target_key = c["target_key"]

    if kind == "correct_record":
        matches = conn.execute("select * from records where stable_key = %s", [target_key]).fetchall()
        if len(matches) == 0:
            return _save_conflict(conn, cid, "target_missing",
                                  f"Correction #{cid} (correct_record): record {target_key} was not found.")
        if len(matches) > 1:
            return _save_conflict(conn, cid, "target_ambiguous",
                                  f"Correction #{cid} (correct_record): multiple records matched {target_key}.")
        rec = matches[0]
        changes = payload.get("changes") or {}
        if all(_record_field_matches(conn, rec, f, prior.get(f)) for f in changes):
            # Ensure resulting currency invariant still holds after raw extraction.
            res_cur = changes["currency"] if "currency" in changes else rec["currency"]
            res_amts = [changes[f] if f in changes else _money_str(rec[f]) for f in _AMOUNT_FIELDS]
            if any(v is not None for v in res_amts) and res_cur is None:
                return _save_conflict(conn, cid, "prior_mismatch",
                                      f"Correction #{cid} (correct_record): record {target_key} lacks a currency for amounts.")
            ok, err = _apply_record_changes(conn, rec["id"], changes)
            if not ok:
                return _save_conflict(conn, cid, err or "target_missing",
                                      f"Correction #{cid} (correct_record): could not resolve change ({err}).")
            _clear_conflict(conn, cid)
            return None
        if all(_record_field_matches(conn, rec, f, val) for f, val in changes.items()):
            _clear_conflict(conn, cid)
            return None
        return _save_conflict(conn, cid, "prior_mismatch",
                              f"Correction #{cid} (correct_record): record {target_key} no longer matches expected prior values.")

    if kind == "state_fact":
        ok, err = _apply_state_fact(conn, cid, payload)
        if not ok:
            subj_name = (payload.get("subject") or {}).get("display_name") or "subject"
            return _save_conflict(conn, cid, err or "target_missing",
                                  f"Correction #{cid} (state_fact): could not resolve entity for '{subj_name}' ({err}).")
        _clear_conflict(conn, cid)
        return None

    if kind == "retract_fact":
        matches = conn.execute("select * from facts where stable_key = %s", [target_key]).fetchall()
        if len(matches) == 0:
            return _save_conflict(conn, cid, "target_missing",
                                  f"Correction #{cid} (retract_fact): fact {target_key} was not found.")
        if len(matches) > 1:
            return _save_conflict(conn, cid, "target_ambiguous",
                                  f"Correction #{cid} (retract_fact): multiple facts matched {target_key}.")
        conn.execute("delete from facts where id = %s", [matches[0]["id"]])
        _clear_conflict(conn, cid)
        return None

    return None


def replay_all(conn: Connection) -> list[dict]:
    """Replays all active corrections: entity merges first, then record/fact corrections and entity removals in
    chronological order so both pre-removal and post-removal edits match live execution."""
    conn.execute("delete from correction_conflicts")
    active = _active_corrections(conn)
    if not active:
        return []
    conflicts = _replay_merges(conn, active)
    for c in active:
        if c["kind"] == "merge_entities":
            continue
        if c["kind"] == "remove_entity":
            _replay_removal(conn, c)
        elif err := _replay_stage_b(conn, c):
            conflicts.append(err)
    return conflicts


def replay_for_document(conn: Connection, doc_sha256: str) -> list[dict]:
    """Replays active merges and any record/fact corrections targeting `doc_sha256` after resolving one document."""
    active = _active_corrections(conn)
    if not active:
        return []
    prefix = f"doc:{doc_sha256}:"
    conflicts = _replay_merges(conn, active)
    for c in active:
        if c["kind"] in ("correct_record", "retract_fact") and (c["target_key"] or "").startswith(prefix):
            if err := _replay_stage_b(conn, c):
                conflicts.append(err)
    for c in active:
        if c["kind"] == "remove_entity":  # the document may have brought a removed company back
            _replay_removal(conn, c)
    return conflicts


def conflict_count(conn: Connection) -> int:
    return conn.execute("select count(*) as n from correction_conflicts").fetchone()["n"]


def undo_correction(conn: Connection, correction_id: int) -> dict:
    """Appends a revoking entry to corrections and rebuilds Memory A cleanly via resolve_all."""
    from classeur.resolve import resolve_all

    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, current_team()::int)", [LOCK])
        row = conn.execute("select id, kind, payload from corrections where id = %s", [correction_id]).fetchone()
        if row is None:
            raise NotFoundError(f"Correction {correction_id} does not exist.")
        if row["kind"] == "revoke":
            raise ConflictError("A revocation entry cannot be undone.")
        existing = conn.execute("select id from corrections where kind = 'revoke' and replaces_id = %s",
                                [correction_id]).fetchone()
        if existing is not None:
            return {"status": "revoked", "correction_id": correction_id, "revoke_id": existing["id"],
                    "already_revoked": True, "conflicts": conflict_count(conn)}
        if row["kind"] == "confirm_payment":
            conf_id = (row["payload"] or {}).get("confirmation_id")
            if conf_id is not None:
                conn.execute("delete from payment_confirmations where id = %s", [conf_id])
        revoke_id = conn.execute(
            "insert into corrections (kind, replaces_id, evidence) values ('revoke', %s, %s) returning id",
            [correction_id, f"Undo correction #{correction_id}"],
        ).fetchone()["id"]
        resolve_all(conn)
        return {"status": "revoked", "correction_id": correction_id, "revoke_id": revoke_id,
                "already_revoked": False, "conflicts": conflict_count(conn)}


def _correction_summary(row: dict) -> str:
    kind = row["kind"]
    payload, prior = row["payload"] or {}, row["prior"] or {}
    if kind == "merge_entities":
        src = (payload.get("source") or {}).get("display_name") or "?"
        tgt = (payload.get("target") or {}).get("display_name") or "?"
        return f"Merge {src} → {tgt}"
    if kind == "remove_entity":
        return f"Remove {(payload.get('entity') or {}).get('display_name') or '?'}"
    if kind == "confirm_payment":
        inv = payload.get("invoice_label") or f"invoice #{payload.get('invoice_id')}"
        amt = _fmt_money(payload.get("applied_amount"), payload.get("invoice_currency"))
        return f"Confirm payment: {inv} ({amt})"
    if kind == "state_fact":
        subj = (payload.get("subject") or {}).get("display_name") or "?"
        return f"Fact on {subj}: {payload.get('predicate')} = {payload.get('title') or payload.get('value')}"
    if kind == "retract_fact":
        subj = (prior.get("subject") or {}).get("display_name") or "?"
        return f"Retract on {subj}: {prior.get('predicate')} = {prior.get('title') or prior.get('value') or '-'}"
    if kind == "correct_record":
        changes = payload.get("changes") or {}
        parts = []
        for k, v in changes.items():
            shown = v.get("display_name") if isinstance(v, dict) else (v if v is not None else "-")
            parts.append(f"{k}={shown}")
        return f"Record ({row['target_key']}): {', '.join(parts)}"
    return kind


def list_corrections(conn: Connection) -> tuple[list[dict], list[dict]]:
    """Returns (active_conflicts, ledger_entries) for /corrections."""
    rows = conn.execute(
        """select c.id, c.kind, c.target_key, c.payload, c.prior, c.evidence, c.created_at,
                  rev.id as revoke_id, rev.created_at as revoked_at,
                  conf.code as conflict_code, conf.message as conflict_message, conf.recorded_at as conflict_at
           from corrections c
           left join corrections rev on rev.kind = 'revoke' and rev.replaces_id = c.id
           left join correction_conflicts conf on conf.correction_id = c.id
           where c.kind <> 'revoke'
           order by c.id desc"""
    ).fetchall()
    conflicts, entries = [], []
    for r in rows:
        status = "revoked" if r["revoke_id"] is not None else "conflict" if r["conflict_code"] else "active"
        summary = _correction_summary(r)
        entry = {
            "id": r["id"], "kind": r["kind"], "summary": summary, "evidence": r["evidence"],
            "status": status, "created_at": r["created_at"], "revoked_at": r["revoked_at"],
            "conflict_code": r["conflict_code"], "conflict_message": r["conflict_message"],
        }
        entries.append(entry)
        if status == "conflict":
            conflicts.append({
                "correction_id": r["id"], "kind": r["kind"], "summary": summary,
                "code": r["conflict_code"], "message": r["conflict_message"], "recorded_at": r["conflict_at"],
            })
    return conflicts, entries


