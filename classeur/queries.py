"""The read queries behind the document, Home and company pages. Every function takes a team-scoped connection,
so the REST routes and the MCP tools share one copy."""
from datetime import date

from classeur import archive, stages, weekly
from classeur.store import get_document
from classeur.translate import localize_facts, localize_records

DIRECTED = ("invoice", "credit_note", "quote", "receipt", "email")  # records that are sent or received
INVOICES = ("invoice", "credit_note", "receipt")
# ponytail: credit notes are listed but not summed; netting them needs their sign, which the model doesn't give yet.
TOTALED = ("invoice", "receipt")


def with_stage(d: dict, gpu: str) -> dict:
    """Adds stage, steps, progress and stage_since; drops the columns they come from."""
    job_stage = d.pop("job_stage")
    d["stage"] = stages.stage(d["status"], job_stage, d.pop("job_status"), gpu)
    d["steps"] = stages.steps(d["kind"], d.pop("parsed"))
    d["stage_since"] = d.pop("job_since")
    if d["stage"] != "deep_read" or job_stage != "ocr":  # the page count is the GPU's; the fallback keeps none
        d["progress"] = None
    return d


def list_stages(docs: list[dict], is_admin: bool) -> None:
    gpu_now = stages.gpu_state()
    for d in docs:
        with_stage(d, gpu_now)
        if not is_admin:
            d["error"] = None  # The raw diagnostic is the owner's to read.


_DOCUMENT = ("id", "parent_id", "filename", "mime", "kind", "method", "status", "error", "created_at")
_RECORD = """r.id, r.type, r.occurred_at, r.direction, r.counterparty, r.own_entity, r.amount_net, r.amount_tax,
             r.amount_gross, r.currency, r.fields, r.sources, r.confidence"""


# An invoice you sent that no bank line is known to have paid. Home and the list of companies count the same ones:
# those of the last 12 months, the month now included.
_SENT_INVOICE = "r.type = 'invoice' and r.direction = 'sent' and r.amount_gross is not null and r.currency is not null"
# A day is the UTC date (docs/api.md), so a month never depends on the database's time zone.
_IN_12_MONTHS = """(r.occurred_at at time zone 'UTC')::date >= %(start)s
                   and (r.occurred_at at time zone 'UTC')::date < %(end)s"""


