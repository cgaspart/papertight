"""Bilingual localization for extracted summaries and upcoming facts.

Reads extraction-time translations first (zero extra LLM calls), then checks the team-scoped Postgres `translations`
cache, and on cache miss translates the missing items in a single fast OpenRouter call with light document context
before storing the results in Postgres so each item is only translated once.
"""
import hashlib
import json
import os
import time
from collections.abc import Callable

from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur import llm as llm_cfg, telemetry
from classeur.extraction import PROVIDER_STRICT, SAMPLING, one_line
from classeur.http import HTTPStatusError, request_json

SUPPORTED_LANGS = frozenset({"en", "fr"})
_LANG_NAMES = {"en": "English", "fr": "French"}
_TIMEOUT_S = 20
_RETRIES = 1
_MAX_OUTPUT_TOKENS = 1_500
_MAX_SNIPPET_CHARS = 800

# Must stay aligned with `types` in web/src/lib/copy.ts. Unknown free-text record types get an LLM-translated type_label.
KNOWN_RECORD_TYPES = frozenset({
    "document", "invoice", "credit_note", "quote", "receipt", "email", "bank_statement", "statement", "contract",
    "other", "payslip", "call", "letter", "report", "financial_statement", "budget", "spreadsheet", "certificate",
    "notice", "policy", "confirmation", "account_confirmation", "warranty", "subscription", "tax_return", "insurance",
    "lease", "amendment", "order", "purchase_order", "delivery_note", "expense_report", "legal_notice", "bank_details",
})

_STR, _INT = {"type": "string"}, {"type": "integer"}


def _null(t: dict) -> dict:
    return {"anyOf": [t, {"type": "null"}]}


def _obj(**props) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_FACTS_SCHEMA = _obj(
    items={
        "type": "array",
        "items": _obj(
            idx=_INT,
            title=_STR,
            description=_null(_STR),
        ),
    }
)

_RECORDS_SCHEMA = _obj(
    items={
        "type": "array",
        "items": _obj(
            idx=_INT,
            summary=_null(_STR),
            type_label=_null(_STR),
        ),
    }
)


def normalize_lang(lang: str | None) -> str | None:
    code = (lang or "").strip().lower()
    return code if code in SUPPORTED_LANGS else None


def _norm_ws(text: str | None) -> str:
    return " ".join((text or "").split()) if isinstance(text, str) else ""


def _hash_parts(parts: list) -> str:
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _happens_day(value) -> str:
    if value is None:
        return ""
    if hasattr(value, "date"):
        return value.date().isoformat()
    return str(value)[:10]


def fact_source_hash(fact: dict) -> str:
    """Stable across resolve_all() and shared between /api/overview and /api/entities/{id}."""
    return _hash_parts([
        "fact_v1",
        fact.get("document_id"),
        fact.get("source"),
        (fact.get("predicate") or "").strip().lower(),
        _norm_ws(fact.get("title")),
        _norm_ws(fact.get("value")),
        _happens_day(fact.get("happens_at")),
    ])


def record_source_hash(doc_filename: str, record_type: str, summary: str, need_type_label: bool) -> str:
    return _hash_parts([
        "record_v1",
        doc_filename or "",
        record_type,
        _norm_ws(summary),
        bool(need_type_label),
    ])


def _cache_get(conn: Connection, lang: str, hashes: list[str]) -> dict[str, dict]:
    unique = list(dict.fromkeys(h for h in hashes if h))
    if not unique:
        return {}
    rows = conn.execute(
        "select source_hash, translated from translations where lang = %s and source_hash = any(%s)",
        [lang, unique],
    ).fetchall()
    return {r["source_hash"]: r["translated"] for r in rows if isinstance(r["translated"], dict)}


def _cache_put(conn: Connection, lang: str, entries: dict[str, dict]) -> None:
    for source_hash, translated in entries.items():
        conn.execute(
            """insert into translations (lang, source_hash, translated)
               values (%s, %s, %s)
               on conflict (team_id, lang, source_hash) do nothing""",
            [lang, source_hash, Jsonb(translated)],
        )


