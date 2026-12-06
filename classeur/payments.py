"""Invoices matched to the bank lines that paid them: exact amount, sign, date window and the label. A line that
fits no invoice, or several equally, stays unmatched: flagged, never guessed."""
import re
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from psycopg import Connection

from classeur.identity import FREE_MAIL, norm_name

PAYABLE = ("invoice", "receipt")
DAYS_BEFORE = 7      # a line this long before the invoice date can still pay it (advance payments)
DAYS_AFTER = 120
FX_DAYS_BEFORE = 7   # card settlements in another currency clear within a tight window around the invoice date
FX_DAYS_AFTER = 14
MIN_SCORE = 0.5
FX_MIN_SCORE = 1.0
_LOOKALIKE = str.maketrans("АВЕКМНОРСТУХЗШаеорсух", "ABEKMHOPCTYXZWaeopcyx")
_DOMAIN_NOISE = frozenset({"www", "com", "net", "org", "io", "ai", "co", "eu", "fr", "de", "uk", "bg", "app", "http",
                           "https", "mail", "billing", "support", "invoice", "invoices", "pay", "payments"})
_TRAILING_TLD = re.compile(r"\.(?:com|net|org|io|ai|co|eu|fr|de|uk|bg|app)\b", re.I)
_QUOTED_AMOUNT = re.compile(r"(?<!\d)(\d{1,3}(?:[ .,]\d{3})*[.,]\d{2}|\d+[.,]\d{2})\s*([A-Z]{3})\b")
_DESCRIPTOR_NOISE = frozenset({
    # Banking and card boilerplate (EN, FR, BG) and common payment hub cities.
    "pos", "vir", "virement", "sepa", "prlv", "prelevement", "carte", "card", "paiement", "payment", "payments",
    "debit", "credit", "transfer", "deposit", "purchase", "refund", "original", "subscr", "subscription", "online",
    "billing", "invoice", "facture", "visa", "mastercard", "amex", "paypal", "stripe", "sumup", "square",
    "dublin", "amsterdam", "london", "paris", "luxembourg", "singapore", "ireland", "netherlands", "francisco",
    "транзакция", "транзакции", "карти", "карли", "пос", "плащане", "курс", "сметка", "такса", "превод",
})


def quoted_amounts(label: str) -> set[tuple[Decimal, str]]:
    """Amounts a card label prints in the original purchase currency (e.g. '25.00 USD')."""
    found: set[tuple[Decimal, str]] = set()
    for number, currency in _QUOTED_AMOUNT.findall((label or "").translate(_LOOKALIKE)):
        digits = re.sub(r"[ .,]", "", number)
        if len(digits) >= 3:
            found.add((Decimal(digits[:-2] + "." + digits[-2:]), currency))
    return found


