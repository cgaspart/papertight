"""Memory A resolution, no AI: turns each stored answer into entities, records, facts and links, and says whether a
document was sent or received. It re-runs from the stored answers whenever "who I am" changes."""
import difflib
import re
from collections import Counter

from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur.corrections import (LOCK, bank_line_signature, currency_code, entity_names, fact_signature, fact_text,
                                  fact_translations, merge_identifiers, money_decimal, parse_when, record_key,
                                  replay_all, replay_for_document)
from classeur.identity import load_me, match_keys, norm_name, normalize_identifiers
from classeur.payments import match_payments

CLOSE = 0.88         # names this alike (difflib ratio, after norm_name) are the same company or person
SENT, RECEIVED = {"seller", "sender"}, {"buyer", "recipient"}
BANK_STATEMENT_TYPES = frozenset({"bank_statement", "credit_card_statement", "card_statement", "account_statement"})
_names = entity_names
_merge = merge_identifiers
_money = money_decimal
_currency = currency_code
_SAFE_LABEL = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def _safe_label(value, *, default: str) -> str:
    """Normalizes LLM-emitted type/predicate labels and rejects prompt-injection strings or control chars."""
    if not isinstance(value, str):
        return default
    raw = re.sub(r"[ \t]+", "_", value.strip().lower())
    return raw if _SAFE_LABEL.fullmatch(raw) else default


def direction_of(parties: list[dict]) -> str | None:
    mine = {p["role"].strip().lower() for p in parties if p["is_me"]}
    sent, received = bool(mine & SENT), bool(mine & RECEIVED)
    return "sent" if sent and not received else "received" if received and not sent else None


def _same_person_name(norm: str, entity: dict) -> bool:
    """Matches 'LAST FIRST' against 'First Last' for your own person profile (at least two words), and a full name
    with middle names ('MARTIN ALEX JEAN CLAIRE', on a travel receipt) against 'Alex Martin'."""
    if entity.get("kind") != "person":
        return False
    words = set(norm.split())
    return len(words) >= 2 and any(len(set(n.split())) >= 2 and set(n.split()) <= words for n in _names(entity))


def _scrub_shared_identifiers(raw_parties: list[dict]) -> list[dict]:
    """Drops any identifier duplicated across two differently named parties in the same document, so a model copying
    the buyer's VAT onto the seller (or a dummy email onto both) can never merge two distinct parties."""
    prepared = []
    owners: dict[str, set[str]] = {}
    for p in raw_parties:
        kind = (p.get("kind") or "other").strip().lower() or "other"
        norm = norm_name(p.get("name") or "")
        ids = normalize_identifiers(p.get("identifiers") or {})
        keys = match_keys(ids, kind)
        prepared.append((p, kind, norm, ids))
        if norm:
            for k in keys:
                owners.setdefault(k, set()).add(norm)
    conflicted = {k for k, names in owners.items() if len(names) > 1}
    if not conflicted:
        return [p | {"identifiers": ids} for p, _, _, ids in prepared]
    cleaned = []
    for p, kind, _, ids in prepared:
        kept: dict = {}
        for field, val in ids.items():
            if isinstance(val, list):
                items = [v for v in val if not (match_keys({field: [v]}, kind) & conflicted)]
                if items:
                    kept[field] = items
            elif not (match_keys({field: val}, kind) & conflicted):
                kept[field] = val
        cleaned.append(p | {"identifiers": kept})
    return cleaned


