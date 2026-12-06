from datetime import date

import psycopg
import pytest


def test_the_spec_example_fits_and_the_latest_callback_is_current(conn, doc):
    jason = conn.execute("insert into entities (kind, name, identifiers) values ('person', 'Jason Martin', "
                         "'{\"phones\": [\"+33612345678\"]}') returning id").fetchone()["id"]
    lumen = conn.execute("insert into entities (kind, name) values ('company', 'Lumen Studio') returning id").fetchone()["id"]
    call = conn.execute("insert into records (document_id, type, occurred_at, counterparty, fields) values "
                        "(%s, 'call', '2026-11-18 14:02+01', %s, '{\"duration_s\": 754}') returning id",
                        [doc, lumen]).fetchone()["id"]
    for happens, stated in (("2026-11-24 11:00+01", "2026-11-18"), ("2026-11-26", "2026-11-20")):
        conn.execute("insert into facts (subject, predicate, happens_at, stated_at, record_id) "
                     "values (%s, 'callback', %s, %s, %s)", [jason, happens, stated, call])
    conn.execute("insert into links (type, from_entity, to_entity, record_id) values ('works_at', %s, %s, %s)",
                 [jason, lumen, call])
    rows = conn.execute("select happens_at::date as d from current_facts where subject = %s", [jason]).fetchall()
    assert rows == [{"d": date(2026, 11, 26)}]


def test_a_link_has_exactly_one_side_each(conn, doc):
    e = conn.execute("insert into entities (kind, name) values ('company', 'A') returning id").fetchone()["id"]
    r = conn.execute("insert into records (document_id, type) values (%s, 'x') returning id", [doc]).fetchone()["id"]
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("insert into links (type, from_entity, from_record, to_entity) values ('t', %s, %s, %s)", [e, r, e])


def test_deleting_a_document_removes_what_was_read_from_it(conn, doc):
    e = conn.execute("insert into entities (kind, name) values ('company', 'Lumen Studio') returning id").fetchone()["id"]
    r = conn.execute("insert into records (document_id, type, counterparty) values (%s, 'invoice', %s) returning id",
                     [doc, e]).fetchone()["id"]
    conn.execute("insert into facts (subject, predicate, record_id) values (%s, 'payment_due', %s)", [e, r])
    conn.execute("insert into links (type, from_entity, to_entity, record_id) values ('client_of', %s, %s, %s)",
                 [e, e, r])
    conn.execute("delete from documents where id = %s", [doc])
    counts = conn.execute("select (select count(*) from records) as records, (select count(*) from facts) as facts, "
                          "(select count(*) from links) as links, (select count(*) from entities) as entities").fetchone()
    assert counts == {"records": 0, "facts": 0, "links": 0, "entities": 1}
