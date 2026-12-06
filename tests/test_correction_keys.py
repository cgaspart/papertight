from datetime import UTC, datetime

from classeur.corrections import (backfill_stable_keys, bank_line_key, entity_selector, fact_key, record_key,
                                  resolve_entity_selector, stated_fact_key)
from classeur.identity import save_me
from classeur.resolve import resolve_all, resolve_document
from tests.helpers import ME, extracted, invoice_answer


def _statement_doc(conn):
    statement = {
        "type": "bank_statement",
        "occurred_at": "2026-11-30",
        "summary": "November statement.",
        "parties": [],
        "amounts": None,
        "fields": {},
        "facts": [
            {"subject": "Lumen Studio SAS", "predicate": "note", "object": None, "value": "check fee",
             "happens_at": None, "ref": 1},
            {"subject": "Lumen Studio SAS", "predicate": "note", "object": None, "value": "check fee",
             "happens_at": None, "ref": 2},
        ],
        "links": [],
        "bank_lines": [
            {"date": "2026-11-25", "amount": -10.0, "currency": "EUR", "label": "BANK FEE", "ref": 3},
            {"date": "2026-11-25", "amount": -10.0, "currency": "EUR", "label": "BANK FEE", "ref": 4},
            {"date": "2026-11-26", "amount": 500.0, "currency": "EUR", "label": "VIR CLIENT", "ref": 5},
        ],
    }
    return extracted(conn, statement)


def test_stable_keys_survive_resolve_document_and_resolve_all(conn):
    save_me(conn, ME)
    inv_doc = extracted(conn, invoice_answer({"name": "Lumen Studio SAS"}, {"name": "Atelier Exemple SARL"}))
    stmt_doc = _statement_doc(conn)
    resolve_document(conn, inv_doc)
    resolve_document(conn, stmt_doc)

    def snapshot():
        recs = [(r["document_id"], r["type"], r["stable_key"])
                for r in conn.execute("select document_id, type, stable_key from records order by document_id, id")]
        facts = [(r["document_id"], r["predicate"], r["stable_key"])
                 for r in conn.execute("select r.document_id, f.predicate, f.stable_key from facts f "
                                       "join records r on r.id = f.record_id order by r.document_id, f.id")]
        return recs, facts

    first_recs, first_facts = snapshot()
    assert all(k is not None for _, _, k in first_recs)
    assert all(k is not None for _, _, k in first_facts)
    # Duplicate bank lines and duplicate facts on the same document get distinct :0 and :1 keys.
    bank_keys = [k for d, t, k in first_recs if d == stmt_doc and t == "bank_line"]
    assert len(bank_keys) == 3 and len(set(bank_keys)) == 3
    assert bank_keys[0].endswith(":0") and bank_keys[1].endswith(":1")
    stmt_fact_keys = [k for d, _, k in first_facts if d == stmt_doc]
    assert len(stmt_fact_keys) == 2 and len(set(stmt_fact_keys)) == 2
    assert stmt_fact_keys[0].endswith(":0") and stmt_fact_keys[1].endswith(":1")

    inv_sha = conn.execute("select sha256 from documents where id = %s", [inv_doc]).fetchone()["sha256"]
    assert [k for d, _, k in first_recs if d == inv_doc] == [record_key(inv_sha)]
    assert stated_fact_key(42) == "corr:42"

    # Re-resolving one document and rebuilding all keep the exact same stable keys despite new row IDs.
    old_rec_ids = [r["id"] for r in conn.execute("select id from records order by id")]
    resolve_document(conn, stmt_doc)
    assert snapshot() == (first_recs, first_facts)
    resolve_all(conn)
    new_rec_ids = [r["id"] for r in conn.execute("select id from records order by id")]
    assert new_rec_ids != old_rec_ids
    assert snapshot() == (first_recs, first_facts)


def test_backfill_stable_keys_fills_null_keys_without_renumbering(conn):
    save_me(conn, ME)
    inv_doc = extracted(conn, invoice_answer({"name": "Lumen Studio SAS"}, {"name": "Atelier Exemple SARL"}))
    stmt_doc = _statement_doc(conn)
    resolve_all(conn)

    expected_recs = {r["id"]: r["stable_key"] for r in conn.execute("select id, stable_key from records")}
    expected_facts = {r["id"]: r["stable_key"] for r in conn.execute("select id, stable_key from facts")}

    conn.execute("update records set stable_key = null")
    conn.execute("update facts set stable_key = null")

    updated = backfill_stable_keys(conn)
    assert updated == len(expected_recs) + len(expected_facts)
    assert {r["id"]: r["stable_key"] for r in conn.execute("select id, stable_key from records")} == expected_recs
    assert {r["id"]: r["stable_key"] for r in conn.execute("select id, stable_key from facts")} == expected_facts
    # Second call is a no-op.
    assert backfill_stable_keys(conn) == 0


