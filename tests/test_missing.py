"""Missing documents: monthly series detection, gaps, dismissals, ended relationships, and selectors."""
from datetime import date

from psycopg.types.json import Jsonb

from classeur.corrections import apply_proposal, propose_state_fact
from classeur.identity import save_me
from classeur.missing import due_months, find_missing, same_series
from classeur.resolve import resolve_all
from tests.helpers import ME, extracted, invoice_answer

US = {"name": "Atelier Exemple SARL"}
US2 = {"name": "Holding Exemple SAS"}
HOSTING = {"name": "Hosting Co GmbH", "identifiers": {"vat": ["DE123456789"]}}
CLIENT = {"name": "Acme SARL", "identifiers": {"siren": ["123456789"]}}
TODAY = date(2026, 11, 29)


def months(*pairs):
    return {date(y, m, 1) for y, m in pairs}


def _statement(*, iban: str | None = None, account: str | None = None,
               period_start: str | None = None, period_end: str | None = None,
               when: str = "2026-02-28") -> dict:
    fields = {}
    if iban is not None:
        fields["iban"] = iban
    if account is not None:
        fields["account"] = account
    if period_start is not None:
        fields["period_start"] = period_start
    if period_end is not None:
        fields["period_end"] = period_end
    return {
        "type": "bank_statement", "occurred_at": when, "summary": "Statement.",
        "parties": [], "amounts": None, "fields": fields, "facts": [], "links": [], "bank_lines": [],
    }


def test_holes_in_a_monthly_series():
    hosting = months((2026, 2), (2026, 3), (2026, 4), (2026, 5), (2026, 8), (2026, 9), (2026, 10))
    assert due_months(hosting, TODAY) == [date(2026, 6, 1), date(2026, 7, 1)]


def test_a_long_hole_in_the_middle_is_asked():
    phone = months((2026, 2), (2026, 3), (2026, 4), (2026, 8), (2026, 9), (2026, 10))
    assert due_months(phone, TODAY) == [date(2026, 5, 1), date(2026, 6, 1), date(2026, 7, 1)]


def test_last_month_is_only_due_from_the_10th():
    seen = months((2026, 7), (2026, 8), (2026, 9))
    assert due_months(seen, date(2026, 11, 9)) == []
    assert due_months(seen, date(2026, 11, 10)) == [date(2026, 10, 1)]


def test_three_quiet_months_end_a_series():
    assert due_months(months(*[(2026, m) for m in range(2, 8)]), TODAY) == []
    assert due_months(months(*[(2026, m) for m in range(2, 9)]), TODAY) == [date(2026, 9, 1), date(2026, 10, 1)]


def test_too_few_or_not_monthly():
    assert due_months(months((2026, 8), (2026, 10)), TODAY) == []
    assert due_months(months((2026, 1), (2026, 4), (2026, 7), (2026, 10)), TODAY) == []


def test_only_the_last_12_months():
    seen = months((2025, 6), (2025, 7), (2025, 8), (2026, 9), (2026, 10))
    assert all(m >= date(2025, 11, 1) for m in due_months(seen, TODAY))


def _seed_hosting(conn):
    save_me(conn, ME)
    for m in (2, 3, 4, 5, 8, 9, 10):
        extracted(conn, invoice_answer(HOSTING, US, gross=61.92, number=f"H-{m}", when=f"2026-{m:02d}-02"),
                  filename=f"h{m}.pdf")
    resolve_all(conn)


def test_supplier_invoices_with_a_hole(conn):
    _seed_hosting(conn)
    [gap] = find_missing(conn, TODAY)
    assert gap["name"] == "Hosting Co GmbH" and gap["months"] == ["2026-06", "2026-07"]
    assert gap["series"]["kind"] == "invoice" and gap["series"]["direction"] == "received"
    assert gap["series"]["own"] is not None and gap["series"]["party"]["display_name"] == "Hosting Co GmbH"


def test_an_ended_relationship_is_not_asked(conn):
    _seed_hosting(conn)
    hosting_id = conn.execute("select id from entities where name = 'Hosting Co GmbH'").fetchone()["id"]
    prop = propose_state_fact(conn, subject_id=hosting_id, predicate="relationship_ended",
                              value="No longer a supplier", evidence="test", happens_at="2026-11-01")
    apply_proposal(conn, prop["id"])
    assert find_missing(conn, TODAY) == []


def test_a_dismissed_month_is_not_asked(conn):
    _seed_hosting(conn)
    [gap] = find_missing(conn, TODAY)
    conn.execute("insert into dismissals (kind, series, month) values ('gap', %s, %s)",
                 [Jsonb(gap["series"]), date(2026, 6, 1)])
    [after] = find_missing(conn, TODAY)
    assert after["name"] == "Hosting Co GmbH" and after["months"] == ["2026-07"]


