"""End-to-end monthly accounting packet regression suite (Phase 4 of the Accountant-Grade Reconciliation spec).

Verifies the Accountant Bar:
- Non-statement receipts never emit ghost bank_line records.
- Unambiguous EUR and USD card invoices auto-reconcile cleanly.
- Routine bank fees are separated from missing supplier invoices.
- Full monthly reconciliation covers Money In, Money Out, Bank statement tie-out, live formulas, print setup,
  and optional workbook footers in EN and FR.
"""
from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl

from classeur import exports
from classeur.identity import save_me
from classeur.resolve import resolve_all
from tests.helpers import ME, extracted, invoice_answer


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class _FakeReconciliationConn:
    """In-memory connection fixture mirroring a realistic November monthly packet (no Postgres needed)."""

    def __init__(self):
        self.sales = [
            {"id": 101, "document_id": 1, "type": "invoice", "direction": "sent",
             "occurred_at": date(2026, 11, 2), "number": "0000000019", "counterparty_id": 10,
             "counterparty": "SAS HORIZON PARTNERS", "amount_net": Decimal("6825.00"), "amount_tax": Decimal("0.00"),
             "amount_gross": Decimal("6825.00"), "currency": "EUR", "filename": "sales-019.pdf", "status": "done",
             "company": "NorthstarTech"},
        ]
        self.expenses = [
            {"id": 201, "document_id": 2, "type": "invoice", "direction": "received",
             "occurred_at": date(2026, 11, 2), "number": "H-1", "counterparty_id": 20,
             "counterparty": "Hetzner Online GmbH", "amount_net": Decimal("61.92"), "amount_tax": Decimal("0.00"),
             "amount_gross": Decimal("61.92"), "currency": "EUR", "filename": "hetzner.pdf", "status": "done",
             "company": "NorthstarTech"},
            {"id": 202, "document_id": 3, "type": "invoice", "direction": "received",
             "occurred_at": date(2026, 11, 1), "number": "T-1", "counterparty_id": 21,
             "counterparty": "Twilio Ireland Limited", "amount_net": Decimal("19.95"), "amount_tax": Decimal("0.00"),
             "amount_gross": Decimal("19.95"), "currency": "USD", "filename": "twilio.pdf", "status": "done",
             "company": "NorthstarTech"},
        ]
        self.bank_lines = [
            {"id": 301, "document_id": 4, "occurred_at": date(2026, 11, 6),
             "label": "0000000019 HORIZON PARTNERS", "amount_gross": Decimal("6825.00"), "currency": "EUR",
             "own_entity": 1, "filename": "statement-nov.pdf"},
            {"id": 302, "document_id": 4, "occurred_at": date(2026, 11, 3),
             "label": "POS 61.92 EUR Hetzner Online GmbH", "amount_gross": Decimal("-61.92"), "currency": "EUR",
             "own_entity": 1, "filename": "statement-nov.pdf"},
            {"id": 303, "document_id": 4, "occurred_at": date(2026, 11, 4),
             "label": "POS 19.95 USD GH78JKLM WWW.TWILIO.COM DUBLIN", "amount_gross": Decimal("-17.85"),
             "currency": "EUR", "own_entity": 1, "filename": "statement-nov.pdf"},
            {"id": 304, "document_id": 4, "occurred_at": date(2026, 11, 2),
             "label": "МЕСЕЧНА ТАКСА РС", "amount_gross": Decimal("-16.00"), "currency": "EUR",
             "own_entity": 1, "filename": "statement-nov.pdf"},
            {"id": 305, "document_id": 4, "occurred_at": date(2026, 11, 2),
             "label": "1000004778 IN HOUSE COMPANY", "amount_gross": Decimal("-147.60"), "currency": "EUR",
             "own_entity": 1, "filename": "statement-nov.pdf"},
        ]
        self.evidence = [
            {"invoice_id": 101, "bank_line_id": 301, "document_id": 4, "confirmation_id": None,
             "label": "0000000019 HORIZON PARTNERS", "occurred_at": date(2026, 11, 6),
             "bank_amount": Decimal("6825.00"), "bank_currency": "EUR", "bank_allocated": Decimal("6825.00"),
             "invoice_amount": Decimal("6825.00"), "invoice_currency": "EUR"},
            {"invoice_id": 201, "bank_line_id": 302, "document_id": 4, "confirmation_id": None,
             "label": "POS 61.92 EUR Hetzner Online GmbH", "occurred_at": date(2026, 11, 3),
             "bank_amount": Decimal("-61.92"), "bank_currency": "EUR", "bank_allocated": Decimal("61.92"),
             "invoice_amount": Decimal("61.92"), "invoice_currency": "EUR"},
            {"invoice_id": 202, "bank_line_id": 303, "document_id": 4, "confirmation_id": None,
             "label": "POS 19.95 USD GH78JKLM WWW.TWILIO.COM DUBLIN", "occurred_at": date(2026, 11, 4),
             "bank_amount": Decimal("-17.85"), "bank_currency": "EUR", "bank_allocated": Decimal("17.85"),
             "invoice_amount": Decimal("19.95"), "invoice_currency": "USD"},
        ]

    def execute(self, sql, params=None):
        s = " ".join(sql.split()).lower()
        if "count(*) as n from documents where status" in s:
            return _FakeCursor([{"n": 0}])
        if "from records r join documents d on d.id = r.document_id" in s and "bank_line" in s:
            return _FakeCursor(self.bank_lines)
        if "from records r join documents d on d.id = r.document_id" in s:
            if "occurred_at is null" in s or "direction is null" in s or "own_entity is null" in s:
                return _FakeCursor([])
            dirs = (params or {}).get("directions", [])
            if dirs == ["sent"]:
                return _FakeCursor(self.sales)
            if dirs == ["received"]:
                return _FakeCursor(self.expenses)
            return _FakeCursor(self.sales + self.expenses)
        if "from payment_evidence" in s and "not applies" in s:
            return _FakeCursor([])
        if "from payment_evidence" in s:
            return _FakeCursor(self.evidence)
        if "from overlapping_bank_lines" in s:
            return _FakeCursor([])
        if "from entities where is_me" in s:
            return _FakeCursor([{"id": 1, "name": "NorthstarTech"}])
        if "from records r join invoice_payments p" in s:
            return _FakeCursor([])
        if "from payment_confirmations c" in s:
            return _FakeCursor([])
        if "other_net" in s:
            # Simulates two prior-period Oct 30 value-date rows (+92.99 and -0.93 = +92.06) printed on the Nov statement.
            return _FakeCursor([{"document_id": 4, "currency": "EUR", "other_net": Decimal("92.06")}])
        if "opening_balance" in s:
            # 1000.00 + 6825.00 - (61.92 + 17.85 + 16.00 + 147.60) + 92.06 = 7673.69
            return _FakeCursor([{"id": 4, "filename": "statement-nov.pdf", "issues": None,
                                 "opening_balance": "1000.00", "closing_balance": "7673.69"}])
        if "from records r left join entities e on e.id = r.counterparty where r.id = any" in s:
            return _FakeCursor([
                {"id": r["id"], "occurred_at": r["occurred_at"], "number": r["number"], "who": r["counterparty"],
                 "amount_gross": r["amount_gross"], "currency": r["currency"]}
                for r in self.sales + self.expenses
            ])
        if "select id, filename, status from documents where id = any" in s:
            return _FakeCursor([
                {"id": 1, "filename": "sales-019.pdf", "status": "done"},
                {"id": 2, "filename": "hetzner.pdf", "status": "done"},
                {"id": 3, "filename": "twilio.pdf", "status": "done"},
                {"id": 4, "filename": "statement-nov.pdf", "status": "done"},
            ])
        return _FakeCursor([])