def _alnum(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def _label_tokens(label: str) -> tuple[list[str], set[str], set[str]]:
    """Normalized words, adjacent word pairs, and dot-split domain stems from a bank label."""
    translated = (label or "").translate(_LOOKALIKE)
    words = norm_name(translated).split()
    pairs = {a + b for a, b in zip(words, words[1:])}
    domains: set[str] = set()
    for raw in translated.split():
        if "." not in raw:
            continue
        cleaned = re.sub(r"^[^a-z0-9]+|[^a-z0-9]+$", "", raw.casefold())
        for segment in cleaned.split("."):
            if not segment or segment in _DOMAIN_NOISE:
                continue
            parts = [p for p in re.split(r"[^a-z0-9]+", segment) if p and p not in _DOMAIN_NOISE]
            for part in parts:
                if len(part) >= 3:
                    domains.add(part)
            if len(parts) >= 2:
                joined = "".join(parts)
                if len(joined) >= 4:
                    domains.add(joined)
    return words, pairs, domains


def _edit_distance_le_1(a: str, b: str) -> bool:
    """True if `a` and `b` differ by at most one character edit (substitution, insertion, or deletion)."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diffs = 0
        for ca, cb in zip(a, b):
            if ca != cb:
                diffs += 1
                if diffs > 1:
                    return False
        return True
    short, long = (a, b) if la < lb else (b, a)
    i = j = diffs = 0
    while i < len(short) and j < len(long):
        if short[i] == long[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


def _identifier_stems(identifiers: dict | None) -> tuple[list[str], set[str]]:
    """Returns (normalized IBANs, company domain/email stems) from an entity's identifiers dict."""
    if not isinstance(identifiers, dict):
        return [], set()
    ibans = []
    for raw in identifiers.get("iban") or []:
        code = _alnum(str(raw))
        if len(code) >= 14:
            ibans.append(code)
    stems: set[str] = set()
    raw_domains = list(identifiers.get("domains") or [])
    for email in identifiers.get("emails") or []:
        if isinstance(email, str) and "@" in email:
            dom = email.rsplit("@", 1)[1].strip().casefold()
            if dom and dom not in FREE_MAIL:
                raw_domains.append(dom)
    for raw in raw_domains:
        if not isinstance(raw, str):
            continue
        cleaned = re.sub(r"^https?://", "", raw.strip().casefold()).split("/", 1)[0]
        if cleaned in FREE_MAIL:
            continue
        for seg in cleaned.split("."):
            if not seg or seg in _DOMAIN_NOISE:
                continue
            parts = [p for p in re.split(r"[^a-z0-9]+", seg) if p and p not in _DOMAIN_NOISE]
            for part in parts:
                if len(part) >= 4:
                    stems.add(part)
            if len(parts) >= 2:
                joined = "".join(parts)
                if len(joined) >= 4:
                    stems.add(joined)
    return ibans, stems


def _descriptor_tokens(label: str) -> set[str]:
    """Distinctive alphabetic merchant tokens (>= 5 letters) from a bank label, stripping boilerplate and codes."""
    words, _, domains = _label_tokens(label)
    out = set()
    for token in (*words, *domains):
        if len(token) >= 5 and token.isalpha() and token not in _DESCRIPTOR_NOISE and token not in _DOMAIN_NOISE:
            out.add(token)
    return out


def _learned_aliases(conn: Connection) -> dict[int, set[str]]:
    """Learns recurring bank descriptor tokens per counterparty from this team's own past payment confirmations.
    Tokens shared by more than one counterparty are dropped as generic noise."""
    rows = conn.execute(
        """select r.counterparty, c.bank_label
           from payment_confirmations c
           join records r on r.document_id = c.invoice_document and r.type <> 'bank_line'
           where r.counterparty is not null and c.bank_label is not null and c.bank_label <> ''""").fetchall()
    owners: dict[str, set[int]] = defaultdict(set)
    for r in rows:
        for tok in _descriptor_tokens(r["bank_label"]):
            owners[tok].add(r["counterparty"])
    learned: dict[int, set[str]] = defaultdict(set)
    for tok, cps in owners.items():
        if len(cps) == 1:
            learned[next(iter(cps))].add(tok)
    return learned


def _brand_fits(brand: str, words: list[str], pairs: set[str], vocab: set[str]) -> bool:
    if len(brand) < 4:
        return False
    if brand in vocab or brand in pairs or any(t.endswith(brand) for t in words):
        return True
    if len(brand) >= 6:
        # Prefix truncation on card descriptors (e.g. HIGGSFIEL -> HIGGSFIELD) or 1-char OCR typo (AIRENB -> AIRBNB).
        # Insert/delete requires >= 8 letters so short name pairs like "Martin" / "Martine" never collide.
        for tok in vocab:
            if len(tok) >= 6:
                if len(tok) < len(brand) and brand.startswith(tok) and len(tok) / len(brand) >= 0.75:
                    return True
                if tok.isalpha() and brand.isalpha() and (len(tok) == len(brand) or min(len(tok), len(brand)) >= 8):
                    if _edit_distance_le_1(brand, tok):
                        return True
    return False


def _score(invoice: dict, label: str, *, learned: set[str] | None = None, line_counterparty: int | None = None) -> float:
    """How well the label identifies the counterparty via IBAN, domains, legal/trade names, card mangling, OCR typos,
    invoice number, explicit bank-line counterparty, or previously confirmed descriptors for this counterparty."""
    words, pairs, domains = _label_tokens(label)
    vocab = set(words) | domains
    translated_label = (label or "").translate(_LOOKALIKE)
    label_alnum = _alnum(translated_label)

    # Layer 1: Deterministic identifiers printed on the invoice (IBAN, company domains, non-free email domains).
    ibans, id_stems = _identifier_stems(invoice.get("identifiers"))
    iban_bonus = 2.0 if any(iban in label_alnum for iban in ibans) else 0.0

    shares = []
    if line_counterparty and invoice.get("counterparty") and line_counterparty == invoice.get("counterparty"):
        shares.append(1.0)
    if id_stems and any(_brand_fits(stem, words, pairs, vocab) for stem in id_stems):
        shares.append(1.0)
    # Layer 3: Learned recurring descriptor tokens confirmed previously for this counterparty.
    if learned and (learned & vocab):
        shares.append(1.0)

    # Layer 2: Legal/trade names, aliases, and other parties (with raw + TLD-stripped stems, truncation, 1-edit OCR).
    names = [invoice["name"], *(invoice["aliases"] or []), *((invoice["fields"] or {}).get("parties") or [])]
    for n in names:
        if not n:
            continue
        translated = n.translate(_LOOKALIKE)
        variants = dict.fromkeys((translated, _TRAILING_TLD.sub("", translated)))
        for variant in variants:
            w = norm_name(variant).split()
            if not w:
                continue
            brand = w[0]
            joined = "".join(w[:2]) if len(w) >= 2 else ""
            named = _brand_fits(brand, words, pairs, vocab) or (
                len(joined) >= 4 and (joined in vocab or joined in pairs or any(t.endswith(joined) for t in vocab))
            )
            shares.append(1.0 if named else len(set(w) & vocab) / len(set(w)))

    number = _alnum(str((invoice["fields"] or {}).get("number") or ""))
    tokens = {_alnum(t) for t in translated_label.split()}
    # A short number only counts as a whole word of the label: "F1" must not match "F12345".
    has_number = bool(number) and (number in tokens or (len(number) >= 5 and number in label_alnum))
    return max(shares, default=0.0) + iban_bonus + (1.0 if has_number else 0.0)


def match_payments(conn: Connection) -> int:
    with conn.transaction():
        _lock_team(conn)
        conn.execute("delete from links where type = 'paid_by'")
        invoices = conn.execute(
            """select r.id, r.direction, r.own_entity, r.counterparty, r.amount_gross, r.currency, r.occurred_at,
                      r.fields, e.name, e.aliases, e.identifiers
               from records r left join entities e on e.id = r.counterparty
               where r.type = any(%s) and r.direction is not null and r.amount_gross > 0
                 and not exists (select from payment_confirmations c where c.invoice_document=r.document_id)
                 and r.currency is not null and r.occurred_at is not null""", [list(PAYABLE)]).fetchall()
        learned = _learned_aliases(conn)
        lines = conn.execute(
            """select id, own_entity, counterparty, amount_gross, currency, occurred_at, fields from records b
               where type = 'bank_line' and amount_gross <> 0 and occurred_at is not null
                 and not exists (select from payment_confirmations c
                                 where c.bank_document=b.document_id and
                                   c.bank_key in (b.stable_key,payment_reference(b.fields,b.amount_gross,b.currency)))
               order by occurred_at, id""").fetchall()
        overlaps = defaultdict(set)
        for row in conn.execute("select id, other_id from overlapping_bank_lines"):
            overlaps[row["id"]].add(row["other_id"])
        unavailable = {r["id"] for r in conn.execute(
            """select b.id from records b join payment_confirmations c
               on b.document_id=c.bank_document and
                 c.bank_key in (b.stable_key,payment_reference(b.fields,b.amount_gross,b.currency))
               where b.type='bank_line'""")}
        used, matched = set(), 0
        unmatched_lines = []
        # Pass 1: exact same-currency matches.
        for line in lines:
            if overlaps.get(line["id"], set()) & unavailable:
                continue
            money_out = line["amount_gross"] < 0
            candidates = [i for i in invoices if i["id"] not in used and i["currency"] == line["currency"]
                          and (not i["own_entity"] or not line["own_entity"] or i["own_entity"] == line["own_entity"])
                          and i["amount_gross"] == abs(line["amount_gross"])
                          and (i["direction"] == "received") == money_out  # we pay what we receive
                          and timedelta(days=-DAYS_BEFORE) <= line["occurred_at"] - i["occurred_at"]
                          <= timedelta(days=DAYS_AFTER)]
            label = (line["fields"] or {}).get("label") or ""
            scored = sorted(((_score(i, label, learned=learned.get(i["counterparty"]),
                                     line_counterparty=line["counterparty"]), i["id"]) for i in candidates), reverse=True)
            if not scored or scored[0][0] < MIN_SCORE or (len(scored) > 1 and scored[1][0] == scored[0][0]):
                unmatched_lines.append(line)
                continue
            score, invoice = scored[0]
            conn.execute("insert into links (type, from_record, to_record, confidence) values ('paid_by', %s, %s, %s)",
                         [invoice, line["id"], min(score, 1.0)])
            used.add(invoice)
            unavailable.add(line["id"])
            matched += 1
        # Pass 2: unambiguous foreign-currency card payments whose label quotes the exact invoice amount and currency.
        for line in unmatched_lines:
            if line["id"] in unavailable or (overlaps.get(line["id"], set()) & unavailable):
                continue
            label = (line["fields"] or {}).get("label") or ""
            quoted = quoted_amounts(label)
            if not quoted:
                continue
            money_out = line["amount_gross"] < 0
            fx_candidates = []
            for i in invoices:
                if (i["id"] in used or i["currency"] == line["currency"]
                        or (i["amount_gross"], i["currency"]) not in quoted
                        or (i["direction"] == "received") != money_out):
                    continue
                if i["own_entity"] and line["own_entity"] and i["own_entity"] != line["own_entity"]:
                    continue
                gap = line["occurred_at"] - i["occurred_at"]
                if not timedelta(days=-FX_DAYS_BEFORE) <= gap <= timedelta(days=FX_DAYS_AFTER):
                    continue
                score = _score(i, label, learned=learned.get(i["counterparty"]), line_counterparty=line["counterparty"])
                if score >= FX_MIN_SCORE:
                    fx_candidates.append(((score, -abs(gap.total_seconds())), i["id"]))
            fx_candidates.sort(reverse=True)
            if not fx_candidates or (len(fx_candidates) > 1 and fx_candidates[1][0] == fx_candidates[0][0]):
                continue
            (score, _), invoice = fx_candidates[0]
            conn.execute("insert into links (type, from_record, to_record, confidence) values ('paid_by', %s, %s, %s)",
                         [invoice, line["id"], min(score, 1.0)])
            used.add(invoice)
            unavailable.add(line["id"])
            matched += 1
    return matched


class PaymentError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _lock_team(conn):
    from classeur.corrections import LOCK
    conn.execute("select pg_advisory_xact_lock(%s, current_team()::int)", [LOCK])


def _invoice(conn, invoice_id: int) -> dict:
    invoice = conn.execute(
        """select r.id, r.type, r.document_id, r.own_entity, r.direction, p.currency, p.payment_status as status,
                  p.remaining_amount, p.paid_amount from records r join invoice_payments p on p.invoice_id=r.id
           where r.id=%s""", [invoice_id]).fetchone()
    if not invoice:
        raise PaymentError("Invoice or receipt not found.", 404)
    return invoice


def payment_detail(conn, invoice_id: int) -> dict:
    detail = conn.execute(
        """select p.payment_status as status,p.currency,p.remaining_amount,p.paid_amount,
                  coalesce((select jsonb_agg(to_jsonb(evidence)
                             order by occurred_at nulls last, bank_line_id, confirmation_id)
                    from (select e.confirmation_id,e.bank_line_id,e.document_id,d.filename,e.label,e.occurred_at,
                                 e.bank_amount,e.bank_currency,e.bank_allocated,e.invoice_amount,e.invoice_currency,
                                 e.applies, case when e.confirmation_id is null then 'automatic' else 'manual' end as source
                          from payment_evidence e join documents d on d.id=e.document_id
                          where e.invoice_id=p.invoice_id) evidence),'[]') as payments
           from invoice_payments p where p.invoice_id=%s""", [invoice_id]).fetchone()
    if not detail:
        raise PaymentError("Invoice or receipt not found.", 404)
    return detail


def _available_lines(conn, invoice, *, q="", offset=0, line_id=None) -> list:
    # Reserve confirmed portions even if a later edit invalidates their invoice: the user can review and undo them.
    return conn.execute(
        """select b.id as bank_line_id, b.document_id, d.filename, b.fields->>'label' as label,
                  b.occurred_at, b.amount_gross as bank_amount, b.currency as bank_currency,
                  abs(b.amount_gross)-a.allocated as available_amount
           from records b join documents d on d.id=b.document_id cross join lateral (
             select coalesce(sum(c.bank_allocated),0) as allocated,
                    bool_or(c.invoice_document=%(document_id)s) as used_here
             from payment_confirmations c where c.bank_document=b.document_id
               and c.bank_key in (b.stable_key,payment_reference(b.fields,b.amount_gross,b.currency))
           ) a
           where b.type='bank_line' and b.currency is not null
             and ((%(direction)s='sent' and b.amount_gross>0) or (%(direction)s='received' and b.amount_gross<0))
             and (b.own_entity is null or %(own_entity)s::bigint is null or b.own_entity=%(own_entity)s)
             and not coalesce(a.used_here,false) and abs(b.amount_gross)>a.allocated
             and (b.currency=%(currency)s or a.allocated=0)
             and not exists (select from payment_evidence e where e.bank_line_id=b.id and e.confirmation_id is null)
             and not exists (select from overlapping_bank_lines dup join payment_evidence e on e.bank_line_id=dup.other_id
                             where dup.id=b.id)
             and (%(line_id)s::bigint is null or b.id=%(line_id)s)
             and strpos(lower(concat_ws(' ', d.filename,b.fields->>'label',b.currency,b.amount_gross)),lower(%(q)s))>0
           -- A line of exactly what the invoice still lacks, in its currency, is the likely payment: it comes first.
           order by coalesce(b.currency=%(currency)s and abs(b.amount_gross)-a.allocated=%(remaining_amount)s::numeric, false) desc,
                    b.occurred_at desc nulls last, b.id desc limit 21 offset %(offset)s""",
        invoice | {"q": q, "offset": offset, "line_id": line_id}).fetchall()


def payment_candidates(conn, invoice_id: int, q: str, offset: int) -> dict:
    invoice = _invoice(conn, invoice_id)
    lines = _available_lines(conn, invoice, q=q, offset=offset) if invoice["remaining_amount"] and invoice["currency"] else []
    return {"lines": lines[:20], "has_more": len(lines) > 20}


def _bank_key(conn, line: dict) -> str:
    from classeur.corrections import backfill_stable_keys, bank_line_key
    key = conn.execute("""select coalesce(payment_reference(fields,amount_gross,currency),stable_key) as key
                          from records where id=%s""", [line["bank_line_id"]]).fetchone()["key"]
    if key:
        return key
    # Restored extractions may predate stable keys. Records imported without an extraction get the same identity
    # the resolver would produce, including the occurrence number of two identical rows in one statement.
    backfill_stable_keys(conn)
    sha = conn.execute("select sha256 from documents where id=%s", [line["document_id"]]).fetchone()["sha256"]
    rows = conn.execute("""select id, stable_key, occurred_at, amount_gross, currency, fields->>'label' as label
                           from records where document_id=%s and type='bank_line' order by id""",
                        [line["document_id"]]).fetchall()
    occurrences = {}
    for row in rows:
        fields = {"date": row["occurred_at"].isoformat() if row["occurred_at"] else None,
                  "amount": row["amount_gross"], "currency": row["currency"], "label": row["label"]}
        first_key = bank_line_key(sha, fields, 0)
        n = occurrences.get(first_key, 0)
        occurrences[first_key] = n + 1
        if row["id"] == line["bank_line_id"]:
            if row["stable_key"]:
                return row["stable_key"]
            key = bank_line_key(sha, fields, n)
            conn.execute("update records set stable_key=%s where id=%s", [key, row["id"]])
            return key
    raise PaymentError("Bank line not found.", 404)


def _confirm_payment_in_tx(conn, invoice_id: int, line_id: int, amount: Decimal | None,
                           settle_balance: bool) -> tuple[int, dict]:
    _lock_team(conn)
    invoice = _invoice(conn, invoice_id)
    if not conn.execute("select id from records where id=%s and type='bank_line'", [line_id]).fetchone():
        raise PaymentError("Bank line not found.", 404)
    remaining = invoice["remaining_amount"]
    if not remaining or not invoice["currency"] or not invoice["direction"]:
        raise PaymentError("This invoice has no balance available to reconcile.")
    if (amount is None) != settle_balance:
        raise PaymentError("Choose an amount in the invoice currency or settle the remaining balance.", 422)
    amount = remaining if settle_balance else amount
    if amount <= 0 or amount > remaining:
        raise PaymentError("The amount must be positive and cannot exceed the invoice balance.")
    lines = _available_lines(conn, invoice, line_id=line_id)
    if not lines:
        raise PaymentError("This bank line is unavailable for this invoice.")
    line = lines[0]
    if invoice["currency"] == line["bank_currency"]:
        bank_allocated = amount
    else:
        # An FX confirmation assigns the whole selected bank line. No implicit rate or leftover is invented.
        if line["available_amount"] != abs(line["bank_amount"]):
            raise PaymentError("A foreign-currency confirmation needs an unallocated bank line.")
        bank_allocated = line["available_amount"]
    if bank_allocated > line["available_amount"]:
        raise PaymentError("The amount exceeds the unallocated bank payment.")
    bank_key = _bank_key(conn, line)
    conf_id = conn.execute(
        """insert into payment_confirmations (invoice_document, bank_document, bank_key, invoice_direction,
               invoice_amount, invoice_currency, bank_allocated, bank_amount, bank_currency, bank_date, bank_label)
           values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
        [invoice["document_id"], line["document_id"], bank_key, invoice["direction"], amount,
         invoice["currency"], bank_allocated, line["bank_amount"], line["bank_currency"], line["occurred_at"], line["label"]],
    ).fetchone()["id"]
    match_payments(conn)
    return conf_id, payment_detail(conn, invoice_id)


def confirm_payment(conn, invoice_id: int, line_id: int, amount: Decimal | None, settle_balance: bool) -> dict:
    with conn.transaction():
        _, detail = _confirm_payment_in_tx(conn, invoice_id, line_id, amount, settle_balance)
        return detail


def undo_payment(conn, invoice_id: int, confirmation_id: int) -> dict:
    with conn.transaction():
        _lock_team(conn)
        invoice = _invoice(conn, invoice_id)
        removed = conn.execute("delete from payment_confirmations where id=%s and invoice_document=%s returning id",
                               [confirmation_id, invoice["document_id"]]).fetchone()
        if not removed:
            raise PaymentError("Payment confirmation not found.", 404)
        match_payments(conn)
        if invoice["type"] not in PAYABLE and not conn.execute(
            "select id from payment_confirmations where invoice_document=%s", [invoice["document_id"]]).fetchone():
            return {"status": "unmatched", "currency": invoice["currency"], "remaining_amount": None,
                    "paid_amount": 0, "payments": []}
        return payment_detail(conn, invoice_id)


def suggestion_key(invoice_doc: int, bank_doc: int, bank_key: str) -> str:
    """Stable identifier for a suggested (invoice, bank line) pair that survives resolve_all()."""
    return f"pay:{int(invoice_doc)}:{int(bank_doc)}:{bank_key}"


def dismissed_suggestion_keys(conn: Connection) -> set[str]:
    return {
        r["fact_key"]
        for r in conn.execute(
            "select fact_key from dismissals where kind = 'payment_suggestion' and fact_key is not null"
        )
    }


def dismiss_payment_suggestion(conn: Connection, user_id: int | None, key: str) -> None:
    clean = (key or "").strip()
    if not clean.startswith("pay:") or len(clean) > 200:
        raise PaymentError("Invalid payment suggestion key.", 422)
    with conn.transaction():
        exists = conn.execute(
            "select 1 from dismissals where kind = 'payment_suggestion' and fact_key = %s",
            [clean],
        ).fetchone()
        if not exists:
            conn.execute(
                "insert into dismissals (kind, fact_key, user_id) values ('payment_suggestion', %s, %s)",
                [clean, user_id],
            )


def home_suggested_matches(conn: Connection, *, lang: str = "en", limit: int = 12) -> list[dict]:
    """Proactive payment matches needing a quick user check right on Home (same engine as Excel Suggested matches)."""
    from classeur.exports import CENT, WORDS, _day, _suggestions

    if not conn.execute("select 1 from records where type = 'bank_line' limit 1").fetchone():
        return []
    raw_lines = conn.execute(
        """select b.id, b.document_id, b.occurred_at, b.amount_gross, b.currency, b.own_entity, b.counterparty,
                  b.fields->>'label' as label, d.filename,
                  coalesce(payment_reference(b.fields, b.amount_gross, b.currency), b.stable_key, b.id::text) as bank_key
           from records b join documents d on d.id = b.document_id
           where b.type = 'bank_line' and b.amount_gross is not null and b.amount_gross <> 0
             and b.currency is not null and b.occurred_at is not null
             and b.occurred_at >= now() - interval '365 days'
           order by b.occurred_at desc, b.id desc
           limit 500"""
    ).fetchall()
    if not raw_lines:
        return []
    # Keep only the canonical line when overlapping statements duplicate the same transaction.
    overlaps = defaultdict(set)
    for row in conn.execute("select id, other_id from overlapping_bank_lines"):
        overlaps[row["id"]].add(row["other_id"])
    kept_ids: set[int] = set()
    lines: list[dict] = []
    for line in sorted(raw_lines, key=lambda r: r["id"]):
        if overlaps.get(line["id"], set()) & kept_ids:
            continue
        kept_ids.add(line["id"])
        lines.append(line)
    ids = [r["id"] for r in lines]
    alloc_rows = conn.execute(
        """select bank_line_id, coalesce(sum(bank_allocated), 0) as total
           from payment_evidence
           where bank_line_id = any(%s) and applies
           group by bank_line_id""",
        [ids],
    ).fetchall()
    allocated = {r["bank_line_id"]: r["total"] for r in alloc_rows}
    days = [d for r in lines if (d := _day(r["occurred_at"])) is not None]
    if not days:
        return []
    date_from, date_to = min(days), max(days)
    w = WORDS["fr"] if lang == "fr" else WORDS["en"]
    dismissed = dismissed_suggestion_keys(conn)
    debits = [r for r in lines if r["amount_gross"] < 0]
    credits = [r for r in lines if r["amount_gross"] > 0]
    raw_suggestions = (
        _suggestions(conn, debits, allocated, None, date_from, date_to, w,
                     direction="received", include_other_company=False, dismissed=dismissed)
        + _suggestions(conn, credits, allocated, None, date_from, date_to, w,
                       direction="sent", include_other_company=False, dismissed=dismissed)
    )
    seen: set[tuple[int, int]] = set()
    items: list[dict] = []
    for s in raw_suggestions:
        inv, bank = s["invoice"], s["debit"]
        pair = (inv["id"], bank["id"])
        if pair in seen:
            continue
        seen.add(pair)
        available = abs(bank["amount_gross"]) - allocated.get(bank["id"], Decimal(0))
        if available <= CENT:
            continue
        same_currency = inv["currency"] == bank["currency"]
        if not same_currency and available != abs(bank["amount_gross"]):
            # FX confirmation requires the full unallocated bank line (payments.confirm_payment).
            continue
        confirm_amount = float(min(inv["remaining_amount"], available)) if same_currency else None
        key = s.get("key") or suggestion_key(inv["document_id"], bank["document_id"], bank.get("bank_key") or str(bank["id"]))
        items.append({
            "key": key,
            "invoice_id": inv["id"],
            "invoice_doc_id": inv["document_id"],
            "invoice_filename": inv["filename"],
            "invoice_number": inv.get("number"),
            "invoice_date": inv["occurred_at"],
            "counterparty": inv.get("name"),
            "invoice_amount": float(inv["remaining_amount"]),
            "invoice_currency": inv["currency"],
            "direction": inv.get("direction") or ("received" if bank["amount_gross"] < 0 else "sent"),
            "bank_line_id": bank["id"],
            "bank_doc_id": bank["document_id"],
            "bank_filename": bank["filename"],
            "bank_date": bank["occurred_at"],
            "bank_amount": float(bank["amount_gross"]),
            "bank_currency": bank["currency"],
            "bank_label": bank.get("label"),
            "confirm_amount": confirm_amount,
            "confidence": "likely" if s["confidence"] == w["s_high"] else "possible",
            "reason": s["fits"],
        })
    items.sort(key=lambda x: (0 if x["confidence"] == "likely" else 1,
                              -(x["bank_date"].timestamp() if x["bank_date"] else 0.0),
                              x["invoice_id"]))
    return items[:limit]