def _openrouter_complete(body: dict) -> dict | None:
    if not llm_cfg.ready():
        return None
    headers = {"Authorization": f"Bearer {llm_cfg.auth_header_key()}"}
    endpoint = f"{llm_cfg.base_url()}/chat/completions"
    for attempt in range(_RETRIES + 1):
        started = time.monotonic()
        try:
            reply = request_json("POST", endpoint, body, headers, _TIMEOUT_S)
        except HTTPStatusError as exc:
            retryable = exc.status == 429 or exc.status >= 500
            telemetry.record_exception("translate.model_error", exc, scoped=True, status=exc.status,
                                       level="warning", elapsed_ms=telemetry.elapsed_ms(started))
            if not retryable or attempt >= _RETRIES:
                return None
        except OSError as exc:
            telemetry.record_exception("translate.model_error", exc, scoped=True,
                                       level="warning", elapsed_ms=telemetry.elapsed_ms(started))
            if attempt >= _RETRIES:
                return None
        else:
            if reply.get("choices"):
                return reply
            telemetry.record("translate.model_error", scoped=True, level="warning",
                             message=f"OpenRouter answered without choices: {reply.get('error')}",
                             elapsed_ms=telemetry.elapsed_ms(started))
            if attempt >= _RETRIES:
                return None
        time.sleep(1.5)
    return None


def _call_json(messages: list[dict], schema_name: str, schema: dict,
               complete: Callable[[dict], dict] | None) -> dict | None:
    body: dict = {
        "model": llm_cfg.translate_model(),
        "messages": messages,
        "max_tokens": _MAX_OUTPUT_TOKENS,
        **SAMPLING,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": schema},
        },
    }
    if (routing := llm_cfg.provider_routing(PROVIDER_STRICT)) is not None:
        body["provider"] = routing
    if llm_cfg.is_openrouter():
        body["reasoning"] = {"enabled": False}
    try:
        reply = complete(body) if complete is not None else _openrouter_complete(body)
    except Exception as exc:
        telemetry.record_exception("translate.model_error", exc, level="warning", scoped=True)
        return None
    if not isinstance(reply, dict):
        return None
    choices = reply.get("choices")
    if not choices or not isinstance(choices, list):
        return None
    content = (choices[0].get("message") or {}).get("content") or ""
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        telemetry.record_exception("translate.parse_error", exc, level="warning", scoped=True)
        return None
    return parsed if isinstance(parsed, dict) else None


def _apply_fact_translation(fact: dict, title: str | None, description: str | None) -> None:
    clean_title = _norm_ws(title) or None
    clean_desc = _norm_ws(description) or None
    if clean_title and clean_desc and clean_desc.lower() == clean_title.lower():
        clean_desc = None
    if clean_title:
        fact["title"] = clean_title
        fact["description"] = clean_desc
        fact["value"] = clean_desc or clean_title


def _fact_context(conn: Connection, facts: list[dict]) -> tuple[dict[int, dict], dict[int, str]]:
    doc_ids = sorted({f["document_id"] for f in facts if isinstance(f.get("document_id"), int)})
    elem_ids = sorted({f["source"] for f in facts if isinstance(f.get("source"), int)})
    docs: dict[int, dict] = {}
    elems: dict[int, str] = {}
    if doc_ids:
        rows = conn.execute(
            """select d.id, d.filename,
                      (select r.type from records r where r.document_id = d.id and r.type <> 'bank_line'
                       order by r.id limit 1) as record_type,
                      (select r.fields->>'summary' from records r where r.document_id = d.id and r.type <> 'bank_line'
                       order by r.id limit 1) as summary
               from documents d where d.id = any(%s)""",
            [doc_ids],
        ).fetchall()
        docs = {r["id"]: r for r in rows}
    if elem_ids:
        rows = conn.execute("select id, text from elements where id = any(%s)", [elem_ids]).fetchall()
        elems = {r["id"]: one_line(r["text"])[:_MAX_SNIPPET_CHARS] for r in rows}
    return docs, elems


