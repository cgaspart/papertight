from datetime import UTC, datetime
from decimal import Decimal

import pytest

from classeur.corrections import (ConflictError, CorrectionError, NotFoundError, apply_proposal, dismiss_proposal,
                                  propose_correct_record, propose_merge_entities, propose_retract_fact,
                                  propose_state_fact)
from classeur.identity import save_me
from classeur.payments import match_payments
from classeur.resolve import resolve_all
from tests.helpers import ME, extracted, invoice_answer


def _setup_invoice_and_bank(conn):
    save_me(conn, ME)
    inv_doc = extracted(conn, invoice_answer(
        {"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}},
        {"name": "Autre Client SARL"},  # direction is None because ME is missing from buyer
        gross=1234.56, currency="EUR", number="F-2026-117", when="2026-11-20",
    ))
    stmt_doc = extracted(conn, {
        "type": "bank_statement", "occurred_at": "2026-11-30", "summary": "Nov statement",
        "parties": [], "amounts": None, "fields": {}, "facts": [], "links": [],
        "bank_lines": [{"date": "2026-11-25", "amount": -1234.56, "currency": "EUR",
                        "label": "VIR SEPA LUMEN STUDIO F-2026-117", "ref": 1}],
    })
    resolve_all(conn)
    inv = conn.execute("select * from records where document_id = %s and type = 'invoice'", [inv_doc]).fetchone()
    return inv_doc, stmt_doc, inv


def test_correct_record_propose_and_apply_patches_allowlisted_fields_and_rematches_payments(conn):
    inv_doc, _, inv = _setup_invoice_and_bank(conn)
    assert inv["direction"] is None
    assert conn.execute("select count(*) as n from links where type = 'paid_by'").fetchone()["n"] == 0

    new_cp = conn.execute("insert into entities (kind, name, identifiers) values "
                          "('company', 'Lumen Studio Europe', '{\"vat\": \"FR12555666777\"}') returning id").fetchone()["id"]
    card = propose_correct_record(
        conn, record_id=inv["id"], evidence="This invoice is received from Lumen Studio Europe, date 2026-11-21",
        direction="received", occurred_at="2026-11-21", counterparty_id=new_cp,
        amount_net=1028.80, amount_tax=205.76, amount_gross=1234.56, currency="EUR",
    )
    assert card["kind"] == "correct_record" and card["status"] == "pending"
    assert any(l["href"] == f"/documents/{inv_doc}" for l in card["links"])
    fields_in_card = {r["field"] for r in card["rows"]}
    assert {"direction", "occurred_at", "counterparty"} <= fields_in_card
    # Proposal does not mutate Memory A before Apply.
    assert conn.execute("select direction from records where id = %s", [inv["id"]]).fetchone()["direction"] is None

    res = apply_proposal(conn, card["id"])
    assert res["status"] == "applied" and res["already_applied"] is False and res["correction_id"] > 0

    updated = conn.execute("select * from records where id = %s", [inv["id"]]).fetchone()
    assert updated["direction"] == "received"
    assert updated["occurred_at"] == datetime(2026, 11, 21, tzinfo=UTC)
    assert updated["counterparty"] == new_cp
    assert (updated["amount_gross"], updated["currency"]) == (Decimal("1234.56"), "EUR")
    # Payment matching re-ran automatically, so the bank line now pays this invoice.
    assert conn.execute("select count(*) as n from links where type = 'paid_by' and from_record = %s",
                        [inv["id"]]).fetchone()["n"] == 1
    # Ledger row keeps exact evidence and expected prior.
    ledger = conn.execute("select * from corrections where id = %s", [res["correction_id"]]).fetchone()
    assert ledger["kind"] == "correct_record" and ledger["target_key"] == inv["stable_key"]
    assert ledger["evidence"] == "This invoice is received from Lumen Studio Europe, date 2026-11-21"
    assert ledger["prior"]["direction"] is None


def test_correct_record_validation_rules(conn):
    _, _, inv = _setup_invoice_and_bank(conn)
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=inv["id"], evidence="q")  # empty patch
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=inv["id"], evidence="q", type="quote")  # not allowlisted
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=inv["id"], evidence="q", direction="sideways")
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=inv["id"], evidence="q", occurred_at="not-a-date")
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=inv["id"], evidence="q", currency="EU")  # not 3-letter ISO
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=inv["id"], evidence="q", currency=None)  # amounts remain set!
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=inv["id"], evidence="q", amount_gross=True)
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=inv["id"], evidence="q", amount_gross=float("nan"))
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=inv["id"], evidence="q", counterparty_id=999_999)
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=999_999, evidence="q", direction="sent")
    # No-op patch (same value as DB) is rejected.
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=inv["id"], evidence="q", currency="EUR")
    # Record with no currency cannot get an amount without setting currency too.
    no_cur_doc = extracted(conn, {"type": "email", "occurred_at": "2026-11-20", "summary": "Hi", "parties": [],
                                  "amounts": None, "fields": {}, "facts": [], "links": [], "bank_lines": []})
    resolve_all(conn)
    email_rec = conn.execute("select id from records where document_id = %s", [no_cur_doc]).fetchone()["id"]
    with pytest.raises(CorrectionError):
        propose_correct_record(conn, record_id=email_rec, evidence="q", amount_gross=50.0)