def test_reconciliation_workbook_ties_out_in_en_and_fr(tmp_path: Path, monkeypatch):
    conn = _FakeReconciliationConn()
    for lang, sheets, pass_word, fee_status, fx_status, footer_text, footer_url in (
        ("en",
         ["Summary", "Sales", "Expenses", "Bank lines", "Allocations", "Suggested matches", "Checks", "Exceptions", "Sources"],
         "PASS", "Bank fee", "Matched (FX)", "Built with papertight", "https://docs.example.test/?utm_source=xlsx"),
        ("fr",
         ["Résumé", "Ventes", "Dépenses", "Mouvements bancaires", "Rapprochements", "Rapprochements suggérés",
          "Contrôles", "Anomalies", "Sources"],
         "OK", "Frais bancaires", "Rapproché (devise)", "Fait avec papertight",
         "https://docs.example.test/?lang=fr&utm_source=xlsx"),
    ):
        monkeypatch.setenv("XLSX_FOOTER_TEXT", footer_text)
        monkeypatch.setenv("XLSX_FOOTER_URL", footer_url)
        path = tmp_path / f"recon-{lang}.xlsx"
        book = exports.Book(path, "https://docs.example.test")
        built = exports.build_reconciliation(conn, book, exports.words(lang), date(2026, 11, 1), date(2026, 11, 30))
        book.close()

        wb_v = openpyxl.load_workbook(path, data_only=True)
        wb_f = openpyxl.load_workbook(path, data_only=False)
        assert wb_v.sheetnames == sheets

        # Every Check passes.
        checks_ws = wb_v[sheets[6]]
        check_results = [checks_ws.cell(r, 4).value for r in range(2, checks_ws.max_row + 1)]
        assert check_results and all(v == pass_word for v in check_results), (lang, check_results)

        # Bank lines separate FX match, bank fee, and missing invoice cleanly.
        bank_ws = wb_v[sheets[3]]
        statuses = [bank_ws.cell(r, 8).value for r in range(2, bank_ws.max_row + 1)]
        assert fx_status in statuses and fee_status in statuses

        # Summary carries live formulas, print setup, tie-out PASS, and footer link.
        sm_v, sm_f = wb_v[sheets[0]], wb_f[sheets[0]]
        assert sm_f.page_setup.orientation == "landscape"
        formulas = [c.value for r in sm_f.iter_rows() for c in r if isinstance(c.value, str) and c.value.startswith("=")]
        assert len(formulas) >= 30
        footer = sm_f.cell(sm_f.max_row, 1)
        assert footer.value == footer_text and footer.hyperlink.target == footer_url
        assert sm_f.cell(sm_f.max_row - 1, 1).value is None
        assert "bank fees 16.00" in built.text and "missing invoice 147.60" in built.text


