from decimal import Decimal

import pytest
from psycopg.types.json import Jsonb

from classeur.corrections import (ConflictError, NotFoundError, apply_proposal, conflict_count, list_corrections,
                                  propose_correct_record, propose_merge_entities, propose_retract_fact,
                                  propose_state_fact, undo_correction)
from classeur.identity import save_me
from classeur.resolve import resolve_all, resolve_document
from tests.helpers import ME, extracted, invoice_answer


def _logical_state(conn):
    entities = sorted(
        (e["kind"], e["name"], e["is_me"], tuple(sorted(e["aliases"])), sorted(e["identifiers"].items()))
        for e in conn.execute("select kind, name, is_me, aliases, identifiers from entities")
    )
    records = sorted(
        (r["stable_key"], r["type"], r["occurred_at"], r["cp"], r["direction"],
         r["amount_net"], r["amount_tax"], r["amount_gross"], r["currency"])
        for r in conn.execute(
            "select r.stable_key, r.type, r.occurred_at, e.name as cp, r.direction, "
            "r.amount_net, r.amount_tax, r.amount_gross, r.currency "
            "from records r left join entities e on e.id = r.counterparty"
        )
    )
    facts = sorted(
        (f["stable_key"], f["subj"], f["predicate"], f["obj"], f["value"], f["happens_at"], f["stated_at"])
        for f in conn.execute(
            "select f.stable_key, s.name as subj, f.predicate, o.name as obj, f.value, f.happens_at, f.stated_at "
            "from facts f join entities s on s.id = f.subject left join entities o on o.id = f.object"
        )
    )
    links = sorted(
        (l["type"], l["fe"] or l["fr"] or "", l["te"] or l["tr"] or "")
        for l in conn.execute(
            """select l.type, fe.name as fe, fr.stable_key as fr, te.name as te, tr.stable_key as tr
               from links l
               left join entities fe on fe.id = l.from_entity
               left join records fr on fr.id = l.from_record
               left join entities te on te.id = l.to_entity
               left join records tr on tr.id = l.to_record"""
        )
    )
    return {"entities": entities, "records": records, "facts": facts, "links": links}


