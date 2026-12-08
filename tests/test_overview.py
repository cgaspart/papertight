"""Home's overview (GET /api/overview): what the invoices you sent add up to, which of them were paid, who has not
paid yet and which dates come next. The dates are counted back from today, so the 12-month window never moves away."""
from datetime import date, timedelta

from classeur.identity import save_me
from classeur.resolve import resolve_all
from tests.helpers import ME, extracted, invoice_answer

LUMEN = {"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}}
US = {"name": "Atelier Exemple SARL"}
TODAY = date.today()


def ago(days: int) -> date:
    return TODAY - timedelta(days=days)


def sent(gross, number, days_ago, currency="EUR", due: date | None = None) -> dict:
    """An invoice you sent Lumen. Its payment is due in the past unless `due` says when, so it is not "coming up"."""
    invoice = invoice_answer(US, LUMEN, gross=gross, currency=currency, number=number, when=ago(days_ago).isoformat())
    invoice["facts"][0]["happens_at"] = (due or ago(1)).isoformat()
    return invoice


def statement(*lines) -> dict:
    return {"type": "bank_statement", "occurred_at": TODAY.isoformat(), "summary": "This month.", "parties": [],
            "amounts": None, "fields": {}, "facts": [], "links": [],
            "bank_lines": [{"date": when.isoformat(), "amount": amount, "currency": "EUR", "label": label, "ref": None}
                           for when, amount, label in lines]}


PAYS_A1 = (ago(15), 1000, "VIR SEPA LUMEN STUDIO A-1")


def lumen(conn) -> int:
    return conn.execute("select id from entities where name = 'Lumen Studio SAS'").fetchone()["id"]


def test_home_adds_up_the_invoices_you_sent_and_tells_paid_from_waiting(client, conn):
    save_me(conn, ME)
    extracted(conn, sent(1000, "A-1", 20))
    waiting = extracted(conn, sent(500, "A-2", 10))
    dollars = extracted(conn, sent(300, "A-3", 10, currency="USD"))
    extracted(conn, sent(999, "A-0", 400))  # over a year old: not counted
    received = invoice_answer(LUMEN, US, gross=77, number="V-1", when=TODAY.isoformat())  # theirs to collect, not yours
    received["facts"][0]["happens_at"] = ago(1).isoformat()
    extracted(conn, received)
    extracted(conn, statement(PAYS_A1))
    resolve_all(conn)

    page = client.get("/api/overview").json()
    assert set(page) == {"since", "totals", "months", "waiting", "upcoming", "statements", "missing", "changes_waiting",
                         "suggested_matches"}
    first = TODAY.year * 12 + TODAY.month - 12
    assert page["since"] == f"{first // 12}-{first % 12 + 1:02d}-01" and page["statements"] is True
    assert page["totals"] == [{"currency": "EUR", "invoiced": 1500.0, "paid": 1000.0},
                              {"currency": "USD", "invoiced": 300.0, "paid": 0}]  # never one mixed sum
    # Twelve months, this one last, and only the first currency's invoices in them.
    assert len(page["months"]) == 12 and page["months"][-1]["month"] == TODAY.strftime("%Y-%m")
    expected: dict[str, list] = {}
    for days, invoiced, paid in ((20, 1000, 1000), (10, 500, 0)):
        sums = expected.setdefault(ago(days).strftime("%Y-%m"), [0, 0])
        sums[0], sums[1] = sums[0] + invoiced, sums[1] + paid
    assert {m["month"]: [m["invoiced"], m["paid"]] for m in page["months"] if m["invoiced"]} == expected
    assert [(w["document_id"], w["number"], w["amount_gross"], w["currency"], w["counterparty"], w["counterparty_name"],
             w["occurred_at"][:10]) for w in page["waiting"]] == [
        (waiting, "A-2", 500.0, "EUR", lumen(conn), "Lumen Studio SAS", ago(10).isoformat()),
        (dollars, "A-3", 300.0, "USD", lumen(conn), "Lumen Studio SAS", ago(10).isoformat())]
    assert page["upcoming"] == []
    # The list of companies counts the same invoices.
    assert [e["waiting"] for e in client.get("/api/entities").json()["entities"]] == [2]


def test_before_a_bank_statement_nothing_is_known_paid(client, conn):
    save_me(conn, ME)
    doc = extracted(conn, sent(500, "A-2", 10))
    resolve_all(conn)
    page = client.get("/api/overview").json()
    assert page["statements"] is False and page["totals"] == [{"currency": "EUR", "invoiced": 500.0, "paid": 0}]
    assert [w["document_id"] for w in page["waiting"]] == [doc]


def test_what_comes_next_drops_a_payment_once_it_is_made(client, conn):
    save_me(conn, ME)
    due = TODAY + timedelta(days=20)
    doc = extracted(conn, sent(1000, "A-1", 20, due=due))
    resolve_all(conn)
    [coming] = client.get("/api/overview").json()["upcoming"]
    assert (coming["predicate"], coming["happens_at"][:10], coming["document_id"], coming["who"], coming["who_name"]) == \
        ("payment_due", due.isoformat(), doc, lumen(conn), "Lumen Studio SAS")  # the other side, not you
    assert coming["source"] is not None  # the screen opens the document at that sentence
    extracted(conn, statement(PAYS_A1))
    resolve_all(conn)
    assert client.get("/api/overview").json()["upcoming"] == []


def test_an_invoice_between_two_of_your_companies_is_not_owed_to_you(client, conn):
    save_me(conn, ME + [{"kind": "company", "name": "Second Exemple SAS", "aliases": [], "identifiers": {}}])
    internal = invoice_answer(US, {"name": "Second Exemple SAS"}, gross=640, number="I-1", when=ago(5).isoformat())
    internal["facts"] = []
    extracted(conn, internal)
    resolve_all(conn)
    page = client.get("/api/overview").json()
    assert page["totals"] == [] and page["waiting"] == []


def test_with_no_invoice_there_is_nothing_to_add_up(client):
    page = client.get("/api/overview").json()
    assert (page["totals"], page["waiting"], page["upcoming"], page["statements"]) == ([], [], [], False)
    assert [m["invoiced"] for m in page["months"]] == [0] * 12


def test_confirmed_foreign_payment_updates_dashboard_and_open_balance(client, conn):
    save_me(conn, ME)
    doc = extracted(conn, sent(200, "D-1", 3, currency="USD", due=TODAY + timedelta(days=5)))
    extracted(conn, statement((ago(1), 50, "First instalment"), (TODAY, 110, "Final instalment")))
    resolve_all(conn)
    invoice = conn.execute("select id from records where document_id=%s", [doc]).fetchone()["id"]
    first, last = [r["id"] for r in conn.execute("select id from records where type='bank_line' order by id")]
    url = f"/api/records/{invoice}/payments"
    assert client.post(url, json={"bank_line_id": first, "amount": "60"}).status_code == 200
    page = client.get("/api/overview").json()
    assert page["totals"] == [{"currency": "USD", "invoiced": 200, "paid": 60}]
    assert page["waiting"][0]["remaining_amount"] == 140
    assert page["upcoming"][0]["document_id"] == doc
    assert client.post(url, json={"bank_line_id": last, "settle_balance": True}).status_code == 200
    page = client.get("/api/overview").json()
    assert page["totals"][0]["paid"] == 200
    assert page["waiting"] == page["upcoming"] == []
    assert client.get("/api/entities").json()["entities"][0]["waiting"] == 0


def test_upcoming_exposes_title_and_description_without_duplicating_matching_values(client, conn):
    save_me(conn, ME)
    soon = TODAY + timedelta(days=10)
    later = TODAY + timedelta(days=30)
    contract = {
        "type": "contract", "occurred_at": TODAY.isoformat(), "summary": "Dext plan terms.",
        "parties": [{"name": "Dext", "kind": "company", "role": "seller",
                     "identifiers": {"siren": [], "eik": [], "vat": [], "iban": [], "emails": [], "phones": [], "domains": []}, "ref": 1},
                    {"name": "Atelier Exemple SARL", "kind": "company", "role": "buyer",
                     "identifiers": {"siren": [], "eik": [], "vat": [], "iban": [], "emails": [], "phones": [], "domains": []}, "ref": 2}],
        "amounts": None, "fields": {}, "links": [], "bank_lines": [],
        "facts": [
            {"subject": "Dext", "predicate": "option_deadline", "object": "Atelier Exemple SARL",
             "title": "Dext plan option expires",
             "description": "Option to lock in the discounted annual plan ends.",
             "happens_at": soon.isoformat(), "ref": 3},
            {"subject": "Dext", "predicate": "renewal", "object": "Atelier Exemple SARL",
             "title": "Annual plan renews", "description": None, "happens_at": later.isoformat(), "ref": 4},
        ],
    }
    extracted(conn, contract)
    resolve_all(conn)
    upcoming = client.get("/api/overview").json()["upcoming"]
    assert [(u["title"], u["description"], u["value"], u["who_name"]) for u in upcoming] == [
        ("Dext plan option expires", "Option to lock in the discounted annual plan ends.",
         "Option to lock in the discounted annual plan ends.", "Dext"),
        ("Annual plan renews", None, "Annual plan renews", "Dext"),
    ]


def test_upcoming_deduplicates_repeated_facts_for_the_same_event_and_keeps_distinct_ones(client, conn):
    save_me(conn, ME)
    soon = (TODAY + timedelta(days=15)).isoformat()
    doc = {
        "type": "contract", "occurred_at": TODAY.isoformat(), "summary": "AppleCare+ coverage.",
        "parties": [{"name": "Apple", "kind": "company", "role": "seller",
                     "identifiers": {"siren": [], "eik": [], "vat": [], "iban": [], "emails": [], "phones": [], "domains": []}, "ref": 1},
                    {"name": "Atelier Exemple SARL", "kind": "company", "role": "buyer",
                     "identifiers": {"siren": [], "eik": [], "vat": [], "iban": [], "emails": [], "phones": [], "domains": []}, "ref": 2}],
        "amounts": None, "fields": {}, "links": [], "bank_lines": [],
        "facts": [
            {"subject": "Apple", "predicate": "warranty_ends", "object": "Atelier Exemple SARL",
             "title": "AppleCare+ plan ends", "description": "Coverage for 16-inch MacBook Pro ends.",
             "happens_at": soon, "ref": 3},
            {"subject": "Apple", "predicate": "contract_ends", "object": "Atelier Exemple SARL",
             "title": "AppleCare+ plan ends", "description": "Coverage for 16-inch MacBook Pro ends.",
             "happens_at": soon, "ref": None},
            {"subject": "Apple", "predicate": "renewal", "object": "Atelier Exemple SARL",
             "title": "Renewal window opens", "description": None,
             "happens_at": soon, "ref": 4},
        ],
    }
    extracted(conn, doc)
    resolve_all(conn)
    upcoming = client.get("/api/overview").json()["upcoming"]
    assert [(u["title"], u["source"]) for u in upcoming] == [
        ("AppleCare+ plan ends", 3),
        ("Renewal window opens", 4),
    ]
    apple = conn.execute("select id from entities where name = 'Apple'").fetchone()["id"]
    ent_upcoming = client.get(f"/api/entities/{apple}").json()["upcoming"]
    assert [u["title"] for u in ent_upcoming] == ["AppleCare+ plan ends", "Renewal window opens"]