def localize_facts(conn: Connection, facts: list[dict], lang: str | None, *,
                   complete: Callable[[dict], dict] | None = None, allow_llm: bool = True) -> list[dict]:
    """Localizes fact title/description/value to `lang` ('en' or 'fr') using extraction translations, Postgres cache,
    and a single batched LLM call on cache miss. Always strips the internal `translations` key from returned dicts."""
    cleaned: list[dict] = []
    embedded_list: list[dict | None] = []
    for fact in facts:
        copy = dict(fact)
        emb = copy.pop("translations", None)
        cleaned.append(copy)
        embedded_list.append(emb if isinstance(emb, dict) else None)

    target = normalize_lang(lang)
    if target is None or not cleaned:
        return cleaned

    pending_indices: list[tuple[int, str]] = []
    for idx, (fact, emb) in enumerate(zip(cleaned, embedded_list, strict=True)):
        if target == "fr":
            fr = emb.get("fr") if isinstance(emb, dict) else None
            if isinstance(fr, dict) and _norm_ws(fr.get("title")):
                _apply_fact_translation(fact, fr.get("title"), fr.get("description"))
                continue
        elif target == "en":
            # Bilingual extraction already writes canonical English in title/description alongside fr.
            if _norm_ws(fact.get("title")) and isinstance(emb, dict) and isinstance(emb.get("fr"), dict):
                continue
        pending_indices.append((idx, fact_source_hash(fact)))

    if not pending_indices:
        return cleaned

    cached = _cache_get(conn, target, [h for _, h in pending_indices])
    missing_by_hash: dict[str, list[int]] = {}
    for idx, h in pending_indices:
        hit = cached.get(h)
        if hit and _norm_ws(hit.get("title")):
            _apply_fact_translation(cleaned[idx], hit.get("title"), hit.get("description"))
        else:
            missing_by_hash.setdefault(h, []).append(idx)

    if not missing_by_hash or not allow_llm:
        return cleaned

    unique_items = [(h, idxs[0], idxs) for h, idxs in missing_by_hash.items()]
    docs, elems = _fact_context(conn, [cleaned[first_idx] for _, first_idx, _ in unique_items])

    payload = []
    for pos, (_, first_idx, _) in enumerate(unique_items):
        fact = cleaned[first_idx]
        doc = docs.get(fact.get("document_id")) if isinstance(fact.get("document_id"), int) else None
        snippet = elems.get(fact.get("source")) if isinstance(fact.get("source"), int) else None
        payload.append({
            "idx": pos,
            "predicate": fact.get("predicate"),
            "title": fact.get("title"),
            "description": fact.get("description"),
            "value": fact.get("value"),
            "happens_at": _happens_day(fact.get("happens_at")) or None,
            "party": fact.get("who_name") or fact.get("subject_name"),
            "document": doc["filename"] if doc else None,
            "document_type": doc["record_type"] if doc else None,
            "document_summary": doc["summary"] if doc else None,
            "source_passage": snippet,
        })

    lang_name = _LANG_NAMES[target]
    system = (
        f"You localize upcoming document timeline items into natural, idiomatic {lang_name} for a small business app.\n"
        f"- For each item, write a short sentence-case title (3-8 words) in {lang_name} naming what happens, using the "
        "document context. Never return a bare date or cryptic fragment, and do not repeat happens_at.\n"
        f"- Write description as one concise sentence in {lang_name} adding concrete context (product, contract, "
        "account, amount, or action) without repeating title or just stating the date, or null if title says everything.\n"
        "- Preserve company and person names, product names, reference numbers, and currency amounts accurately.\n"
        f"- If an item already has a clear, natural {lang_name} title and description, keep its meaning cleanly.\n"
        "- Do not use em dashes. Return JSON matching the schema."
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps({"items": payload}, ensure_ascii=False)},
    ]
    parsed = _call_json(messages, "fact_translations", _FACTS_SCHEMA, complete)
    if not parsed or not isinstance(parsed.get("items"), list):
        return cleaned

    to_store: dict[str, dict] = {}
    for item in parsed["items"]:
        if not isinstance(item, dict):
            continue
        pos = item.get("idx")
        if type(pos) is not int or not (0 <= pos < len(unique_items)):
            continue
        title = _norm_ws(item.get("title")) or None
        desc = _norm_ws(item.get("description")) or None
        if title and desc and desc.lower() == title.lower():
            desc = None
        if not title:
            continue
        source_hash, _, idxs = unique_items[pos]
        to_store[source_hash] = {"title": title, "description": desc}
        for idx in idxs:
            _apply_fact_translation(cleaned[idx], title, desc)

    if to_store:
        _cache_put(conn, target, to_store)
    return cleaned


