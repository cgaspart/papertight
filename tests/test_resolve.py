from datetime import UTC, datetime
from decimal import Decimal

from classeur.identity import save_me
from classeur.resolve import parse_when, resolve_all, resolve_document
from tests.helpers import ME
from tests.helpers import answer_party as _party
from tests.helpers import extracted as _extracted
from tests.helpers import invoice_answer as _invoice

def _count(conn, table: str) -> int:
    return conn.execute(f"select count(*) as n from {table}").fetchone()["n"]


def test_an_invoice_from_a_supplier_is_received(conn):
    save_me(conn, ME)
    doc = _extracted(conn, _invoice({"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}},
                                    {"name": "ATELIER EXEMPLE"}))
    resolve_document(conn, doc)
    r = conn.execute("select r.*, e.name as cp from records r join entities e on e.id = r.counterparty").fetchone()
    assert (r["type"], r["direction"], r["cp"]) == ("invoice", "received", "Lumen Studio SAS")
    assert (r["amount_net"], r["amount_tax"], r["amount_gross"], r["currency"]) == \
        (Decimal("1028.80"), Decimal("205.76"), Decimal("1234.56"), "EUR")
    assert r["fields"]["number"] == "F-2026-117" and r["occurred_at"] == datetime(2026, 11, 20, tzinfo=UTC)


def test_an_invoice_we_issue_is_sent_even_when_only_our_vat_is_printed(conn):
    save_me(conn, ME)
    doc = _extracted(conn, _invoice({"name": "AE", "identifiers": {"vat": ["FR 45 987654321"]}},
                                    {"name": "Lumen Studio SAS"}))
    resolve_document(conn, doc)
    r = conn.execute("select r.direction, e.name as cp from records r join entities e on e.id = r.counterparty").fetchone()
    assert r == {"direction": "sent", "cp": "Lumen Studio SAS"}


def test_direction_stays_empty_when_we_are_not_a_party(conn):
    save_me(conn, ME)
    doc = _extracted(conn, _invoice({"name": "Lumen Studio SAS"}, {"name": "Autre Client SARL"}))
    resolve_document(conn, doc)
    r = conn.execute("select r.direction, e.name as cp from records r join entities e on e.id = r.counterparty").fetchone()
    assert r == {"direction": None, "cp": "Lumen Studio SAS"}


def test_the_same_company_written_two_ways_is_one_entity(conn):  # Review Focus 1
    save_me(conn, ME)
    a = _extracted(conn, _invoice({"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}},
                                  {"name": "Atelier Exemple SARL"}))
    b = _extracted(conn, _invoice({"name": "LUMEN STUDIO"}, {"name": "Atelier Exemple SARL"}, number="F-2026-118"))
    resolve_document(conn, a)
    resolve_document(conn, b)
    rows = conn.execute("select name, aliases from entities where not is_me").fetchall()
    assert rows == [{"name": "Lumen Studio SAS", "aliases": ["LUMEN STUDIO"]}]


def test_a_shared_iban_merges_different_names(conn):  # Review Focus 1
    save_me(conn, ME)
    iban = {"iban": ["FR7630006000011234567890189"]}
    resolve_document(conn, _extracted(conn, _invoice({"name": "ACME", "identifiers": iban}, {"name": "Atelier Exemple"})))
    resolve_document(conn, _extracted(conn, _invoice({"name": "Acme Services Ltd", "identifiers": iban},
                                                     {"name": "Atelier Exemple"}, number="F-9")))
    assert conn.execute("select name, aliases from entities where not is_me").fetchall() == \
        [{"name": "ACME", "aliases": ["Acme Services Ltd"]}]


def test_people_on_the_same_free_mail_domain_stay_apart(conn):  # Review Focus 2
    email = {"type": "email", "occurred_at": "2026-11-20T09:14:00+01:00", "summary": "A question.",
             "parties": [_party({"name": "Jean Dupont", "kind": "person", "identifiers": {"emails": ["jean.d@gmail.com"]}},
                                "sender", 1),
                         _party({"name": "Marie Durand", "kind": "person", "identifiers": {"emails": ["marie@gmail.com"]}},
                                "recipient", 2)],
             "amounts": None, "fields": {}, "facts": [], "links": [], "bank_lines": []}
    resolve_document(conn, _extracted(conn, email))
    assert [r["name"] for r in conn.execute("select name from entities order by id")] == ["Jean Dupont", "Marie Durand"]


def test_refs_outside_the_document_are_dropped(conn):  # Review Focus 3
    _extracted(conn, _invoice({"name": "A"}, {"name": "B"}))  # elements 1–5
    doc = _extracted(conn, {**_invoice({"name": "C"}, {"name": "D"}),
                            "facts": [{"subject": "C", "predicate": "payment_due", "object": None,
                                       "value": "due", "happens_at": "2026-12-15", "ref": 2}]})  # elements 6–10
    resolve_document(conn, doc)
    assert conn.execute("select source from facts").fetchone() == {"source": None}
    sources = conn.execute("select sources from records where document_id = %s", [doc]).fetchone()["sources"]
    assert set(sources) <= set(range(6, 11))


def test_a_call_gives_dated_facts_and_who_works_where(conn):  # the spec's example
    call = {"type": "call", "occurred_at": "2026-11-18T14:02:00+01:00", "summary": "Website redesign budget.",
            "parties": [_party({"name": "Jason Martin", "kind": "person",
                                "identifiers": {"phones": ["+33 6 12 34 56 78"]}}, "participant", 1),
                        _party({"name": "Lumen Studio"}, "other", None)],
            "amounts": None, "fields": {"duration_s": 754},
            "facts": [{"subject": "Jason Martin", "predicate": "callback", "object": None,
                       "value": "Call Jason back about the budget", "happens_at": "2026-11-24T11:00:00+01:00", "ref": 3}],
            "links": [{"from": "Jason Martin", "type": "works_at", "to": "Lumen Studio", "ref": 1}],
            "bank_lines": []}
    doc = _extracted(conn, call)
    resolve_document(conn, doc)
    record = conn.execute("select r.id, e.name as cp from records r join entities e on e.id = r.counterparty").fetchone()
    assert record["cp"] == "Lumen Studio"
    fact = conn.execute("select f.*, e.name from facts f join entities e on e.id = f.subject").fetchone()
    assert fact["name"] == "Jason Martin" and fact["predicate"] == "callback"
    assert fact["happens_at"] == datetime(2026, 11, 24, 10, 0, tzinfo=UTC)
    assert fact["stated_at"] == datetime(2026, 11, 18, 13, 2, tzinfo=UTC)
    assert (fact["source"], fact["record_id"]) == (3, record["id"])
    link = conn.execute("select l.type, a.name as a, b.name as b, l.record_id from links l "
                        "join entities a on a.id = l.from_entity join entities b on b.id = l.to_entity").fetchone()
    assert link == {"type": "works_at", "a": "Jason Martin", "b": "Lumen Studio", "record_id": record["id"]}


def test_resolving_again_gives_the_same_rows(conn):
    save_me(conn, ME)
    doc = _extracted(conn, {**_invoice({"name": "Lumen Studio SAS"}, {"name": "Atelier Exemple SARL"}),
                            "links": [{"from": "Atelier Exemple SARL", "type": "client_of", "to": "Lumen Studio SAS",
                                       "ref": 3}]})
    resolve_document(conn, doc)
    before = [_count(conn, t) for t in ("entities", "records", "facts", "links")]
    resolve_document(conn, doc)
    assert [_count(conn, t) for t in ("entities", "records", "facts", "links")] == before == [2, 1, 1, 1]


def test_unreadable_dates_become_empty(conn):
    assert parse_when("2026-11-20") == datetime(2026, 11, 20, tzinfo=UTC)
    assert parse_when("2026-02-30") is None and parse_when("unknown") is None and parse_when(None) is None


def test_bank_lines_become_signed_records(conn):
    statement = {"type": "bank_statement", "occurred_at": "2026-11-30", "summary": "November statement.",
                 "parties": [], "amounts": None, "fields": {}, "facts": [], "links": [],
                 "bank_lines": [{"date": "2026-11-25", "amount": -1234.56, "currency": "EUR",
                                 "label": "VIR SEPA LUMEN STUDIO F-2026-117", "ref": 3},
                                {"date": "2026-11-26", "amount": 500.0, "currency": "EUR",
                                 "label": "VIR M. CLIENT", "ref": 4}]}
    resolve_document(conn, _extracted(conn, statement))
    lines = conn.execute("select amount_gross, direction, fields, counterparty, sources from records "
                         "where type = 'bank_line' order by occurred_at").fetchall()
    assert [(r["amount_gross"], r["direction"], r["fields"]["label"], r["counterparty"]) for r in lines] == \
        [(Decimal("-1234.56"), "sent", "VIR SEPA LUMEN STUDIO F-2026-117", None),
         (Decimal("500.00"), "received", "VIR M. CLIENT", None)]
    assert [r["sources"] for r in lines] == [[3], [4]]


def test_receipts_and_invoices_never_emit_bank_line_records(conn):
    save_me(conn, ME)
    receipt = {**_invoice({"name": "Host"}, {"name": "Atelier Exemple SARL"}, gross=1899.80), "type": "receipt",
               "bank_lines": [{"date": "2026-11-22", "amount": -124.41, "currency": "EUR",
                               "label": "VISA 8094 124,41 EUR", "ref": 2}]}
    resolve_document(conn, _extracted(conn, receipt))
    assert conn.execute("select count(*) as n from records where type = 'bank_line'").fetchone()["n"] == 0


def test_a_cut_document_is_marked_on_its_record(conn):
    resolve_document(conn, _extracted(conn, _invoice({"name": "A"}, {"name": "B"}), truncated=True))
    assert conn.execute("select fields from records").fetchone()["fields"]["truncated"] is True


def test_changing_who_i_am_and_resolving_all_fixes_the_direction(conn):
    _extracted(conn, _invoice({"name": "Lumen Studio SAS"}, {"name": "X", "identifiers": {"vat": ["FR45987654321"]}}))
    assert resolve_all(conn) == 1
    assert conn.execute("select direction from records").fetchone() == {"direction": None}
    save_me(conn, ME)
    resolve_all(conn)
    assert conn.execute("select direction from records").fetchone() == {"direction": "received"}
    assert conn.execute("select count(*) as n from entities where not is_me").fetchone() == {"n": 1}


def test_a_record_keeps_the_names_of_the_other_parties(conn):
    save_me(conn, ME)
    answer = _invoice({"name": "Lumen Studio SAS"}, {"name": "Atelier Exemple SARL"})
    answer["parties"].append(_party({"name": "Banque Exemple"}, "bank", None))  # a bank never names the payee (review M4)
    resolve_document(conn, _extracted(conn, answer))
    assert conn.execute("select fields from records").fetchone()["fields"]["parties"] == ["Lumen Studio SAS"]



def _email(*parties) -> dict:
    return {"type": "email", "occurred_at": "2026-11-20T09:00:00+01:00", "summary": "A message.",
            "parties": [_party(p, role, n) for n, (p, role) in enumerate(parties, 1)],
            "amounts": None, "fields": {}, "facts": [], "links": [], "bank_lines": []}


def test_a_person_never_merges_into_a_company_by_email(conn):  # review I1
    resolve_document(conn, _extracted(conn, _invoice(
        {"name": "Lumen Studio", "identifiers": {"emails": ["jason@lumen-studio.fr"]}}, {"name": "B"})))
    resolve_document(conn, _extracted(conn, _email(
        ({"name": "Jason Martin", "kind": "person", "identifiers": {"emails": ["jason@lumen-studio.fr"]}}, "sender"),
        ({"name": "C", "kind": "person"}, "recipient"))))
    assert conn.execute("select count(*) as n from entities where name in ('Lumen Studio', 'Jason Martin')").fetchone() == {"n": 2}


def test_people_sharing_a_role_mailbox_stay_apart(conn):  # review I1
    for name in ("Jason Martin", "Marie Durand"):
        resolve_document(conn, _extracted(conn, _email(
            ({"name": name, "kind": "person", "identifiers": {"emails": ["contact@lumen-studio.fr"]}}, "sender"),
            ({"name": "C", "kind": "person"}, "recipient"))))
    assert conn.execute("select count(*) as n from entities where kind = 'person' and name <> 'C'").fetchone() == {"n": 2}


def test_your_company_is_you_on_its_invoice_even_with_your_phone_on_it(conn):  # review I1
    save_me(conn, [{"kind": "person", "name": "Camille Exemple", "aliases": [],
                    "identifiers": {"phones": ["+33 6 11 22 33 44"]}},
                   {"kind": "company", "name": "Atelier Exemple SARL", "aliases": [], "identifiers": {"siren": "987654321"}}])
    resolve_document(conn, _extracted(conn, _invoice(
        {"name": "Lumen Studio SAS"}, {"name": "Atelier Exemple SARL", "identifiers": {"phones": ["06 11 22 33 44"]}})))
    assert conn.execute("select e.name from records r join entities e on e.id = r.own_entity").fetchone() == \
        {"name": "Atelier Exemple SARL"}


def test_a_fact_about_a_known_company_lands_on_it(conn):  # review I2
    resolve_document(conn, _extracted(conn, _invoice({"name": "Lumen Studio"}, {"name": "B"})))
    note = _email(({"name": "Jean Dupont", "kind": "person"}, "sender"), ({"name": "Marie Durand", "kind": "person"}, "recipient"))
    note["facts"] = [{"subject": "Lumen Studio", "predicate": "callback", "object": None, "value": "call them back",
                      "happens_at": "2026-12-01", "ref": None}]
    resolve_document(conn, _extracted(conn, note))
    rows = conn.execute("select id, kind from entities where name = 'Lumen Studio'").fetchall()
    assert [r["kind"] for r in rows] == ["company"]
    assert conn.execute("select subject from facts where predicate = 'callback'").fetchone() == {"subject": rows[0]["id"]}


def test_numbered_companies_and_near_names_stay_apart(conn):  # review M2
    for seller in ("SCI Les Lilas 2", "SCI Les Lilas 3"):
        resolve_document(conn, _extracted(conn, _invoice({"name": seller}, {"name": "B"})))
    for name in ("Martin Dupont", "Martine Dupont"):
        resolve_document(conn, _extracted(conn, _email(({"name": name, "kind": "person"}, "sender"),
                                                       ({"name": "C", "kind": "person"}, "recipient"))))
    names = {r["name"] for r in conn.execute("select name from entities")}
    assert {"SCI Les Lilas 2", "SCI Les Lilas 3", "Martin Dupont", "Martine Dupont"} <= names


def test_your_person_name_matches_in_last_first_order(conn):
    save_me(conn, [{"kind": "person", "name": "Camille Exemple",
                    "aliases": ["Camille Marie Exemple"], "identifiers": {}}])
    doc = _extracted(conn, _invoice(
        {"name": "Voyago Travel Pte. Ltd."},
        {"name": "EXEMPLE CAMILLE MARIE", "kind": "person"},
    ))
    resolve_document(conn, doc)
    r = conn.execute("select r.direction, o.name as own from records r left join entities o on o.id = r.own_entity").fetchone()
    assert r == {"direction": "received", "own": "Camille Exemple"}


def test_shared_identifier_on_seller_and_buyer_never_merges_them(conn):
    save_me(conn, ME)
    # Model mistakenly copies our VAT onto the seller, and repeats a dummy email on both parties.
    doc = _extracted(conn, _invoice(
        {"name": "Nordhost GmbH", "identifiers": {"vat": ["FR45987654321"], "emails": ["billing@shared.example"]}},
        {"name": "Atelier Exemple SARL", "identifiers": {"vat": ["FR45987654321"], "emails": ["billing@shared.example"]}},
    ))
    resolve_document(conn, doc)
    r = conn.execute("select r.direction, o.name as own, c.name as cp, c.identifiers as cp_ids "
                     "from records r join entities o on o.id = r.own_entity join entities c on c.id = r.counterparty").fetchone()
    assert (r["direction"], r["own"], r["cp"]) == ("received", "Atelier Exemple SARL", "Nordhost GmbH")
    assert r["cp_ids"] == {}


def test_shared_dummy_email_does_not_merge_two_counterparties(conn):
    doc = _extracted(conn, _invoice(
        {"name": "Alpha Services SAS", "identifiers": {"emails": ["same@example.com"]}},
        {"name": "Beta Clients SARL", "identifiers": {"emails": ["same@example.com"]}},
    ))
    resolve_document(conn, doc)
    names = [r["name"] for r in conn.execute("select name from entities order by id")]
    assert names == ["Alpha Services SAS", "Beta Clients SARL"]


def test_structured_facts_store_title_and_description_while_legacy_value_still_resolves(conn):
    doc = _extracted(conn, {
        "type": "contract", "occurred_at": "2026-09-14", "summary": "AppleCare+ coverage certificate.",
        "summary_fr": "Certificat de couverture AppleCare+.",
        "parties": [_party({"name": "Apple"}, "seller", 1), _party({"name": "Atelier Exemple SARL"}, "buyer", 2)],
        "amounts": None, "fields": {}, "links": [], "bank_lines": [],
        "facts": [
            {"subject": "Apple", "predicate": "warranty_ends", "object": "Atelier Exemple SARL",
             "title": "AppleCare+ coverage ends",
             "description": "Coverage for 16-inch MacBook Pro expires.",
             "fr": {"title": "Fin de la couverture AppleCare+",
                    "description": "La couverture du MacBook Pro 16 pouces prend fin."},
             "happens_at": "2029-05-12", "ref": 3},
            {"subject": "Apple", "predicate": "renewal", "object": "Atelier Exemple SARL",
             "title": "Renewal window opens", "description": None,
             "fr": {"title": "Ouverture du renouvellement", "description": None},
             "happens_at": "2029-04-12", "ref": 4},
            {"subject": "Apple", "predicate": "legacy_note", "object": None,
             "value": "Legacy plain value", "happens_at": None, "ref": 5},
        ],
    })
    resolve_document(conn, doc)
    rec = conn.execute("select fields from records where document_id = %s", [doc]).fetchone()
    assert rec["fields"]["summary_i18n"] == {"fr": "Certificat de couverture AppleCare+."}
    rows = conn.execute("select predicate, title, value, translations from facts order by id").fetchall()
    assert rows == [
        {"predicate": "warranty_ends", "title": "AppleCare+ coverage ends",
         "value": "Coverage for 16-inch MacBook Pro expires.",
         "translations": {"fr": {"title": "Fin de la couverture AppleCare+",
                                 "description": "La couverture du MacBook Pro 16 pouces prend fin."}}},
        {"predicate": "renewal", "title": "Renewal window opens", "value": "Renewal window opens",
         "translations": {"fr": {"title": "Ouverture du renouvellement", "description": None}}},
        {"predicate": "legacy_note", "title": None, "value": "Legacy plain value", "translations": None},
    ]


def test_your_full_name_with_middle_names_is_you():
    from classeur.resolve import _same_person_name

    me = {"kind": "person", "name": "Alex MARTIN", "aliases": []}
    assert _same_person_name("martin alex antoine maurice", me)
    assert _same_person_name("alex martin", me)
    assert not _same_person_name("marie martin", me)
    assert not _same_person_name("martin", me)