def _last_12_months(today: date) -> tuple[int, date, date]:
    """The first month as a count of months (year * 12 + month - 1), its first day, and the day after the last."""
    first = today.year * 12 + today.month - 12
    return first, date(first // 12, first % 12 + 1, 1), date((first + 12) // 12, (first + 12) % 12 + 1, 1)


_dedupe_upcoming = weekly.dedupe_upcoming


def document(conn, doc_id: int, lang: str | None = None, *, is_admin: bool, elements_offset: int = 0,
             elements_limit: int | None = None) -> dict | None:
    """One document with its records and elements (a page of them when elements_limit is set); None if unknown."""
    doc = get_document(conn, doc_id)
    if doc is None:
        return None
    parent = get_document(conn, doc["parent_id"]) if doc["parent_id"] else None
    children = conn.execute(
        "select id, filename, status from documents where parent_id = %s order by id", [doc_id]
    ).fetchall()
    # Files found inside this one that were already known (e.g. an attachment you had uploaded before).
    child_ids = {c["id"] for c in children}
    linked = [c for c in (doc["parsed"] or {}).get("children", []) if c["document_id"] not in child_ids]
    if linked:  # one of them may have been deleted since
        alive = {r["id"] for r in conn.execute("select id from documents where id = any(%s)",
                                               [[c["document_id"] for c in linked]])}
        linked = [c for c in linked if c["document_id"] in alive]
    elements = conn.execute(
        "select id, kind, page, locator, method, text from elements where document_id = %s order by id"
        " offset %s limit %s", [doc_id, elements_offset, elements_limit]).fetchall()
    elements_total = conn.execute("select count(*) as n from elements where document_id = %s", [doc_id]).fetchone()["n"]
    records = conn.execute(
        f"""select {_RECORD}, e.name as counterparty_name, e.is_me as counterparty_is_me, o.name as own_name,
                   p.payment_status, p.remaining_amount, p.paid_amount
            from records r left join entities e on e.id = r.counterparty left join entities o on o.id = r.own_entity
            left join invoice_payments p on p.invoice_id=r.id
            where r.document_id = %s and r.type <> 'bank_line' order by r.id""", [doc_id]).fetchall()
    records = localize_records(conn, doc["filename"], records, lang)
    lines = conn.execute(
        """select b.id, b.occurred_at, b.direction, b.amount_gross, b.currency, b.fields, b.sources,
                  refs.invoices, (refs.invoices->0->>'document_id')::bigint as invoice_doc,
                  refs.invoices->0->>'number' as invoice_number
           from records b cross join lateral (
             select coalesce(jsonb_agg(jsonb_build_object('document_id',i.document_id,'number',i.fields->>'number')
                                       order by i.id),'[]') as invoices
             from payment_evidence p join records i on i.id=p.invoice_id where p.bank_line_id=b.id and p.applies
           ) refs
           where b.document_id = %s and b.type = 'bank_line' order by b.occurred_at, b.id""", [doc_id]).fetchall()
    shown = {k: doc[k] for k in _DOCUMENT} | {"is_pdf": doc["mime"] == "application/pdf" or doc["kind"] == "pdf"}
    job = conn.execute(f"select j.stage as job_stage, j.status as job_status, j.updated_at as job_since "
                       f"from documents d {archive.OPEN_JOB} where d.id = %s", [doc_id]).fetchone()
    shown |= with_stage({"status": doc["status"], "kind": doc["kind"], "parsed": doc["parsed"],
                          "progress": doc["progress"], **job}, stages.gpu_state())
    if not is_admin:
        shown["error"] = None
    return {"document": shown, "parent": parent and {"id": parent["id"], "filename": parent["filename"]},
            "children": children, "linked": linked, "elements": elements, "elements_total": elements_total, "records": records, "lines": lines,
            "directed": list(DIRECTED)}


def overview(conn, lang: str | None = None, today: date | None = None) -> dict:
    """What the documents add up to, for Home: the invoices you sent in the last 12 months and how much of them was
    paid, the ones still waiting, and the dates that come next."""
    today = today or date.today()
    first, start, _ = _last_12_months(today)
    sent = weekly.sent_invoices(conn, today)
    # Per currency, never one mixed sum. The months are those of the currency you invoice most in.
    sums: dict[str, dict] = {}
    for r in sent:
        total = sums.setdefault(r["currency"], {"currency": r["currency"], "invoiced": 0, "paid": 0})
        total["invoiced"] += r["amount_gross"]
        total["paid"] += r["paid_amount"]
    totals = sorted(sums.values(), key=lambda t: (-t["invoiced"], t["currency"]))
    months = {f"{k // 12}-{k % 12 + 1:02d}": {"invoiced": 0, "paid": 0} for k in range(first, first + 12)}
    for r in sent:
        if totals and r["currency"] == totals[0]["currency"]:
            months[r["month"]]["invoiced"] += r["amount_gross"]
            months[r["month"]]["paid"] += r["paid_amount"]
    upcoming = weekly.coming_up(conn, today, None, lang)
    # Without a bank statement nothing can be told paid from unpaid, and the screen says so.
    statements = weekly.has_statements(conn)
    keep = ("id", "document_id", "occurred_at", "amount_gross", "remaining_amount", "currency", "number", "counterparty", "counterparty_name")
    return {"since": start, "totals": totals, "months": [{"month": m, **v} for m, v in months.items()],
            "waiting": [{k: r[k] for k in keep} for r in sent if (r["remaining_amount"] or 0) > 0][:500], "upcoming": upcoming,
            "statements": statements}


def entities(conn, kind: str | None = None) -> dict:
    _, start, end = _last_12_months(date.today())
    # Legacy facts can name products and categories as unclassified entities.
    contacts = "not e.is_me and (e.kind <> 'other' or exists (select 1 from records where counterparty = e.id))"
    rows = conn.execute(
        f"""select e.id, e.kind, e.name, count(r.id) as records, max(r.occurred_at) as latest,
                   count(r.id) filter (where {_SENT_INVOICE} and {_IN_12_MONTHS} and p.remaining_amount > 0) as waiting
            from entities e left join records r on r.counterparty = e.id
            left join invoice_payments p on p.invoice_id = r.id
            where {contacts} and (%(kind)s::text is null or e.kind = %(kind)s)
            group by e.id order by max(r.occurred_at) desc nulls last, e.name""",
        {"kind": kind, "start": start, "end": end}).fetchall()
    kinds = [r["kind"] for r in conn.execute(f"select distinct e.kind from entities e where {contacts} order by 1")]
    return {"entities": rows, "kinds": kinds, "kind": kind}


def entity(conn, entity_id: int, lang: str | None = None) -> dict | None:
    found = conn.execute("select id, kind, name, is_me, identifiers, aliases from entities where id = %s",
                         [entity_id]).fetchone()
    if found is None:
        return None
    about = {"id": entity_id, "invoices": list(INVOICES), "totaled": list(TOTALED), "today": date.today()}
    facts_sql = """select f.id, f.subject, f.predicate, f.object, f.title,
                          case when f.title is not null and nullif(btrim(f.value), '') is not null
                                    and lower(btrim(f.value)) <> lower(btrim(f.title))
                               then f.value end as description,
                          f.value, f.translations, f.happens_at, f.stated_at, f.source,
                          s.name as subject_name, o.name as object_name, r.document_id
                   from {table} f join entities s on s.id = f.subject left join entities o on o.id = f.object
                   left join records r on r.id = f.record_id
                   where (f.subject = %(id)s or f.object = %(id)s) {when}"""
    upcoming = conn.execute(facts_sql.format(table="current_facts", when="and f.happens_at >= %(today)s::date")
                            + " order by f.happens_at, (f.title is null), (f.source is null), f.id", about).fetchall()
    upcoming = _dedupe_upcoming(localize_facts(conn, _dedupe_upcoming(upcoming), lang))
    timeline = conn.execute(facts_sql.format(table="facts", when="") + " order by f.stated_at desc nulls last, f.id desc",
                            about).fetchall()
    timeline = localize_facts(conn, timeline, lang, allow_llm=False)
    # Its records: as counterparty, and for one of yours also as own_entity. An invoice from another of your entities
    # (it is the counterparty, and one of you) reads as received from its side.
    seen = f"""select {_RECORD}, r.document_id,
                      case when c.is_me and r.counterparty = %(id)s then 'received' else r.direction end as seen,
                      case when r.own_entity = %(id)s then c.name else o.name end as other
               from records r left join entities c on c.id = r.counterparty left join entities o on o.id = r.own_entity
               where r.counterparty = %(id)s or r.own_entity = %(id)s"""
    invoices = conn.execute(
        f"""select v.*, p.paid_on, p.payment_status, p.paid_amount, p.remaining_amount
            from ({seen}) v left join invoice_payments p on p.invoice_id=v.id where v.type = any(%(invoices)s)
            order by v.occurred_at desc nulls last, v.id desc""", about).fetchall()
    sums = conn.execute(
        f"""select seen, currency, sum(amount_gross) as total from ({seen}) v
            where type = any(%(totaled)s) and seen is not null and amount_gross is not null and currency is not null
            group by seen, currency order by seen, currency""", about).fetchall()
    totals = {d: [{"currency": s["currency"], "total": s["total"]} for s in sums if s["seen"] == d]
              for d in ("received", "sent")}
    payments = conn.execute(
        """select b.id, b.occurred_at, sign(b.amount_gross)*p.bank_allocated as amount_gross,
                  b.currency, b.fields, b.document_id, p.invoice_amount, p.invoice_currency,
                  i.document_id as invoice_doc, i.fields->>'number' as invoice_number
           from payment_evidence p join records b on b.id=p.bank_line_id join records i on i.id=p.invoice_id
           where p.applies and (i.counterparty = %(id)s or i.own_entity = %(id)s)
           order by b.occurred_at desc""", about).fetchall()
    others = conn.execute(
        f"""select {_RECORD}, r.document_id from records r
            where (r.counterparty = %(id)s or r.own_entity = %(id)s)
              and r.type <> all(%(invoices)s) and r.type <> 'bank_line'
            order by r.type = 'contract' desc, r.occurred_at desc nulls last""", about).fetchall()
    linked = conn.execute(
        """select distinct l.type, o.id, o.name, o.kind from links l
           join entities o on o.id = case when l.from_entity = %(id)s then l.to_entity else l.from_entity end
           where (l.from_entity = %(id)s or l.to_entity = %(id)s) and o.id <> %(id)s order by l.type, o.name""",
        about).fetchall()
    return {"entity": found, "upcoming": upcoming, "timeline": timeline, "invoices": invoices, "totals": totals,
            "payments": payments, "others": others, "linked": linked}
