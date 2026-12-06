from datetime import date, timedelta

import pytest

from classeur.identity import load_me, save_me
from classeur.resolve import resolve_all
from tests.helpers import ME, extracted, invoice_answer

LUMEN = {"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}}
US = {"name": "Atelier Exemple SARL"}


def _statement(*lines) -> dict:
    return {"type": "bank_statement", "occurred_at": "2026-11-30", "summary": "November.", "parties": [],
            "amounts": None, "fields": {}, "facts": [], "links": [],
            "bank_lines": [{"date": when, "amount": amount, "currency": "EUR", "label": label, "ref": None}
                           for when, amount, label in lines]}


def _entity(conn, name: str) -> int:
    return conn.execute("select id from entities where name = %s", [name]).fetchone()["id"]


def put_identity(client, *entities):
    return client.put("/api/identity", json={"entities": list(entities)})


def test_who_i_am_saves_and_reruns_resolution(client, conn, monkeypatch):
    calls = []
    monkeypatch.setattr("classeur.app.resolve_all", lambda c: calls.append(1) or 0)
    r = put_identity(client,
                     {"kind": "company", "name": "Atelier Exemple SARL",
                      "identifiers": "siret: 98765432100015\nvat: FR45987654321"},
                     {"kind": "person", "name": "Camille Exemple", "aliases": ["C. Exemple"],
                      "identifiers": "email: Camille@Exemple.fr"},
                     {"kind": "company", "name": ""})  # an entry with no name is left out
    assert r.status_code == 200 and calls == [1]
    me = load_me(conn)
    assert [(e["kind"], e["name"]) for e in me] == [("company", "Atelier Exemple SARL"), ("person", "Camille Exemple")]
    assert me[0]["identifiers"] == {"siren": "987654321", "vat": "FR45987654321"} and me[1]["aliases"] == ["C. Exemple"]
    saved = r.json()
    assert saved == client.get("/api/identity").json() | {"conflicts": 0}
    assert saved["keys"] == ["siren", "siret", "eik", "vat", "iban", "email", "phone", "domain"]
    assert saved["entities"] == [
        {"id": me[0]["id"], "kind": "company", "name": "Atelier Exemple SARL", "aliases": [], "owned_by": None,
         "identifiers": "siren: 987654321\nvat: FR45987654321"},
        {"id": me[1]["id"], "kind": "person", "name": "Camille Exemple", "aliases": ["C. Exemple"], "owned_by": None,
         "identifiers": "email: camille@exemple.fr"}]


def test_saving_the_list_without_one_of_your_companies_removes_it(client, conn):
    put_identity(client, {"kind": "person", "name": "Camille Exemple"}, {"name": "Atelier Exemple SARL"},
                 {"name": "Second Company SAS"})
    assert [e["name"] for e in load_me(conn)] == ["Camille Exemple", "Atelier Exemple SARL", "Second Company SAS"]
    r = put_identity(client, {"kind": "person", "name": "Camille Exemple"}, {"name": "Atelier Exemple SARL"})
    assert [e["name"] for e in r.json()["entities"]] == ["Camille Exemple", "Atelier Exemple SARL"]
    assert [e["name"] for e in load_me(conn)] == ["Camille Exemple", "Atelier Exemple SARL"]


def test_saving_who_i_am_ends_the_first_visit(client):
    assert client.get("/api/session").json()["user"]["first_visit_done"] is False
    put_identity(client, {"name": "Atelier Exemple SARL"})
    assert client.get("/api/session").json()["user"]["first_visit_done"] is True


def test_a_company_page_shows_what_is_coming_its_invoices_and_payments(client, conn):
    save_me(conn, ME)
    invoice = invoice_answer(LUMEN, US)
    due = date.today() + timedelta(days=20)
    invoice["facts"][0]["happens_at"] = due.isoformat()
    doc = extracted(conn, invoice)  # elements 1–5: the fact cites element 5
    statement = extracted(conn, _statement(("2026-11-25", -1234.56, "VIR SEPA LUMEN STUDIO")))
    resolve_all(conn)
    lumen = _entity(conn, "Lumen Studio SAS")
    page = client.get(f"/api/entities/{lumen}").json()
    assert set(page) == {"entity", "upcoming", "timeline", "invoices", "totals", "payments", "others", "linked"}
    assert page["entity"] == {"id": lumen, "kind": "company", "name": "Lumen Studio SAS", "is_me": False,
                              "identifiers": {"siren": "123456789"}, "aliases": []}
    [coming] = page["upcoming"]
    assert (coming["predicate"], coming["happens_at"][:10], coming["document_id"], coming["source"]) == \
        ("payment_due", due.isoformat(), doc, 5)  # the screen links to the document at element 5
    [bill] = page["invoices"]
    assert (bill["amount_gross"], bill["currency"], bill["seen"], bill["paid_on"][:10], bill["document_id"]) == \
        (1234.56, "EUR", "received", "2026-11-25", doc)
    assert bill["fields"]["number"] == "F-2026-117" and bill["other"] == "Atelier Exemple SARL"
    [paid] = page["payments"]
    assert (paid["amount_gross"], paid["invoice_doc"], paid["document_id"]) == (-1234.56, doc, statement)
    assert page["totals"] == {"received": [{"currency": "EUR", "total": 1234.56}], "sent": []}
    listed = client.get("/api/entities").json()
    assert listed["kinds"] == ["company"] and listed["kind"] is None
    assert listed["entities"] == [{"id": lumen, "kind": "company", "name": "Lumen Studio SAS", "records": 1,
                                   "latest": bill["occurred_at"], "waiting": 0}]  # they invoiced you, not you them
    assert client.get("/api/entities?kind=person").json()["entities"] == []


def test_directory_only_lists_an_unclassified_entity_when_it_is_a_counterparty(client, conn):
    save_me(conn, ME)
    invoice = invoice_answer(LUMEN, US)
    invoice["facts"][0]["object"] = "Extended warranty"
    invoice["parties"].append({"name": "Trade association", "kind": "organization", "role": "participant"})
    extracted(conn, invoice)
    resolve_all(conn)

    listed = client.get("/api/entities").json()
    assert [e["name"] for e in listed["entities"]] == ["Lumen Studio SAS", "Trade association"]
    assert listed["kinds"] == ["company", "organization"]
    assert client.get("/api/entities?kind=other").json()["entities"] == []
    detail = client.get(f"/api/entities/{_entity(conn, 'Extended warranty')}").json()
    assert detail["timeline"][0]["predicate"] == "payment_due"

    extracted(conn, invoice_answer({"name": "Unclassified supplier", "kind": "other"}, US))
    resolve_all(conn)
    filtered = client.get("/api/entities?kind=other").json()
    assert [e["name"] for e in filtered["entities"]] == ["Unclassified supplier"]
    assert filtered["kinds"] == ["company", "organization", "other"]


def test_totals_are_per_currency_and_direction(client, conn):  # spec anti-goals
    save_me(conn, ME)
    for gross, currency, number in ((100, "EUR", "F-1"), (50, "EUR", "F-2"), (30, "USD", "F-3")):
        extracted(conn, invoice_answer(LUMEN, US, gross=gross, currency=currency, number=number))
    extracted(conn, invoice_answer(US, LUMEN, gross=200, number="V-1"))
    resolve_all(conn)
    totals = client.get(f"/api/entities/{_entity(conn, 'Lumen Studio SAS')}").json()["totals"]
    assert totals == {"received": [{"currency": "EUR", "total": 150.0}, {"currency": "USD", "total": 30.0}],
                      "sent": [{"currency": "EUR", "total": 200.0}]}  # never one mixed sum


def test_a_document_flags_an_unknown_direction_and_unmatched_lines(client, conn):
    invoice = extracted(conn, invoice_answer(LUMEN, {"name": "Autre Client SARL"}))  # you are not a party
    statement = extracted(conn, _statement(("2026-11-25", -42.0, "PRLV SEPA 0042")))
    resolve_all(conn)
    page = client.get(f"/api/documents/{invoice}").json()
    [record] = page["records"]
    assert record["type"] == "invoice" and record["direction"] is None and "invoice" in page["directed"]
    assert record["counterparty_name"] in ("Lumen Studio SAS", "Autre Client SARL") and record["amount_gross"] == 1234.56
    [line] = client.get(f"/api/documents/{statement}").json()["lines"]
    assert (line["amount_gross"], line["fields"]["label"], line["invoice_doc"]) == (-42.0, "PRLV SEPA 0042", None)


def test_an_unknown_entity_is_404(client):
    assert client.get("/api/entities/999").status_code == 404


def test_a_failed_re_read_leaves_your_profile_as_it_was(client, conn, monkeypatch):  # review M1
    save_me(conn, ME)

    def broken(c):
        raise RuntimeError("re-reading failed")
    monkeypatch.setattr("classeur.app.resolve_all", broken)
    with pytest.raises(RuntimeError):
        put_identity(client, {"name": "Another Name SAS"})
    assert [e["name"] for e in load_me(conn)] == ["Atelier Exemple SARL"]


def test_who_i_am_accepts_bare_and_plural_identifiers_and_gives_them_back_with_their_keys(client, conn, monkeypatch):
    monkeypatch.setattr("classeur.app.resolve_all", lambda c: 0)
    r = put_identity(client,
                     {"kind": "person", "name": "Camille Exemple", "identifiers": "camille@exemple.fr\n+33 6 12 34 56 78"},
                     {"kind": "company", "name": "Atelier Exemple SARL",
                      "identifiers": "emails: billing@exemple.fr\nBG72PRCB92301455037801\nFR45987654321\nhttps://atelier.fr"})
    assert r.status_code == 200
    person, company = r.json()["entities"]
    assert person["identifiers"].splitlines() == ["email: camille@exemple.fr", "phone: +33612345678"]
    assert company["identifiers"].splitlines() == ["vat: FR45987654321", "iban: BG72PRCB92301455037801",
                                                   "email: billing@exemple.fr", "domain: atelier.fr"]


def test_who_i_am_never_silently_drops_invalid_identifiers(client, conn, monkeypatch):
    save_me(conn, ME)
    calls = []
    monkeypatch.setattr("classeur.app.resolve_all", lambda c: calls.append(1) or 0)
    r = put_identity(client, {"name": "Atelier Exemple SARL", "aliases": ["Atelier"],
                              "identifiers": "siren: 12345\nunknown: xyz"})
    assert r.status_code == 422 and calls == []
    answer = r.json()
    assert answer["detail"] == "Some identifier lines could not be read. Nothing was saved."
    assert len(answer["errors"]) == 2 and all(e.startswith("Atelier Exemple SARL: ") for e in answer["errors"])
    assert "siren: 12345" in answer["errors"][0] and "unknown: xyz" in answer["errors"][1]
    # Existing saved profile is untouched
    assert load_me(conn)[0]["identifiers"] == {"siren": "987654321", "vat": "FR45987654321"}


def test_entity_page_exposes_fact_title_and_description(client, conn):
    save_me(conn, ME)
    due = date.today() + timedelta(days=15)
    invoice = invoice_answer(LUMEN, US)
    invoice["facts"] = [{
        "subject": "Lumen Studio SAS", "predicate": "payment_due", "object": "Atelier Exemple SARL",
        "title": "Invoice F-2026-117 due", "description": "€1,234.56 payable to Lumen Studio SAS.",
        "happens_at": due.isoformat(), "ref": 5,
    }]
    extracted(conn, invoice)
    resolve_all(conn)
    page = client.get(f"/api/entities/{_entity(conn, 'Lumen Studio SAS')}").json()
    [coming] = page["upcoming"]
    assert (coming["title"], coming["description"], coming["value"]) == (
        "Invoice F-2026-117 due", "€1,234.56 payable to Lumen Studio SAS.", "€1,234.56 payable to Lumen Studio SAS.",
    )