def test_direct_apply_matches_resolve_all_replay_across_all_four_types(conn):
    save_me(conn, ME)
    d1 = extracted(conn, invoice_answer({"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}},
                                        {"name": "Atelier Exemple SARL"}, gross=500.00, number="F-1"))
    d2 = extracted(conn, invoice_answer({"name": "Apex Services"}, {"name": "Autre Client SARL"},
                                        gross=750.00, number="F-2"))
    stmt = extracted(conn, {
        "type": "bank_statement", "occurred_at": "2026-11-30", "summary": "Nov",
        "parties": [], "amounts": None, "fields": {}, "facts": [], "links": [],
        "bank_lines": [
            {"date": "2026-11-26", "amount": -10.00, "currency": "EUR", "label": "BANK FEE", "ref": 1},
            {"date": "2026-11-26", "amount": -10.00, "currency": "EUR", "label": "BANK FEE", "ref": 2},
            {"date": "2026-11-26", "amount": -750.00, "currency": "EUR", "label": "VIR LUMEN STUDIO", "ref": 3},
        ],
    })
    resolve_all(conn)

    # 1. Merge Apex Services -> Lumen Studio SAS.
    apex = conn.execute("select id from entities where name = 'Apex Services'").fetchone()["id"]
    lumen = conn.execute("select id from entities where name = 'Lumen Studio SAS'").fetchone()["id"]
    apply_proposal(conn, propose_merge_entities(conn, source_entity_id=apex, target_entity_id=lumen, evidence="merge")["id"])

    # 2. Fix direction on F-2 (now received -> matches -750.00 bank line!) and adjust the 2nd duplicate bank fee.
    rec_f2 = conn.execute("select id from records where document_id = %s and type = 'invoice'", [d2]).fetchone()["id"]
    apply_proposal(conn, propose_correct_record(conn, record_id=rec_f2, evidence="received", direction="received")["id"])
    fees = conn.execute("select id from records where document_id = %s and type = 'bank_line' and amount_gross = -10.00 "
                        "order by id", [stmt]).fetchall()
    apply_proposal(conn, propose_correct_record(conn, record_id=fees[1]["id"], evidence="wrong fee",
                                                amount_gross=-12.50, currency="EUR")["id"])

    # 3. State two facts on Lumen Studio SAS, then retract one of them plus one extracted fact from d1.
    apply_proposal(conn, propose_state_fact(conn, subject_id=lumen, predicate="callback", value="Call Thursday",
                                            evidence="call", happens_at="2026-12-03",
                                            stated_at="2026-11-24T10:00:00Z")["id"])
    f_temp_cid = apply_proposal(conn, propose_state_fact(
        conn, subject_id=lumen, predicate="note", value="temporary note", evidence="temp",
        stated_at="2026-11-24T11:00:00Z")["id"])["correction_id"]
    temp_fact_id = conn.execute("select id from facts where stable_key = %s", [f"corr:{f_temp_cid}"]).fetchone()["id"]
    apply_proposal(conn, propose_retract_fact(conn, fact_id=temp_fact_id, evidence="retract temp")["id"])
    d1_fact = conn.execute("select f.id from facts f join records r on r.id = f.record_id where r.document_id = %s",
                           [d1]).fetchone()["id"]
    apply_proposal(conn, propose_retract_fact(conn, fact_id=d1_fact, evidence="retract extracted")["id"])

    direct_state = _logical_state(conn)
    assert any(l[0] == "paid_by" for l in direct_state["links"])

    # Golden invariant: full rebuild + replay produces the exact same logical state with 0 conflicts.
    resolve_all(conn)
    assert conflict_count(conn) == 0
    assert _logical_state(conn) == direct_state


def test_replay_handles_both_orders_of_correct_and_merge(conn):
    save_me(conn, ME)
    d1 = extracted(conn, invoice_answer({"name": "Alpha SARL"}, {"name": "Atelier Exemple SARL"}, number="F-1"))
    extracted(conn, invoice_answer({"name": "Beta SAS"}, {"name": "Atelier Exemple SARL"}, number="F-2"))
    extracted(conn, invoice_answer({"name": "Gamma SA"}, {"name": "Atelier Exemple SARL"}, number="F-3"))
    resolve_all(conn)

    alpha = conn.execute("select id from entities where name = 'Alpha SARL'").fetchone()["id"]
    beta = conn.execute("select id from entities where name = 'Beta SAS'").fetchone()["id"]
    gamma = conn.execute("select id from entities where name = 'Gamma SA'").fetchone()["id"]
    rec1 = conn.execute("select id from records where document_id = %s", [d1]).fetchone()["id"]

    # Correct F-1 counterparty Alpha -> Gamma, state a fact on Alpha, THEN merge Alpha -> Beta.
    apply_proposal(conn, propose_correct_record(conn, record_id=rec1, evidence="fix cp", counterparty_id=gamma)["id"])
    apply_proposal(conn, propose_state_fact(conn, subject_id=alpha, predicate="status", value="active",
                                            evidence="active", stated_at="2026-11-24T12:00:00Z")["id"])
    apply_proposal(conn, propose_merge_entities(conn, source_entity_id=alpha, target_entity_id=beta, evidence="merge")["id"])

    direct = _logical_state(conn)
    resolve_all(conn)
    assert conflict_count(conn) == 0
    assert _logical_state(conn) == direct


def test_resolve_document_replays_merges_and_document_corrections(conn):
    save_me(conn, ME)
    d1 = extracted(conn, invoice_answer({"name": "Lumen Studio SAS"}, {"name": "Autre Client SARL"}, number="F-1"))
    d2 = extracted(conn, invoice_answer({"name": "Apex Services"}, {"name": "Atelier Exemple SARL"}, number="F-2"))
    resolve_all(conn)

    rec1 = conn.execute("select id from records where document_id = %s", [d1]).fetchone()["id"]
    f1 = conn.execute("select f.id from facts f join records r on r.id = f.record_id where r.document_id = %s",
                      [d1]).fetchone()["id"]
    apex = conn.execute("select id from entities where name = 'Apex Services'").fetchone()["id"]
    lumen = conn.execute("select id from entities where name = 'Lumen Studio SAS'").fetchone()["id"]

    apply_proposal(conn, propose_correct_record(conn, record_id=rec1, evidence="fix dir", direction="received")["id"])
    apply_proposal(conn, propose_retract_fact(conn, fact_id=f1, evidence="bad fact")["id"])
    apply_proposal(conn, propose_merge_entities(conn, source_entity_id=apex, target_entity_id=lumen, evidence="same")["id"])

    # Re-resolving d1 keeps both its record patch and its retracted fact.
    resolve_document(conn, d1)
    assert conn.execute("select direction from records where document_id = %s", [d1]).fetchone() == {"direction": "received"}
    assert conn.execute("select count(*) as n from facts f join records r on r.id = f.record_id where r.document_id = %s",
                        [d1]).fetchone()["n"] == 0

    # A brand-new document mentioning the merged-away entity "Apex Services" resolves directly into Lumen Studio SAS.
    d3 = extracted(conn, invoice_answer({"name": "Apex Services"}, {"name": "Atelier Exemple SARL"}, number="F-3"))
    resolve_document(conn, d3)
    cp_name = conn.execute("select e.name from records r join entities e on e.id = r.counterparty where r.document_id = %s",
                           [d3]).fetchone()["name"]
    assert cp_name == "Lumen Studio SAS"
    assert conn.execute("select count(*) as n from entities where name = 'Apex Services'").fetchone()["n"] == 0


def test_undo_appends_revoke_entry_and_restores_state_idempotently(conn):
    save_me(conn, ME)
    d1 = extracted(conn, invoice_answer({"name": "Lumen Studio SAS"}, {"name": "Atelier Exemple SARL"}, number="F-1"))
    d2 = extracted(conn, invoice_answer({"name": "Apex Services"}, {"name": "Autre Client SARL"}, number="F-2"))
    resolve_all(conn)
    baseline = _logical_state(conn)

    apex = conn.execute("select id from entities where name = 'Apex Services'").fetchone()["id"]
    lumen = conn.execute("select id from entities where name = 'Lumen Studio SAS'").fetchone()["id"]
    rec2 = conn.execute("select id from records where document_id = %s", [d2]).fetchone()["id"]
    f1 = conn.execute("select f.id from facts f join records r on r.id = f.record_id where r.document_id = %s",
                      [d1]).fetchone()["id"]

    c_merge = apply_proposal(conn, propose_merge_entities(conn, source_entity_id=apex, target_entity_id=lumen, evidence="m")["id"])["correction_id"]
    c_rec = apply_proposal(conn, propose_correct_record(conn, record_id=rec2, evidence="r", direction="received")["id"])["correction_id"]
    c_state = apply_proposal(conn, propose_state_fact(conn, subject_id=lumen, predicate="note", value="hi",
                                                      evidence="s", stated_at="2026-11-24T12:00:00Z")["id"])["correction_id"]
    c_ret = apply_proposal(conn, propose_retract_fact(conn, fact_id=f1, evidence="x")["id"])["correction_id"]

    for cid in (c_ret, c_state, c_rec, c_merge):
        r1 = undo_correction(conn, cid)
        assert r1["status"] == "revoked" and r1["already_revoked"] is False
        r2 = undo_correction(conn, cid)
        assert r2["status"] == "revoked" and r2["already_revoked"] is True

    # Strictly append-only: 4 original rows + 4 revoke rows = 8 rows total.
    assert conn.execute("select count(*) as n from corrections").fetchone()["n"] == 8
    assert conn.execute("select count(*) as n from corrections where kind = 'revoke'").fetchone()["n"] == 4
    assert _logical_state(conn) == baseline
    assert conflict_count(conn) == 0

    revoke_id = conn.execute("select id from corrections where kind = 'revoke' limit 1").fetchone()["id"]
    with pytest.raises(ConflictError):
        undo_correction(conn, revoke_id)
    with pytest.raises(NotFoundError):
        undo_correction(conn, 999_999)


def test_replay_surfaces_visible_conflicts_instead_of_skipping_silently(conn):
    # Case 1: target_missing when extraction changes and drops a bank line / fact.
    save_me(conn, ME)
    stmt = extracted(conn, {
        "type": "bank_statement", "occurred_at": "2026-11-30", "summary": "Nov",
        "parties": [], "amounts": None, "fields": {},
        "facts": [{"subject": "Lumen Studio SAS", "predicate": "note", "object": None, "value": "old",
                   "happens_at": None, "ref": 1}],
        "links": [],
        "bank_lines": [{"date": "2026-11-25", "amount": -20.00, "currency": "EUR", "label": "FEE", "ref": 2}],
    })
    resolve_all(conn)
    bl = conn.execute("select id from records where document_id = %s and type = 'bank_line'", [stmt]).fetchone()["id"]
    ft = conn.execute("select f.id from facts f join records r on r.id = f.record_id where r.document_id = %s",
                      [stmt]).fetchone()["id"]
    c_bl = apply_proposal(conn, propose_correct_record(conn, record_id=bl, evidence="fix fee", amount_gross=-25.00, currency="EUR")["id"])["correction_id"]
    c_ft = apply_proposal(conn, propose_retract_fact(conn, fact_id=ft, evidence="drop fact")["id"])["correction_id"]

    # Mutate stored extraction so both targets vanish, then rebuild.
    doc = conn.execute("select extraction from documents where id = %s", [stmt]).fetchone()["extraction"]
    doc["output"]["bank_lines"] = []
    doc["output"]["facts"] = []
    conn.execute("update documents set extraction = %s where id = %s", [Jsonb(doc), stmt])
    resolve_all(conn)

    conflicts, entries = list_corrections(conn)
    assert {c["correction_id"] for c in conflicts} == {c_bl, c_ft}
    assert all(c["code"] == "target_missing" for c in conflicts)
    assert all(e["status"] == "conflict" for e in entries)

    # Revoking clears conflicts.
    undo_correction(conn, c_bl)
    undo_correction(conn, c_ft)
    assert conflict_count(conn) == 0

    # Case 2: prior_mismatch vs already_satisfied when /me changes raw direction.
    inv = extracted(conn, invoice_answer({"name": "Unknown Seller", "identifiers": {"siren": ["111222333"]}},
                                         {"name": "Unknown Buyer", "identifiers": {"siren": ["444555666"]}}, number="F-9"))
    resolve_all(conn)
    rec = conn.execute("select id from records where document_id = %s", [inv]).fetchone()["id"]
    c_dir = apply_proposal(conn, propose_correct_record(conn, record_id=rec, evidence="we bought this",
                                                        direction="received")["id"])["correction_id"]

    # If /me claims the buyer -> raw resolve now produces 'received' (matches after) -> already satisfied, 0 conflicts!
    save_me(conn, [*ME, {"kind": "company", "name": "Unknown Buyer", "aliases": [], "identifiers": {"siren": "444555666"}}])
    resolve_all(conn)
    assert conflict_count(conn) == 0
    assert conn.execute("select direction from records where document_id = %s", [inv]).fetchone() == {"direction": "received"}

    # If /me instead claims the seller -> raw resolve produces 'sent' (neither prior None nor after 'received') -> conflict!
    save_me(conn, [*ME, {"kind": "company", "name": "Unknown Seller", "aliases": [], "identifiers": {"siren": "111222333"}}])
    resolve_all(conn)
    conflicts, _ = list_corrections(conn)
    assert [(c["correction_id"], c["code"]) for c in conflicts] == [(c_dir, "prior_mismatch")]
    assert conn.execute("select direction from records where document_id = %s", [inv]).fetchone() == {"direction": "sent"}


def test_long_document_and_multisheet_corrections_survive_reread_and_resample(conn):
    """Sampling a truncated contract or multi-sheet workbook is deterministic across re-reads, and corrections on
    their records/facts survive element renumbering, re-extraction, resolve_document, and resolve_all with 0 conflicts."""
    from datetime import date
    from classeur.extraction import SYSTEM_PROMPT, build_messages, count_tokens, extract_document
    from classeur.readers import Element
    from classeur.store import add_file, insert_elements

    save_me(conn, ME)
    today = date(2026, 11, 25)

    # 1. Long truncated contract (head + middle clause + tail)
    contract_doc, _ = add_file(conn, b"sonesta-hma-long-contract", "sonesta_hma.htm")
    contract_elems = [
        Element("text", "Hotel Management Agreement between Sonesta Operator LLC and Meridian Owner LLC.", method="docling"),
        Element("text", "Section 3.1 Initial Term ends June 30, 2040 unless renewed.", method="docling"),
        *[Element("text", f"Boilerplate clause {i} " + ("standard hotel operating covenant " * 25), method="docling")
          for i in range(45)],
        Element("text", "Section 10.1 Base Fee is 3.0% of Gross Revenues.", method="docling"),
        Element("text", "Exhibit A Governing Law: State of Maryland.", method="docling"),
    ]
    insert_elements(conn, contract_doc, contract_elems, default_method="docling")

    # 2. Multi-sheet truncated workbook
    sheet_doc, _ = add_file(conn, b"grand-harbor-pnl-workbook", "grand_harbor_pnl.xlsx")
    sheet_elems = [
        *[Element("table_row", f"Line Item: Row {i} | 2025 Actual: {1000 + i} | 2025 Budget: {950 + i}",
                  locator={"sheet": "Summary_PnL", "row": i + 2}, method="openpyxl") for i in range(1, 35)],
        Element("table_row", "Line Item: Net Operating Income | 2025 Actual: 8422689.18 | 2025 Budget: 7626100.00",
                locator={"sheet": "Summary_PnL", "row": 38}, method="openpyxl"),
        *[Element("table_row", f"Account: GL {i} | Vendor: Vendor {i} | Amount: {500 + i}",
                  locator={"sheet": "GL_Detail", "row": i + 2}, method="openpyxl") for i in range(1, 35)],
    ]
    insert_elements(conn, sheet_doc, sheet_elems, default_method="openpyxl")

    def _first_id(doc_id: int) -> int:
        return conn.execute("select min(id) as id from elements where document_id = %s", [doc_id]).fetchone()["id"]

    def _extract_both():
        budget = count_tokens(SYSTEM_PROMPT) + 937
        c_msgs, c_cut = build_messages(conn, contract_doc, today=today, budget=budget)
        s_msgs, s_cut = build_messages(conn, sheet_doc, today=today, budget=budget)
        assert c_cut and s_cut
        c_ref = _first_id(contract_doc)
        s_ref = _first_id(sheet_doc)
        c_out = {
            "type": "contract", "occurred_at": "2025-07-01", "summary": "Sonesta HMA",
            "parties": [{"name": "Sonesta Operator LLC", "role": "seller", "kind": "company", "identifiers": {}, "ref": c_ref}],
            "amounts": None, "fields": {"base_fee": "3.0%"},
            "facts": [{"subject": "Sonesta Operator LLC", "predicate": "contract_ends", "object": None,
                       "value": "2040-06-30", "happens_at": "2040-06-30", "ref": c_ref}],
            "links": [], "bank_lines": [],
        }
        s_out = {
            "type": "financial_statement", "occurred_at": "2025-12-31", "summary": "Grand Harbor 2025 P&L",
            "parties": [{"name": "Grand Harbor Hotel", "role": "other", "kind": "company", "identifiers": {}, "ref": s_ref}],
            "amounts": {"net": None, "tax": None, "gross": 8422689.18, "currency": "USD"},
            "fields": {},
            "facts": [{"subject": "Grand Harbor Hotel", "predicate": "annual_noi", "object": None,
                       "value": "8422689.18 USD", "happens_at": "2025-12-31", "ref": s_ref}],
            "links": [], "bank_lines": [],
        }
        import json, re
        wrap = lambda out: lambda _body: {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out)}}]}
        extract_document(conn, contract_doc, wrap(c_out), today=today)
        extract_document(conn, sheet_doc, wrap(s_out), today=today)
        # Normalize out changing element IDs and compare the sampled Elements section across re-reads.
        norm = lambda msgs: re.sub(r"^#\d+ ", "#ID ", msgs[1]["content"].split("Elements:\n", 1)[1], flags=re.M)
        return norm(c_msgs), norm(s_msgs)

    first_c_prompt, first_s_prompt = _extract_both()
    resolve_all(conn)

    # Apply contract fact correction ("contract ends in 2031"): retract 2040-06-30 and state 2031-06-30.
    c_fact = conn.execute(
        "select f.id, f.subject from facts f join records r on r.id = f.record_id "
        "where r.document_id = %s and f.predicate = 'contract_ends'", [contract_doc],
    ).fetchone()
    apply_proposal(conn, propose_retract_fact(conn, fact_id=c_fact["id"], evidence="Amended term")["id"])
    apply_proposal(conn, propose_state_fact(
        conn, subject_id=c_fact["subject"], predicate="contract_ends", value="2031-06-30",
        happens_at="2031-06-30", evidence="Amended to 2031", stated_at="2026-11-25T10:00:00Z",
    )["id"])

    # Apply spreadsheet figure correction: patch primary record amount_gross and override annual_noi fact.
    s_rec = conn.execute("select id from records where document_id = %s", [sheet_doc]).fetchone()["id"]
    s_fact = conn.execute(
        "select f.id, f.subject from facts f join records r on r.id = f.record_id "
        "where r.document_id = %s and f.predicate = 'annual_noi'", [sheet_doc],
    ).fetchone()
    apply_proposal(conn, propose_correct_record(
        conn, record_id=s_rec, evidence="Restated FY2025 NOI", amount_gross=8500000.00, currency="USD",
    )["id"])
    apply_proposal(conn, propose_retract_fact(conn, fact_id=s_fact["id"], evidence="Restated NOI")["id"])
    apply_proposal(conn, propose_state_fact(
        conn, subject_id=s_fact["subject"], predicate="annual_noi", value="8500000.00 USD",
        happens_at="2025-12-31", evidence="Audit adjustment", stated_at="2026-11-25T10:05:00Z",
    )["id"])

    # Simulate a full re-read: delete & re-insert all elements (fresh IDs), re-sample, re-extract, re-resolve.
    for doc_id, elems, mth in ((contract_doc, contract_elems, "docling"), (sheet_doc, sheet_elems, "openpyxl")):
        conn.execute("delete from elements where document_id = %s", [doc_id])
        insert_elements(conn, doc_id, elems, default_method=mth)
    second_c_prompt, second_s_prompt = _extract_both()
    assert second_c_prompt == first_c_prompt
    assert second_s_prompt == first_s_prompt

    resolve_document(conn, contract_doc)
    resolve_document(conn, sheet_doc)
    assert conflict_count(conn) == 0

    resolve_all(conn)
    assert conflict_count(conn) == 0

    # Verify both corrections survived re-read cleanly in live tables and current_facts.
    c_ends = conn.execute(
        "select value from current_facts cf join entities e on e.id = cf.subject "
        "where e.name = 'Sonesta Operator LLC' and cf.predicate = 'contract_ends'"
    ).fetchall()
    assert [r["value"] for r in c_ends] == ["2031-06-30"]
    assert conn.execute("select count(*) as n from facts where value = '2040-06-30'").fetchone()["n"] == 0

    s_row = conn.execute("select amount_gross, currency from records where document_id = %s", [sheet_doc]).fetchone()
    assert s_row == {"amount_gross": Decimal("8500000.00"), "currency": "USD"}
    s_noi = conn.execute(
        "select value from current_facts cf join entities e on e.id = cf.subject "
        "where e.name = 'Grand Harbor Hotel' and cf.predicate = 'annual_noi'"
    ).fetchall()
    assert [r["value"] for r in s_noi] == ["8500000.00 USD"]