def localize_records(conn: Connection, doc_filename: str, records: list[dict], lang: str | None, *,
                     complete: Callable[[dict], dict] | None = None) -> list[dict]:
    """Localizes `fields.summary` (and `fields.type_label` for custom record types) for "What papertight read".
    Always strips internal `summary_i18n` from returned record field copies."""
    cleaned: list[dict] = []
    i18n_list: list[dict | None] = []
    for rec in records:
        copy = dict(rec)
        fields = dict(copy.get("fields") or {}) if isinstance(copy.get("fields"), dict) else {}
        summary_i18n = fields.pop("summary_i18n", None)
        copy["fields"] = fields
        cleaned.append(copy)
        i18n_list.append(summary_i18n if isinstance(summary_i18n, dict) else None)

    target = normalize_lang(lang)
    if target is None or not cleaned:
        return cleaned

    pending: list[tuple[int, str, bool, bool]] = []
    for idx, (rec, summary_i18n) in enumerate(zip(cleaned, i18n_list, strict=True)):
        fields = rec["fields"]
        raw_summary = _norm_ws(fields.get("summary"))
        rec_type = (rec.get("type") or "").strip().lower()
        need_type = bool(rec_type) and rec_type not in KNOWN_RECORD_TYPES

        need_summary = False
        if raw_summary:
            if target == "fr" and isinstance(summary_i18n, dict) and _norm_ws(summary_i18n.get("fr")):
                fields["summary"] = _norm_ws(summary_i18n["fr"])
            elif target == "en" and isinstance(summary_i18n, dict) and (
                _norm_ws(summary_i18n.get("en")) or _norm_ws(summary_i18n.get("fr"))
            ):
                if _norm_ws(summary_i18n.get("en")):
                    fields["summary"] = _norm_ws(summary_i18n["en"])
            else:
                need_summary = True

        if need_summary or need_type:
            h = record_source_hash(doc_filename, rec_type, raw_summary if need_summary else "", need_type)
            pending.append((idx, h, need_summary, need_type))

    if not pending:
        return cleaned

    cached = _cache_get(conn, target, [h for _, h, _, _ in pending])
    missing_by_hash: dict[str, list[tuple[int, bool, bool]]] = {}
    for idx, h, need_summary, need_type in pending:
        hit = cached.get(h)
        if hit and (not need_summary or _norm_ws(hit.get("summary"))) and (not need_type or _norm_ws(hit.get("type_label"))):
            if need_summary and _norm_ws(hit.get("summary")):
                cleaned[idx]["fields"]["summary"] = _norm_ws(hit["summary"])
            if need_type and _norm_ws(hit.get("type_label")):
                cleaned[idx]["fields"]["type_label"] = _norm_ws(hit["type_label"])
        else:
            missing_by_hash.setdefault(h, []).append((idx, need_summary, need_type))

    if not missing_by_hash:
        return cleaned

    unique_items = [(h, entries[0], entries) for h, entries in missing_by_hash.items()]
    payload = []
    for pos, (_, (first_idx, need_summary, need_type), _) in enumerate(unique_items):
        rec = cleaned[first_idx]
        payload.append({
            "idx": pos,
            "filename": doc_filename,
            "type": rec.get("type"),
            "summary": _norm_ws(rec["fields"].get("summary")) if need_summary else None,
            "need_type_label": need_type,
        })

    lang_name = _LANG_NAMES[target]
    system = (
        f"You localize document reading summaries into natural, idiomatic {lang_name} for a small business app.\n"
        f"- When summary is provided, write one short, plain {lang_name} sentence with the same meaning. Preserve "
        "company and person names, document numbers, dates, and amounts. If summary is null, return null.\n"
        f"- When need_type_label is true, return type_label as a short sentence-case document type name in {lang_name} "
        "(translating the snake_case type using the filename/summary for context). Otherwise return null.\n"
        "- Do not use em dashes. Return JSON matching the schema."
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps({"items": payload}, ensure_ascii=False)},
    ]
    parsed = _call_json(messages, "record_translations", _RECORDS_SCHEMA, complete)
    if not parsed or not isinstance(parsed.get("items"), list):
        return cleaned

    to_store: dict[str, dict] = {}
    for item in parsed["items"]:
        if not isinstance(item, dict):
            continue
        pos = item.get("idx")
        if type(pos) is not int or not (0 <= pos < len(unique_items)):
            continue
        source_hash, (_, need_summary, need_type), entries = unique_items[pos]
        tr_summary = _norm_ws(item.get("summary")) or None if need_summary else None
        tr_type = _norm_ws(item.get("type_label")) or None if need_type else None
        if (need_summary and not tr_summary) and (need_type and not tr_type):
            continue
        stored: dict[str, str] = {}
        if tr_summary:
            stored["summary"] = tr_summary
        if tr_type:
            stored["type_label"] = tr_type
        if not stored:
            continue
        to_store[source_hash] = stored
        for idx, want_summary, want_type in entries:
            if want_summary and tr_summary:
                cleaned[idx]["fields"]["summary"] = tr_summary
            if want_type and tr_type:
                cleaned[idx]["fields"]["type_label"] = tr_type

    if to_store:
        _cache_put(conn, target, to_store)
    return cleaned