def test_state_fact_propose_and_apply_appends_fact_and_shows_previous_latest_on_card(conn):
    save_me(conn, ME)
    inv_doc = extracted(conn, invoice_answer({"name": "Lumen Studio SAS"}, {"name": "Atelier Exemple SARL"}))
    resolve_all(conn)
    lumen = conn.execute("select id from entities where name = 'Lumen Studio SAS'").fetchone()["id"]
    me_id = conn.execute("select id from entities where is_me").fetchone()["id"]

    card = propose_state_fact(
        conn, subject_id=lumen, predicate="Payment Due", value="extended to 2026-12-30",
        evidence="Lumen extended the due date to 30 Dec", object_id=me_id,
        happens_at="2026-12-30", stated_at="2026-11-24T15:00:00Z",
    )
    assert card["kind"] == "state_fact"
    assert any(l["href"] == f"/entities/{lumen}" for l in card["links"])
    assert "Current latest" in (card["note"] or "") and "due" in card["note"]

    res = apply_proposal(conn, card["id"])
    cid = res["correction_id"]
    # Append-only: both old extracted fact and new user-stated fact exist in facts; new wins current_facts.
    all_facts = conn.execute("select value, stable_key, record_id, confidence from facts where subject = %s order by id",
                             [lumen]).fetchall()
    assert len(all_facts) == 2
    assert all_facts[1] == {"value": "extended to 2026-12-30", "stable_key": f"corr:{cid}",
                            "record_id": None, "confidence": 1.0}
    latest = conn.execute("select value from current_facts where subject = %s and predicate = 'payment_due'",
                          [lumen]).fetchone()
    assert latest == {"value": "extended to 2026-12-30"}


def test_state_fact_supports_optional_title_and_survives_replay(conn):
    save_me(conn, ME)
    extracted(conn, invoice_answer({"name": "Lumen Studio SAS"}, {"name": "Atelier Exemple SARL"}))
    resolve_all(conn)
    lumen = conn.execute("select id from entities where name = 'Lumen Studio SAS'").fetchone()["id"]

    card = propose_state_fact(
        conn, subject_id=lumen, predicate="renewal", title="Annual support renews",
        value="Support agreement renews unless cancelled 60 days ahead.",
        evidence="Added renewal reminder", happens_at="2027-06-01", stated_at="2026-11-24T15:00:00Z",
    )
    assert any(r["field"] == "title" and r["after"] == "Annual support renews" for r in card["rows"])
    apply_proposal(conn, card["id"])
    assert conn.execute("select title, value from current_facts where subject = %s and predicate = 'renewal'",
                        [lumen]).fetchone() == {
        "title": "Annual support renews",
        "value": "Support agreement renews unless cancelled 60 days ahead.",
    }
    resolve_all(conn)
    assert conn.execute(
        "select cf.title, cf.value from current_facts cf join entities e on e.id = cf.subject "
        "where e.name = 'Lumen Studio SAS' and cf.predicate = 'renewal'",
    ).fetchone() == {
        "title": "Annual support renews",
        "value": "Support agreement renews unless cancelled 60 days ahead.",
    }