def test_invoices_sent_to_a_client(conn):
    save_me(conn, ME)
    for m in (2, 3, 4, 6, 7, 8):
        extracted(conn, invoice_answer(US, CLIENT, gross=1200, number=f"C-{m}", when=f"2026-{m:02d}-10"),
                  filename=f"c{m}.pdf")
    resolve_all(conn)
    [gap] = find_missing(conn, TODAY)
    assert gap["name"] == "Acme SARL" and gap["months"] == ["2026-05", "2026-09", "2026-10"]
    assert gap["series"]["kind"] == "invoice" and gap["series"]["direction"] == "sent"


def test_bank_statements_by_account(conn):
    save_me(conn, ME)
    # Multi-month statement covers Feb..Apr, single-month statements cover May, Aug, Sep, Oct -> Jun & Jul missing.
    extracted(conn, _statement(iban="FR7630006000011234567890189",
                               period_start="2026-02-01", period_end="2026-04-30", when="2026-04-30"),
              filename="q1.pdf")
    for m in (5, 8, 9, 10):
        extracted(conn, _statement(iban="FR7630006000011234567890189",
                                   period_start=f"2026-{m:02d}-01", period_end=f"2026-{m:02d}-28",
                                   when=f"2026-{m:02d}-28"),
                  filename=f"s{m}.pdf")
    resolve_all(conn)
    [gap] = find_missing(conn, TODAY)
    assert gap["name"] == "FR7630006000011234567890189"
    assert gap["months"] == ["2026-06", "2026-07"]
    assert gap["series"] == {"kind": "statement", "account": "FR7630006000011234567890189"}


def test_a_statement_without_account_is_left_out(conn):
    save_me(conn, ME)
    for m in (2, 3, 4, 6, 7, 8):
        extracted(conn, _statement(when=f"2026-{m:02d}-28"), filename=f"noacc{m}.pdf")
    resolve_all(conn)
    assert find_missing(conn, TODAY) == []


def test_two_own_companies_are_two_series(conn):
    save_me(conn, ME + [{"kind": "company", "name": US2["name"], "aliases": [],
                         "identifiers": {"siren": "111222333"}}])
    for m in (2, 3, 4, 6, 7, 8, 9, 10):
        extracted(conn, invoice_answer(HOSTING, US, gross=50, number=f"A-{m}", when=f"2026-{m:02d}-02"),
                  filename=f"a{m}.pdf")
    for m in (2, 3, 4, 5, 7, 8, 9, 10):
        extracted(conn, invoice_answer(HOSTING, US2, gross=80, number=f"B-{m}", when=f"2026-{m:02d}-02"),
                  filename=f"b{m}.pdf")
    resolve_all(conn)
    gaps = find_missing(conn, TODAY)
    assert len(gaps) == 2
    by_own = {g["series"]["own"]["display_name"]: g["months"] for g in gaps}
    assert by_own == {US["name"]: ["2026-05"], US2["name"]: ["2026-06"]}
    assert not same_series(conn, gaps[0]["series"], gaps[1]["series"])


def test_a_series_survives_a_new_alias(conn):
    _seed_hosting(conn)
    [gap] = find_missing(conn, TODAY)
    conn.execute("insert into dismissals (kind, series, month) values ('gap', %s, %s)",
                 [Jsonb(gap["series"]), date(2026, 6, 1)])
    # Grow the supplier entity with a new identifier and alias.
    conn.execute(
        """update entities
           set identifiers = identifiers || '{"siren": ["999888777"]}'::jsonb,
               aliases = array_append(aliases, 'Hosting Cloud')
           where name = 'Hosting Co GmbH'"""
    )
    [after] = find_missing(conn, TODAY)
    assert after["name"] == "Hosting Co GmbH" and after["months"] == ["2026-07"]
    assert same_series(conn, gap["series"], after["series"])


def test_null_own_entity_folds_into_the_same_series(conn):
    save_me(conn, ME)
    for m in (2, 3, 4, 5, 8, 9, 10):
        extracted(conn, invoice_answer(HOSTING, US, gross=61.92, number=f"H-{m}", when=f"2026-{m:02d}-02"),
                  filename=f"hm{m}.pdf")
    resolve_all(conn)
    # Older invoices have own_entity null while newer ones have the company id.
    conn.execute("update records set own_entity = null where occurred_at < '2026-06-01'")
    [gap] = find_missing(conn, TODAY)
    assert gap["name"] == "Hosting Co GmbH"
    assert gap["months"] == ["2026-06", "2026-07"]
    assert gap["series"]["own"]["display_name"] == US["name"]


def test_current_month_document_keeps_series_alive_after_three_missing_months():
    # Jan..Jul plus Nov (today = Nov 30): Aug, Sep, Oct are missing, NOT ended.
    seen = {date(2026, m, 1) for m in (1, 2, 3, 4, 5, 6, 7, 11)}
    assert due_months(seen, date(2026, 11, 30)) == [date(2026, 8, 1), date(2026, 9, 1), date(2026, 10, 1)]