def test_entity_selector_resolves_by_hard_id_then_name_and_flags_ambiguity(conn):
    a = conn.execute(
        "insert into entities (kind, name, aliases, identifiers) values "
        "('company', 'Lumen Studio SAS', '{LUMEN}', '{\"siren\": \"123456789\"}') returning *"
    ).fetchone()
    sel_a = entity_selector(a)
    assert sel_a["match_keys"] == ["siren:123456789"] and sel_a["names"] == ["lumen", "lumen studio"]

    # Hard id survives a complete rename.
    conn.execute("update entities set name = 'Renamed Corp', aliases = '{}' where id = %s", [a["id"]])
    found, err = resolve_entity_selector(conn, sel_a)
    assert err is None and found["id"] == a["id"]

    # Normalized name matches when there are no hard ids, respecting is_me and kind.
    p = conn.execute("insert into entities (kind, name) values ('person', 'Jason Martin') returning *").fetchone()
    sel_p = entity_selector(p)
    found, err = resolve_entity_selector(conn, sel_p)
    assert err is None and found["id"] == p["id"]

    # A company with the same name doesn't steal a person match while the person exists.
    conn.execute("insert into entities (kind, name) values ('company', 'Jason Martin')")
    found, err = resolve_entity_selector(conn, sel_p)
    assert err is None and found["id"] == p["id"]

    # Cross-kind fallback works when the person was merged into a company (keeping the name as an alias).
    conn.execute("delete from entities where id = %s", [p["id"]])
    found, err = resolve_entity_selector(conn, sel_p)
    assert err is None and found["kind"] == "company"

    # Missing entity returns target_missing.
    missing_sel = {"kind": "company", "is_me": False, "match_keys": [], "names": ["ghost corp"], "display_name": "Ghost"}
    assert resolve_entity_selector(conn, missing_sel) == (None, "target_missing")

    # Ambiguous entity returns target_ambiguous.
    conn.execute("insert into entities (kind, name) values ('person', 'Alex Dupuis')")
    conn.execute("insert into entities (kind, name) values ('person', 'Alex Dupuis')")
    ambig_sel = {"kind": "person", "is_me": False, "match_keys": [], "names": ["alex dupuis"], "display_name": "Alex Dupuis"}
    assert resolve_entity_selector(conn, ambig_sel) == (None, "target_ambiguous")

    # is_me boundary is never crossed.
    me = conn.execute("insert into entities (kind, name, is_me) values ('company', 'My Co', true) returning *").fetchone()
    non_me_sel = {**entity_selector(me), "is_me": False}
    assert resolve_entity_selector(conn, non_me_sel) == (None, "target_missing")


def test_current_facts_breaks_same_timestamp_ties_by_latest_id(conn):
    ent = conn.execute("insert into entities (kind, name) values ('company', 'Acme') returning id").fetchone()["id"]
    ts = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    conn.execute("insert into facts (subject, predicate, value, stated_at) values (%s, 'status', 'old', %s)", [ent, ts])
    conn.execute("insert into facts (subject, predicate, value, stated_at) values (%s, 'status', 'new', %s)", [ent, ts])
    assert conn.execute("select value from current_facts where subject = %s", [ent]).fetchone() == {"value": "new"}


def test_bank_line_and_fact_keys_normalize_formatting():
    k1 = bank_line_key("abc", {"date": "2026-11-25", "amount": -10, "currency": "eur", "label": "VIR   SEPA"}, 0)
    k2 = bank_line_key("abc", {"date": "2026-11-25T00:00:00+00:00", "amount": -10.00, "currency": "EUR", "label": "VIR SEPA"}, 0)
    assert k1 == k2 and k1.startswith("doc:abc:bank:") and k1.endswith(":0")
    f1 = fact_key("abc", {"subject": "Lumen Studio SAS", "predicate": " Payment_Due ", "object": None, "value": "due  now",
                          "happens_at": "2026-12-15"}, 0)
    f2 = fact_key("abc", {"subject": "lumen studio", "predicate": "payment_due", "object": "", "value": "due now",
                          "happens_at": "2026-12-15T00:00:00Z"}, 0)
    assert f1 == f2 and f1.startswith("doc:abc:fact:") and f1.endswith(":0")
    t1 = fact_key("abc", {"subject": "Lumen Studio SAS", "predicate": "payment_due", "object": None,
                          "title": "Invoice  F-1 due", "description": "Pay  100 EUR", "happens_at": "2026-12-15"}, 0)
    t2 = fact_key("abc", {"subject": "lumen studio", "predicate": "payment_due", "object": "",
                          "title": "Invoice F-1 due", "description": "Pay 100 EUR", "happens_at": "2026-12-15T00:00:00Z"}, 0)
    t3 = fact_key("abc", {"subject": "lumen studio", "predicate": "payment_due", "object": "",
                          "title": "Different title", "description": "Pay 100 EUR", "happens_at": "2026-12-15"}, 0)
    assert t1 == t2 and t1 != t3 and t1 != f1