def _entity_for(conn: Connection, party: dict, me: list[dict]) -> tuple[int, bool]:
    """The entity a party is, and whether it is you. A new one when nothing matches."""
    name = (party.get("name") or "").strip()
    kind = (party.get("kind") or "other").strip().lower() or "other"
    ids = normalize_identifiers(party.get("identifiers") or {})
    keys, norm = match_keys(ids, kind), norm_name(name)
    # Which of you, if any (your rows are never changed by a document): the one with this name and kind, then one of
    # this kind sharing an identifier, then any that shares an identifier or a name.
    for fits in (lambda m: m["kind"] == kind and norm and (norm in _names(m) or _same_person_name(norm, m)),
                 lambda m: m["kind"] == kind and keys & match_keys(m["identifiers"], m["kind"]),
                 lambda m: keys & match_keys(m["identifiers"], m["kind"])
                 or (norm and (norm in _names(m) or _same_person_name(norm, m)))):
        if (m := next((m for m in me if fits(m)), None)) is not None:
            return m["id"], True
    # A name read from a fact or a link (kind "other") may be any known entity; otherwise the kind must agree, so a
    # person never merges into a company through a shared email or phone.
    same = (lambda e: True) if kind == "other" else (lambda e: e["kind"] == kind)
    # ponytail: scans every entity; a pg_trgm index when there are thousands
    rows = conn.execute("select id, kind, name, aliases, identifiers from entities where not is_me order by id").fetchall()
    match = (next((e for e in rows if same(e) and keys & match_keys(e["identifiers"], e["kind"])), None)
             or next((e for e in rows if same(e) and norm and norm in _names(e)), None))
    if match is None and norm and kind != "person":  # a close spelling, never for people ("Martin"/"Martine")
        digits = re.findall(r"\d+", norm)  # "SCI Les Lilas 2" is not "SCI Les Lilas 3"
        ratio, best = max(((difflib.SequenceMatcher(None, norm, n).ratio(), e)
                           for e in rows if same(e) and e["kind"] != "person"
                           for n in _names(e) if re.findall(r"\d+", n) == digits),
                          default=(0.0, None), key=lambda pair: pair[0])
        match = best if ratio >= CLOSE else None
    if match is None:
        return conn.execute("insert into entities (kind, name, identifiers) values (%s, %s, %s) returning id",
                            [kind, name, Jsonb(ids)]).fetchone()["id"], False
    aliases = match["aliases"] + ([name] if name and name not in [match["name"], *match["aliases"]] else [])
    conn.execute("update entities set identifiers = %s, aliases = %s where id = %s",
                 [Jsonb(_merge(match["identifiers"], ids)), aliases, match["id"]])
    return match["id"], False


def _pick_own(candidates: list[dict], *, fallback_companies: list[dict] = ()) -> int | None:
    """When a document names both a personal and a company own-entity on the same side (for example
    'Jane Doe / CEO / Acme Ltd'), prefer the company over the person."""
    company = next((p["id"] for p in candidates if p.get("entity_kind") == "company"), None)
    if company is not None:
        return company
    if fallback_companies:
        return fallback_companies[0]["id"]
    return next((p["id"] for p in candidates), None)