def test_generic_label_exact_amount_same_day_surfaces_in_suggested_matches():
    class _GenericConn:
        def __init__(self, invoices):
            self.invoices = invoices

        def execute(self, sql, params=None):
            s = " ".join(sql.split()).lower()
            if "from entities where is_me" in s:
                return _FakeCursor([{"id": 1, "name": "NorthstarTech"}])
            if "from records r join invoice_payments p" in s:
                return _FakeCursor(self.invoices)
            return _FakeCursor([])

    debit = {"id": 1, "document_id": 9, "occurred_at": date(2026, 11, 10),
             "label": "NORTHSTAR TECH DEPOSIT", "amount_gross": Decimal("-200.00"), "currency": "EUR",
             "own_entity": 1, "filename": "stmt.pdf"}
    inv1 = {"id": 10, "document_id": 2, "occurred_at": date(2026, 11, 10), "currency": "EUR",
            "amount_gross": Decimal("200.00"), "own_entity": 1, "counterparty": 50, "fields": {"number": "194765159"},
            "number": "194765159", "name": "SAS PulseHeberg", "aliases": [], "identifiers": {},
            "remaining_amount": Decimal("200.00"), "filename": "pulse.pdf"}
    inv2 = {**inv1, "id": 11, "name": "Other Vendor"}

    # Unique exact-amount same-day bill surfaces as a possible suggestion.
    hits = exports._suggestions(_GenericConn([inv1]), [debit], {}, None, date(2026, 11, 1), date(2026, 11, 30),
                                exports.words("en"))
    assert len(hits) == 1
    assert hits[0]["invoice"]["name"] == "SAS PulseHeberg"
    assert hits[0]["confidence"] == "possible"
    assert "same day" in hits[0]["fits"]

    # Ambiguous (two open bills of 200 EUR): stays silent instead of guessing.
    assert exports._suggestions(_GenericConn([inv1, inv2]), [debit], {}, None, date(2026, 11, 1), date(2026, 11, 30),
                                exports.words("en")) == []

    # Dismissing the suggestion hides it from Excel and Home alike.
    assert exports._suggestions(_GenericConn([inv1]), [debit], {}, None, date(2026, 11, 1), date(2026, 11, 30),
                                exports.words("en"), dismissed={hits[0]["key"]}) == []