def test_retract_fact_propose_and_apply_removes_fact(conn):
    save_me(conn, ME)
    inv_doc = extracted(conn, invoice_answer({"name": "Lumen Studio SAS"}, {"name": "Atelier Exemple SARL"}))
    resolve_all(conn)
    fact = conn.execute("select * from facts").fetchone()

    card = propose_retract_fact(conn, fact_id=fact["id"], evidence="That due date was never agreed")
    assert card["kind"] == "retract_fact"
    assert any(l["href"].startswith(f"/documents/{inv_doc}") for l in card["links"])
    assert conn.execute("select count(*) as n from facts").fetchone()["n"] == 1  # untouched before Apply

    res = apply_proposal(conn, card["id"])
    assert res["status"] == "applied"
    assert conn.execute("select count(*) as n from facts").fetchone()["n"] == 0
    assert conn.execute("select count(*) as n from current_facts").fetchone()["n"] == 0


def test_merge_entities_moves_records_facts_links_drops_self_loops_and_rematches_payments(conn):
    save_me(conn, ME)
    extracted(conn, invoice_answer({"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}},
                                   {"name": "Atelier Exemple SARL"}, gross=500.00, number="F-1"))
    extracted(conn, {
        **invoice_answer({"name": "Apex Services"}, {"name": "Atelier Exemple SARL"}, gross=750.00, number="F-2"),
        "links": [{"from": "Lumen Studio SAS", "type": "partner_of", "to": "Apex Services", "ref": 1}],
    })
    # Bank line mentions "LUMEN STUDIO" for the 750.00 invoice billed under "Apex Services": unmatched before merge!
    extracted(conn, {
        "type": "bank_statement", "occurred_at": "2026-11-30", "summary": "Nov", "parties": [], "amounts": None,
        "fields": {}, "facts": [], "links": [],
        "bank_lines": [{"date": "2026-11-26", "amount": -750.00, "currency": "EUR", "label": "VIR LUMEN STUDIO", "ref": 1}],
    })
    resolve_all(conn)
    assert conn.execute("select count(*) as n from links where type = 'paid_by'").fetchone()["n"] == 0

    src = conn.execute("select * from entities where name = 'Apex Services'").fetchone()
    tgt = conn.execute("select * from entities where name = 'Lumen Studio SAS'").fetchone()

    card = propose_merge_entities(conn, source_entity_id=src["id"], target_entity_id=tgt["id"],
                                  evidence="Apex Services is the same company as Lumen Studio SAS")
    assert card["counts"] == {"records": 1, "facts": 1, "links": 1}
    assert {l["href"] for l in card["links"]} == {f"/entities/{src['id']}", f"/entities/{tgt['id']}"}

    res = apply_proposal(conn, card["id"])
    assert res["status"] == "applied"
    assert conn.execute("select 1 from entities where id = %s", [src["id"]]).fetchone() is None
    kept = conn.execute("select * from entities where id = %s", [tgt["id"]]).fetchone()
    assert "Apex Services" in kept["aliases"]
    assert conn.execute("select count(*) as n from records where counterparty = %s", [tgt["id"]]).fetchone()["n"] == 2
    assert conn.execute("select count(*) as n from facts where subject = %s", [tgt["id"]]).fetchone()["n"] == 2
    # Self-loop link partner_of(tgt -> tgt) was dropped cleanly.
    assert conn.execute("select count(*) as n from links where from_entity = to_entity").fetchone()["n"] == 0
    # Payment matching re-ran with the merged aliases, matching the 750.00 bank line to F-2!
    assert conn.execute("select count(*) as n from links where type = 'paid_by'").fetchone()["n"] == 1


def test_merge_entities_refuses_is_me_and_same_entity(conn):
    save_me(conn, ME)
    me = conn.execute("select id from entities where is_me").fetchone()["id"]
    other = conn.execute("insert into entities (kind, name) values ('company', 'Lumen Studio') returning id").fetchone()["id"]
    with pytest.raises(CorrectionError):
        propose_merge_entities(conn, source_entity_id=other, target_entity_id=me, evidence="q")
    with pytest.raises(CorrectionError):
        propose_merge_entities(conn, source_entity_id=me, target_entity_id=other, evidence="q")
    with pytest.raises(CorrectionError):
        propose_merge_entities(conn, source_entity_id=other, target_entity_id=other, evidence="q")


def test_apply_is_idempotent_and_rejects_stale_or_dismissed_proposals(conn):
    _, _, inv = _setup_invoice_and_bank(conn)
    card = propose_correct_record(conn, record_id=inv["id"], evidence="q", direction="received")
    first = apply_proposal(conn, card["id"])
    second = apply_proposal(conn, card["id"])
    assert first["already_applied"] is False and second["already_applied"] is True
    assert first["correction_id"] == second["correction_id"]
    assert conn.execute("select count(*) as n from corrections").fetchone()["n"] == 1
    with pytest.raises(ConflictError):
        dismiss_proposal(conn, card["id"])

    # Stale target: record changes after proposal is created -> 409 ConflictError without mutating DB.
    stale_card = propose_correct_record(conn, record_id=inv["id"], evidence="q", direction="sent")
    conn.execute("update records set direction = null where id = %s", [inv["id"]])
    with pytest.raises(ConflictError):
        apply_proposal(conn, stale_card["id"])
    assert conn.execute("select direction from records where id = %s", [inv["id"]]).fetchone()["direction"] is None
    assert conn.execute("select count(*) as n from corrections").fetchone()["n"] == 1

    # Dismiss is idempotent; applying a dismissed proposal raises ConflictError.
    d1 = dismiss_proposal(conn, stale_card["id"])
    d2 = dismiss_proposal(conn, stale_card["id"])
    assert d1["already_dismissed"] is False and d2["already_dismissed"] is True
    with pytest.raises(ConflictError):
        apply_proposal(conn, stale_card["id"])

    with pytest.raises(NotFoundError):
        apply_proposal(conn, 999_999)
    with pytest.raises(NotFoundError):
        dismiss_proposal(conn, 999_999)


def test_apply_rejects_currency_clear_if_sibling_amount_was_added_meanwhile(conn):
    doc = extracted(conn, {
        "type": "invoice", "occurred_at": "2026-11-20", "summary": "x", "parties": [],
        "amounts": {"net": None, "tax": None, "gross": 100.00, "currency": "EUR"},
        "fields": {}, "facts": [], "links": [], "bank_lines": [],
    })
    resolve_all(conn)
    rec = conn.execute("select id from records where document_id = %s", [doc]).fetchone()["id"]
    card = propose_correct_record(conn, record_id=rec, evidence="clear", amount_gross=None, currency=None)
    # Concurrent edit adds amount_net (not part of card's prior).
    conn.execute("update records set amount_net = 80.00 where id = %s", [rec])
    with pytest.raises(ConflictError):
        apply_proposal(conn, card["id"])
    assert conn.execute("select currency from records where id = %s", [rec]).fetchone()["currency"] == "EUR"


def test_correct_record_moves_a_record_to_another_of_your_companies_and_keeps_it_after_a_rebuild(conn):
    save_me(conn, [*ME, {"kind": "company", "name": "Lumiere Studio SAS", "aliases": [], "identifiers": {}}])
    doc = extracted(conn, invoice_answer({"name": "Exafunction, Inc."}, {"name": "Atelier Exemple SARL"},
                                         gross=30, currency="USD", number="Q2-15", when="2026-03-02"))
    resolve_all(conn)
    rec = conn.execute("select * from records where document_id = %s and type = 'invoice'", [doc]).fetchone()
    mine = {r["name"]: r["id"] for r in conn.execute("select id, name from entities where is_me")}
    assert rec["own_entity"] == mine["Atelier Exemple SARL"]

    card = propose_correct_record(conn, record_id=rec["id"], evidence="Windsurf is Lumiere Studio's",
                                  own_entity_id=mine["Lumiere Studio SAS"])
    assert card["rows"] == [{"field": "own_entity", "before": "Atelier Exemple SARL",
                               "after": "Lumiere Studio SAS"}]
    apply_proposal(conn, card["id"])
    resolve_all(conn)  # records are rebuilt from the documents; the correction is played again on them
    again = conn.execute("select id, own_entity from records where document_id = %s and type = 'invoice'",
                         [doc]).fetchone()
    assert again["own_entity"] == mine["Lumiere Studio SAS"]

    other = conn.execute("select id from entities where name = 'Exafunction, Inc.'").fetchone()["id"]
    with pytest.raises(CorrectionError, match="own companies"):
        propose_correct_record(conn, record_id=again["id"], evidence="x", own_entity_id=other)