def _resolve(conn: Connection, document_id: int, me: list[dict]) -> None:
    doc = conn.execute("select sha256, created_at, extraction from documents where id = %s", [document_id]).fetchone()
    conn.execute("delete from records where document_id = %s", [document_id])  # its facts and links go with them
    if doc is None or not doc["extraction"]:
        return
    sha = doc["sha256"]
    out = doc["extraction"]["output"]
    valid = {r["id"] for r in conn.execute("select id from elements where document_id = %s", [document_id])}

    def ref(value) -> int | None:  # a citation must point into this document, never another one
        return value if isinstance(value, int) and not isinstance(value, bool) and value in valid else None

    me_kinds = {m["id"]: (m.get("kind") or "other").strip().lower() for m in me}
    parties = []
    for p in _scrub_shared_identifiers(out.get("parties") or []):
        entity, is_me = _entity_for(conn, p, me)
        ekind = me_kinds.get(entity) if is_me else (p.get("kind") or "other").strip().lower()
        parties.append({**p, "id": entity, "is_me": is_me, "entity_kind": ekind, "norm": norm_name(p.get("name") or "")})
    mine = [p for p in parties if p["is_me"]]
    my_sellers = [p for p in mine if p["role"].strip().lower() in SENT]
    my_buyers = [p for p in mine if p["role"].strip().lower() in RECEIVED]
    if my_sellers and my_buyers and not {p["id"] for p in my_sellers} & {p["id"] for p in my_buyers}:
        # Between two of your entities (a holding billing its company): seen from the seller.
        direction, own, counterparty = "sent", _pick_own(my_sellers), _pick_own(my_buyers)
    else:
        direction = direction_of(parties)
        side = {"sent": my_sellers, "received": my_buyers}.get(direction, mine)
        opposite = RECEIVED if direction == "sent" else SENT if direction == "received" else set()
        fallback_companies = [p for p in mine if p["entity_kind"] == "company" and p["role"].strip().lower() not in opposite]
        own = _pick_own(side, fallback_companies=fallback_companies)
        others = [p for p in parties if not p["is_me"]]
        other_side = RECEIVED if direction == "sent" else SENT if direction == "received" else set()
        counterparty = next((p["id"] for p in others if p["role"].strip().lower() in other_side), None) \
            or next((p["id"] for p in others if (p.get("kind") or "").lower() == "company"), None) \
            or next((p["id"] for p in others), None)

    def named(name: str | None) -> int | None:
        """This document's party of that name, else the entity of that name."""
        norm = norm_name(name or "")
        if not norm:
            return None
        found = next((p["id"] for p in parties if p["norm"] == norm), None)
        if found is None:
            ratio, best = max(((difflib.SequenceMatcher(None, norm, p["norm"]).ratio(), p["id"]) for p in parties),
                              default=(0.0, None))
            found = best if ratio >= CLOSE else None
        return found if found is not None else _entity_for(conn, {"name": name, "kind": "other"}, me)[0]

    cited = [x.get("ref") for key in ("parties", "facts", "links", "bank_lines") for x in out.get(key) or []]
    amounts = out.get("amounts") or {}
    fields = {**(out.get("fields") if isinstance(out.get("fields"), dict) else {}), "summary": out.get("summary"),
              # every other party's name: a card label may name the platform rather than the seller (payments.py)
              "parties": list(dict.fromkeys(p["name"].strip() for p in parties
                                            if not p["is_me"] and (p.get("name") or "").strip()
                                            and p["role"].strip().lower() != "bank"))}
    if isinstance(out.get("summary_fr"), str) and out["summary_fr"].strip():
        fields["summary_i18n"] = {"fr": " ".join(out["summary_fr"].split())}
    if doc["extraction"].get("truncated"):
        fields["truncated"] = True
    occurred = parse_when(out.get("occurred_at"))
    doc_type = _safe_label(out.get("type"), default="other")
    record = conn.execute(
        """insert into records (document_id, type, occurred_at, counterparty, own_entity, direction, amount_net,
                                amount_tax, amount_gross, currency, fields, sources, stable_key)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id""",
        [document_id, doc_type, occurred, counterparty, own,
         direction, _money(amounts.get("net")), _money(amounts.get("tax")), _money(amounts.get("gross")),
         _currency(amounts.get("currency")), Jsonb(fields), sorted({r for x in cited if (r := ref(x))}),
         record_key(sha)],
    ).fetchone()["id"]

    holders = {p["id"] for p in mine if p["role"].strip().lower() == "account_holder"}
    bank_owner = next(iter(holders)) if len(holders) == 1 else None
    bank_lines = (out.get("bank_lines") or []) if doc_type in BANK_STATEMENT_TYPES else []
    holder_parties = [p for p in parties if p["role"].strip().lower() == "account_holder"]
    id_refs = {ref(p.get("ref")) for p in holder_parties}
    id_refs.update(ref(line.get("ref")) for line in bank_lines if line.get("transaction_id") or line.get("account_id"))
    id_refs.discard(None)
    printed = {r["id"]: "".join(r["text"].upper().split()) for r in conn.execute(
        "select id,text from elements where document_id=%s and id=any(%s)", [document_id, list(id_refs)])} if id_refs else {}

    def printed_id(value, source):
        token = "".join(value.upper().split()) if isinstance(value, str) else ""
        return token if len(token) >= 4 and token in printed.get(ref(source), "") else None

    accounts = {account for p in holder_parties for iban in (p.get("identifiers") or {}).get("iban") or []
                if (account := printed_id(iban, p.get("ref")))}
    statement_account = next(iter(accounts)) if len(accounts) == 1 else None
    line_counts: Counter[str] = Counter()
    for line in bank_lines:
        amount = _money(line.get("amount"))
        sig = bank_line_signature(line)
        key = f"doc:{sha}:bank:{sig}:{line_counts[sig]}"
        line_counts[sig] += 1
        bank_fields = {"label": line.get("label")}
        if transaction := printed_id(line.get("transaction_id"), line.get("ref")):
            bank_fields["transaction_id"] = transaction
        if account := printed_id(line.get("account_id"), line.get("ref")) or statement_account:
            bank_fields["account_id"] = account
        conn.execute(
            """insert into records (document_id, type, occurred_at, direction, amount_gross, currency, fields, sources, own_entity,
                                    stable_key)
               values (%s, 'bank_line', %s, %s, %s, %s, %s, %s, %s, %s)""",
            [document_id, parse_when(line.get("date")),
             None if not amount else "received" if amount > 0 else "sent", amount, _currency(line.get("currency")),
             Jsonb(bank_fields), [r] if (r := ref(line.get("ref"))) else [], bank_owner, key])

    stated = occurred or doc["created_at"]
    fact_counts: Counter[str] = Counter()
    for f in out.get("facts") or []:
        subject = named(f.get("subject"))
        predicate = _safe_label(f.get("predicate"), default="")
        if subject is None or not predicate:
            continue
        sig = fact_signature(f)
        key = f"doc:{sha}:fact:{sig}:{fact_counts[sig]}"
        fact_counts[sig] += 1
        title, value = fact_text(f)
        translations = fact_translations(f)
        conn.execute(
            """insert into facts (subject, predicate, object, title, value, translations, happens_at, stated_at,
                                  record_id, source, stable_key)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [subject, predicate, named(f.get("object")), title, value,
             Jsonb(translations) if translations else None, parse_when(f.get("happens_at")), stated, record,
             ref(f.get("ref")), key])

    for link in out.get("links") or []:
        a, b = named(link.get("from")), named(link.get("to"))
        link_type = _safe_label(link.get("type"), default="")
        if a is None or b is None or a == b or not link_type:
            continue
        conn.execute("""insert into links (type, from_entity, to_entity, record_id, source)
                        values (%s, %s, %s, %s, %s)""",
                     [link_type, a, b, record, ref(link.get("ref"))])


def resolve_document(conn: Connection, document_id: int) -> None:
    """Replaces what was read from this document with what its stored answer says now, then replays corrections."""
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, current_team()::int)", [LOCK])
        _resolve(conn, document_id, load_me(conn))
        row = conn.execute("select sha256 from documents where id = %s", [document_id]).fetchone()
        if row is not None:
            replay_for_document(conn, row["sha256"])


def resolve_all(conn: Connection) -> int:
    """Rebuilds every entity, record, fact and link from the stored answers, replays active corrections in order
    (entity merges -> record & fact corrections), then matches the payments again."""
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, current_team()::int)", [LOCK])
        conn.execute("delete from records")  # the facts and links read from documents go with them
        conn.execute("delete from facts")  # who owns which of your entities (owns links, no record) stays
        conn.execute("delete from entities where not is_me")
        me = load_me(conn)
        ids = [r["id"] for r in conn.execute("select id from documents where extraction is not null order by id")]
        for document_id in ids:
            _resolve(conn, document_id, me)
        replay_all(conn)
        match_payments(conn)
    return len(ids)