def test_company_wins_over_person_own_entity():
    from classeur.resolve import _pick_own

    person = {"id": 1189, "entity_kind": "person", "role": "buyer"}
    company = {"id": 1190, "entity_kind": "company", "role": "buyer"}
    company_other = {"id": 1190, "entity_kind": "company", "role": "other"}

    # Billing block listing "Alex Martin / CEO / NorthstarTech EOOD" resolves to the company.
    assert _pick_own([person, company]) == 1190
    assert _pick_own([company, person]) == 1190
    # Even when extraction puts the company as role "other" alongside the personal buyer, company wins.
    assert _pick_own([person], fallback_companies=[company_other]) == 1190
    # Personal-only receipt without any company on the document stays on the person.
    assert _pick_own([person], fallback_companies=[]) == 1189


def test_bank_line_counterparty_and_confirm_payment_tool_spec():
    from classeur import agent_tools, payments

    inv = {"name": "SAS PulseHeberg", "aliases": [], "fields": {}, "identifiers": {}, "counterparty": 1261}
    assert payments._score(inv, "NORTHSTAR TECH DEPOSIT") == 0.0
    assert payments._score(inv, "NORTHSTAR TECH DEPOSIT", line_counterparty=1261) >= 1.0

    assert "confirm_payment" in agent_tools.CORRECTION_TOOLS
    specs = {t["function"]["name"]: t["function"] for t in agent_tools.tools_for(allow_corrections=True)}
    assert "confirm_payment" in specs
    assert set(specs["confirm_payment"]["parameters"]["required"]) == {"invoice_id", "bank_line_id"}

    assert exports.words("en")["s_note_one"].startswith("1 suggested match ")
    assert exports.words("fr")["s_note_one"].startswith("1 rapprochement suggéré ")
    assert "regenerating" in exports.tool_spec()["function"]["parameters"]["properties"]["company"]["description"]


def test_confirm_payment_proposal_and_home_suggestions_end_to_end(conn):
    from classeur import corrections, payments

    save_me(conn, ME)
    extracted(conn, invoice_answer({"name": "SAS PulseHeberg"}, {"name": "Atelier Exemple SARL"},
                                   number="194765159", net=200, tax=0, gross=200, currency="EUR", when="2026-11-10"))
    extracted(conn, {
        "type": "bank_statement", "occurred_at": "2026-11-30", "summary": "Nov statement.",
        "parties": [], "amounts": None, "fields": {}, "facts": [], "links": [],
        "bank_lines": [{"date": "2026-11-10", "amount": -200.0, "currency": "EUR",
                        "label": "NORTHSTAR TECH DEPOSIT", "ref": None}],
    })
    resolve_all(conn)

    # Home proactively surfaces the exact-amount same-day match before the user opens Excel.
    home_hits = payments.home_suggested_matches(conn, lang="en")
    assert len(home_hits) == 1
    hit = home_hits[0]
    assert hit["counterparty"] == "SAS PulseHeberg"
    assert hit["confirm_amount"] == 200.0

    # Chat confirms it via confirm_payment proposal -> Apply writes payment_confirmations -> Undo clears it.
    card = corrections.propose_confirm_payment(conn, invoice_id=hit["invoice_id"], bank_line_id=hit["bank_line_id"],
                                               evidence="Yes for PulseHeberg")
    assert card["kind"] == "confirm_payment"
    applied = corrections.apply_proposal(conn, card["id"])
    assert applied["status"] == "applied"
    assert payments.home_suggested_matches(conn, lang="en") == []
    status = conn.execute("select payment_status from invoice_payments where invoice_id = %s",
                          [hit["invoice_id"]]).fetchone()["payment_status"]
    assert status == "paid"

    invoice_doc = conn.execute("select document_id from records where id = %s",
                               [hit["invoice_id"]]).fetchone()["document_id"]
    corrections.undo_correction(conn, applied["correction_id"])  # rebuilds the records: the invoice gets a new id
    status_after = conn.execute("select payment_status from invoice_payments where document_id = %s",
                                [invoice_doc]).fetchone()["payment_status"]
    assert status_after == "unmatched"

    # Dismissing the suggestion on Home keeps it hidden.
    payments.dismiss_payment_suggestion(conn, None, hit["key"])
    assert payments.home_suggested_matches(conn, lang="en") == []


def test_monthly_accounting_packet_reconciles_end_to_end(conn, data_dir):
    save_me(conn, ME)
    # 1. Sent client invoice (EUR)
    extracted(conn, invoice_answer({"name": "Atelier Exemple SARL"}, {"name": "Client Alpha SAS"},
                                   number="S-01", net=5000, tax=0, gross=5000, currency="EUR", when="2026-11-02"))
    # 2. Supplier invoice (EUR)
    extracted(conn, invoice_answer({"name": "Hetzner Online GmbH"}, {"name": "Atelier Exemple SARL"},
                                   number="H-01", net=61.92, tax=0, gross=61.92, currency="EUR", when="2026-11-02"))
    # 3. Supplier invoice (USD) paid via EUR card with domain-only descriptor
    extracted(conn, invoice_answer({"name": "Twilio Ireland Limited"}, {"name": "Atelier Exemple SARL"},
                                   number="T-01", net=19.95, tax=0, gross=19.95, currency="USD", when="2026-11-01"))
    # 4. Receipt that mistakenly emitted a bank_line: resolve must ignore the ghost bank_line
    extracted(conn, {**invoice_answer({"name": "Hotel Stay"}, {"name": "Atelier Exemple SARL"},
                                      number="R-01", net=100, tax=20, gross=120, currency="EUR", when="2026-11-10"),
                     "type": "receipt",
                     "bank_lines": [{"date": "2026-11-10", "amount": -120.0, "currency": "EUR",
                                     "label": "VISA 8094 120 EUR", "ref": None}]})
    # 5. Bank statement with opening & closing balances, client credit, EUR debit, USD card debit, and a bank fee
    extracted(conn, {
        "type": "bank_statement", "occurred_at": "2026-11-30", "summary": "November statement.",
        "parties": [], "amounts": None,
        "fields": {"opening_balance": 1000.0, "closing_balance": 5904.23},
        "facts": [], "links": [],
        "bank_lines": [
            {"date": "2026-11-05", "amount": 5000.0, "currency": "EUR", "label": "VIR CLIENT ALPHA S-01", "ref": None},
            {"date": "2026-11-03", "amount": -61.92, "currency": "EUR", "label": "POS 61.92 EUR Hetzner Online GmbH", "ref": None},
            {"date": "2026-11-04", "amount": -17.85, "currency": "EUR",
             "label": "POS 19.95 USD GH78JKLM WWW.TWILIO.COM DUBLIN", "ref": None},
            {"date": "2026-11-02", "amount": -16.0, "currency": "EUR", "label": "МЕСЕЧНА ТАКСА РС", "ref": None},
        ],
    })
    resolve_all(conn)

    # Zero ghost bank lines from the receipt (only the 4 real statement lines exist).
    assert conn.execute("select count(*) as n from records where type = 'bank_line'").fetchone()["n"] == 4

    card, text = exports.make(conn, team_id=1, user_id=None, kind="reconciliation",
                              date_from="2026-11-01", date_to="2026-11-30", base_url="https://docs.example.test")
    wb = openpyxl.load_workbook(exports.export_path(card["id"]), data_only=True)
    assert wb.sheetnames == ["Summary", "Sales", "Expenses", "Bank lines", "Allocations",
                             "Suggested matches", "Checks", "Exceptions", "Sources"]
    checks = [wb["Checks"].cell(r, 4).value for r in range(2, wb["Checks"].max_row + 1)]
    assert checks and all(v == "PASS" for v in checks), checks
    # Twilio USD auto-matched via FX pass, Hetzner EUR matched, Client Alpha matched, bank fee separated.
    assert "Sales EUR: 1 documents, gross 5,000.00, collected 5,000.00, still owed 0.00" in text
    assert "Expenses USD: 1 documents, gross 19.95, paid 19.95, no payment found 0.00" in text
    assert "bank fees 16.00, missing invoice 0.00" in text
