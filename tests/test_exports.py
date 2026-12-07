"""Excel files the chat makes (classeur/exports.py): the numbers, the safety of the cells, who may download, the Free
meter, and the files going when their documents, their 30 days or their team go."""
import io
import secrets
import zipfile
from datetime import date

import openpyxl
import pytest
from psycopg.types.json import Jsonb

from classeur import exports
from classeur.payments import match_payments
from classeur.store import add_file, delete_document
from tests.test_agent import StubLLM, ask, reply

SUPPLIER = "Lumen Studio SAS"


def _entity(conn, name: str) -> int:
    return conn.execute("insert into entities (kind, name) values ('company', %s) returning id", [name]).fetchone()["id"]


def _doc(conn, name="x.pdf", status="done") -> int:
    return conn.execute("insert into documents (sha256, filename, status) values (%s, %s, %s) returning id",
                        [secrets.token_hex(8), name, status]).fetchone()["id"]


def _bill(conn, who, gross, when, *, direction="received", type="invoice", number=None, net=None, tax=None,
          currency="EUR", doc=None) -> tuple[int, int]:
    doc = doc or _doc(conn, f"{type}-{number or secrets.token_hex(2)}.pdf")
    rid = conn.execute(
        """insert into records (document_id, type, occurred_at, counterparty, direction, amount_net, amount_tax,
                                amount_gross, currency, fields)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id""",
        [doc, type, when, who, direction, net, tax, gross, currency, Jsonb({"number": number} if number else {})]
    ).fetchone()["id"]
    return rid, doc


def _line(conn, amount, when, label, *, doc=None, currency="EUR") -> int:
    return conn.execute(
        """insert into records (document_id, type, occurred_at, direction, amount_gross, currency, fields)
           values (%s, 'bank_line', %s, %s, %s, %s, %s) returning id""",
        [doc or _doc(conn, "statement.pdf"), when, "received" if amount > 0 else "sent", amount, currency,
         Jsonb({"label": label})]).fetchone()["id"]


def _make(conn, kind="expenses", start="2026-10-01", end="2026-11-30", **kw):
    return exports.make(conn, team_id=1, user_id=None, kind=kind, date_from=start, date_to=end,
                        base_url="https://docs.example.test", **kw)


def _book(card, data_only=True):
    return openpyxl.load_workbook(exports.export_path(card["id"]), data_only=data_only)


def _rows(ws, first=2):
    return [[c.value for c in row] for row in ws.iter_rows(min_row=first) if any(c.value is not None for c in row)]


@pytest.fixture
def books(conn, data_dir):
    """October and November: two bills from Lumen (one paid by a debit), a credit note, a debit with no bill, a bill
    outside the dates and a bill sent (not an expense)."""
    lumen = _entity(conn, SUPPLIER)
    paid, _ = _bill(conn, lumen, 1200, "2026-10-05", number="F-1", net=1000, tax=200)
    _bill(conn, lumen, 300, "2026-11-10", number="F-2", net=250, tax=50)
    _bill(conn, lumen, 60, "2026-11-12", type="credit_note", number="AV-1", net=50, tax=10)
    _bill(conn, lumen, 999, "2026-09-30", number="F-0")
    _bill(conn, _entity(conn, "Client"), 5000, "2026-10-20", direction="sent", number="S-1")
    statement = _doc(conn, "statement-oct.pdf")
    _line(conn, -1200, "2026-10-20", "VIR LUMEN STUDIO F-1", doc=statement)
    _line(conn, -45.5, "2026-10-21", "CARTE RESTAURANT", doc=statement)
    _line(conn, 800, "2026-10-22", "VIR CLIENT", doc=statement)
    match_payments(conn)
    return {"lumen": lumen, "paid": paid, "statement": statement}


def test_the_expense_reconciliation_adds_up_per_currency(conn, books):
    card, text = _make(conn)
    wb = _book(card)
    assert wb.sheetnames == ["Summary", "Expenses", "Bank debits", "Allocations", "Suggested matches", "Checks",
                             "Exceptions", "Sources"]
    expenses = _rows(wb["Expenses"])
    assert [(r[1], r[2], r[7]) for r in expenses] == [("invoice", "F-1", 1200), ("invoice", "F-2", 300),
                                                      ("credit note", "AV-1", -60)]
    assert [(r[8], r[9]) for r in expenses[:2]] == [(1200, 0), (0, 300)]  # paid by 30 Nov, no payment found
    assert wb["Summary"]["A1"].value == "Expense reconciliation"
    summary = {r[0]: r for r in _rows(wb["Summary"], first=6)}
    eur = summary["EUR"]
    assert eur[1:] == [2, 1200, 240, 1500, -60, 1440, 1200, 300, 1245.5, 1200, 45.5]
    assert [r[3] for r in _rows(wb["Checks"])] == ["PASS"] * 4
    kinds = {r[0] for r in _rows(wb["Exceptions"])}
    assert kinds == {"No payment found", "Bank debit with no invoice"}
    assert "EUR: 2 invoices and receipts, gross 1,500.00" in text and "45.50 not matched" in text
    assert card["rows"] == 3 and card["documents"] == 4  # three bills and the statement


def test_paid_counts_only_payments_dated_by_the_end_date(conn, books):
    wb = _book(_make(conn, end="2026-10-15")[0])
    assert [(r[2], r[8], r[9]) for r in _rows(wb["Expenses"])] == [("F-1", 0, 1200)]


def test_the_summary_figures_are_formulas_that_excel_can_recompute(conn, books):
    ws = _book(_make(conn)[0], data_only=False)["Summary"]
    row = next(r for r in ws.iter_rows(min_row=6) if r[0].value == "EUR")
    assert row[4].value.startswith("=SUMIFS(Expenses!$H$2:$H$4,Expenses!$E$2:$E$4,\"EUR\"")


def test_with_no_bank_statement_it_is_an_expense_register(conn, data_dir):
    _bill(conn, _entity(conn, SUPPLIER), 120, "2026-10-05", number="F-9")
    card, text = _make(conn)
    wb = _book(card)
    assert wb["Summary"]["A1"].value == "Expense register" and card["filename"].startswith("Expense register")
    assert "No bank statement" in wb["Summary"]["A5"].value
    assert _rows(wb["Exceptions"]) == []  # no "no payment found" without statements to look in
    assert "could not be checked" in text


def test_a_debit_printed_on_two_statements_counts_once(conn, data_dir):
    first, second = _doc(conn, "oct.pdf"), _doc(conn, "oct-export.csv")
    _line(conn, -99, "2026-10-03", "PRLV EDF", doc=first)
    _line(conn, -99, "2026-10-03", "PRLV EDF", doc=second)
    _bill(conn, _entity(conn, "OVH"), 10, "2026-10-05", number="O-1")
    wb = _book(_make(conn)[0])
    assert [r[3] for r in _rows(wb["Bank debits"])] == [99]
    assert [r[0] for r in _rows(wb["Exceptions"])] == ["Same bank line on two statements, counted once",
                                                       "No payment found", "Bank debit with no invoice"]


def test_document_text_that_looks_like_a_formula_stays_text(conn, data_dir):
    who = _entity(conn, '=HYPERLINK("https://evil.example","click")')
    _bill(conn, who, 10, "2026-10-05", number="+1+1")
    _line(conn, -10, "2026-10-06", "@SUM(1,1)")
    wb = _book(_make(conn)[0], data_only=False)
    row = next(wb["Expenses"].iter_rows(min_row=2))
    assert (row[2].value, row[2].data_type) == ("+1+1", "s")
    assert (row[3].value, row[3].data_type) == ('=HYPERLINK("https://evil.example","click")', "s")
    label = next(wb["Bank debits"].iter_rows(min_row=2))[1]
    assert (label.value, label.data_type) == ("@SUM(1,1)", "s")


def test_the_pnl_nets_tax_and_credit_notes_by_month(conn, data_dir):
    client, lumen = _entity(conn, "Client"), _entity(conn, SUPPLIER)
    _bill(conn, client, 1200, "2026-10-20", direction="sent", net=1000, tax=200)
    _bill(conn, client, 600, "2026-11-02", direction="sent", net=500, tax=100)
    _bill(conn, lumen, 360, "2026-10-05", net=300, tax=60)
    _bill(conn, lumen, 120, "2026-11-12", type="credit_note", net=100, tax=20)
    _bill(conn, lumen, 50, "2026-11-15")  # no tax read: gross used, and said so
    card, text = _make(conn, "pnl")
    wb = _book(card)
    assert wb.sheetnames == ["P&L", "Lines", "Exceptions", "Sources"]
    grid = {r[0]: r[1:] for r in _rows(wb["P&L"], first=7)}
    assert grid["Revenue"] == [1000, 500, 1500]
    assert grid["Expenses"] == [300, -50, 250]   # 300 in October; -100 + 50 in November
    assert grid["Result"] == [700, 550, 1250]
    assert [r[0] for r in _rows(wb["Exceptions"])] == ["No tax split: gross used"]
    assert "EUR: revenue 1,500.00, expenses 250.00, result 1,250.00" in text


def test_the_workbook_speaks_french_when_asked(conn, books, monkeypatch):
    monkeypatch.setenv("XLSX_FOOTER_TEXT", "Fait avec papertight")
    monkeypatch.setenv("XLSX_FOOTER_URL", "https://docs.example.test/?lang=fr")
    card, _ = _make(conn, lang="fr")
    wb = _book(card)
    assert wb.sheetnames[0] == "Résumé" and card["filename"].startswith("Rapprochement des dépenses 2026-10-01 au")
    ws = wb["Résumé"]
    footer = ws.cell(ws.max_row, 1)
    assert footer.value == "Fait avec papertight"
    assert footer.hyperlink.target == "https://docs.example.test/?lang=fr"
    assert ws.cell(ws.max_row - 1, 1).value is None


def test_standard_workbooks_omit_footer_by_default_and_write_it_when_configured(conn, books, monkeypatch):
    monkeypatch.delenv("XLSX_FOOTER_TEXT", raising=False)
    monkeypatch.delenv("XLSX_FOOTER_URL", raising=False)
    for kind, sheet in (("expenses", "Summary"), ("pnl", "P&L")):
        card, _ = _make(conn, kind=kind)
        wb = _book(card, data_only=False)
        ws = wb[sheet]
        assert ws.cell(ws.max_row, 1).hyperlink is None


def test_book_footer_round_trips_when_configured(tmp_path, monkeypatch):
    for lang, label, url in (
        ("en", "Built with papertight", "https://docs.example.test/?utm_source=xlsx"),
        ("fr", "Fait avec papertight", "https://docs.example.test/?lang=fr&utm_source=xlsx"),
    ):
        monkeypatch.setenv("XLSX_FOOTER_TEXT", label)
        monkeypatch.setenv("XLSX_FOOTER_URL", url)
        path = tmp_path / f"footer-{lang}.xlsx"
        book = exports.Book(path, "")
        ws = book.sheet("Summary")
        book.footer(ws, 4, exports.words(lang))
        book.close()
        cell = openpyxl.load_workbook(path)["Summary"]["A5"]
        assert cell.value == label
        assert cell.hyperlink.target == url
        assert cell.font.italic and cell.font.underline == "single"


def test_another_team_never_gets_the_file(conn, books, client, client2):
    card, _ = _make(conn)
    got = client.get(f"/api/exports/{card['id']}")
    assert got.status_code == 200 and got.headers["content-type"] == exports.XLSX
    assert got.headers["content-disposition"].startswith("attachment") and got.headers["x-content-type-options"] == "nosniff"
    assert client2.get(f"/api/exports/{card['id']}").status_code == 404
    assert client2.get(f"/api/exports/{card['id']}/documents.zip").status_code == 404
    assert client2.get("/api/exports").json()["files"] == []
    assert [f["id"] for f in client.get("/api/exports").json()["files"]] == [card["id"]]
    assert client.get("/api/exports/not-an-id").status_code == 404


def test_the_documents_zip_numbers_files_as_the_rows(conn, client, data_dir):
    lumen = _entity(conn, SUPPLIER)
    first, _ = add_file(conn, b"%PDF-1 first", "F-1.pdf")
    second, _ = add_file(conn, b"%PDF-1 second", "F/2.pdf")
    _bill(conn, lumen, 10, "2026-10-01", doc=first)
    _bill(conn, lumen, 20, "2026-10-02", doc=second)
    card, _ = _make(conn)
    got = client.get(f"/api/exports/{card['id']}/documents.zip")
    assert got.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(got.content))
    assert z.namelist() == ["001 F-1.pdf", "002 F_2.pdf"] and z.read("002 F_2.pdf") == b"%PDF-1 second"
    assert not list(exports.exports_dir().glob("*.zip.part"))


def test_free_makes_two_files_and_the_same_one_again_is_free(conn, books, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    first, _ = _make(conn)
    again, text = _make(conn)
    assert again["id"] == first["id"] and "did not count" in text
    _make(conn, "pnl")
    with pytest.raises(exports.ExportError, match="2 sample files"):
        _make(conn, end="2026-10-31")
    exports.purge(conn, [first["id"]])  # removing a file never gives a free one back
    with pytest.raises(exports.ExportError):
        _make(conn, end="2026-10-31")


def test_a_new_document_makes_a_new_file(conn, books, monkeypatch):
    first, _ = _make(conn)
    _bill(conn, books["lumen"], 70, "2026-11-20", number="F-3")
    second, _ = _make(conn)
    assert second["id"] != first["id"] and second["rows"] == 4


def test_a_failed_build_gives_its_place_back(conn, books, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    monkeypatch.setitem(exports.BUILDERS, "pnl", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        _make(conn, "pnl")
    assert conn.execute("select status from generated_files").fetchone()["status"] == "failed"
    assert exports.files_left(conn, 1) == 2 and not list(exports.exports_dir().iterdir())


def test_deleting_a_document_removes_the_files_made_from_it(conn, books):
    card, _ = _make(conn)
    delete_document(conn, books["statement"])
    assert exports.get_file(conn, card["id"]) is None and not exports.export_path(card["id"]).exists()
    row = conn.execute("select purged_at, sources from generated_files").fetchone()
    assert row["purged_at"] is not None and row["sources"] == []


def test_files_go_after_thirty_days(conn, admin, books):
    card, _ = _make(conn)
    kept, _ = _make(conn, "pnl")
    admin.execute("update generated_files set expires_at = now() - interval '1 second' where id = %s", [card["id"]])
    assert exports.purge_expired(admin) == 1
    assert not exports.export_path(card["id"]).exists() and exports.export_path(kept["id"]).exists()
    assert conn.execute("select count(*) as n from generated_files").fetchone()["n"] == 2  # still counted


def test_dates_are_checked(conn, data_dir):
    with pytest.raises(exports.ExportError, match="YYYY-MM-DD"):
        _make(conn, start="October")
    with pytest.raises(exports.ExportError, match="comes after"):
        _make(conn, start="2026-12-01")
    with pytest.raises(exports.ExportError, match="at most 60 months"):
        _make(conn, "pnl", start="2020-01-01", end="2026-01-31")


def test_the_chat_tool_sends_a_file_event(conn, books):
    llm = StubLLM([reply(calls=[("make_xlsx", {"report": "expenses", "date_from": "2026-10-01",
                                                "date_to": "2026-11-30"})]), reply("Here it is.")])
    tool = (exports.tool_spec(), lambda args: exports.run_tool(conn, args, team_id=1, user_id=None, lang="en",
                                                                base_url="https://docs.example.test"))
    events = ask(conn, llm, "Excel of my expenses", extra_tools={"make_xlsx": tool})
    assert [e["type"] for e in events] == ["step", "file", "answer"]
    assert events[1]["file"]["filename"] == "Expense reconciliation 2026-10-01 to 2026-11-30.xlsx"
    assert set(events[1]["file"]) == {"id", "kind", "filename", "bytes", "rows", "created_at", "expires_at", "documents"}
    assert "make_xlsx" in [t["function"]["name"] for t in llm.calls[0]["tools"]]


def test_the_model_never_reads_the_files_table(conn):
    assert conn.execute("select count(*) as n from information_schema.tables where table_schema = 'agent_a' "
                        "and table_name = 'generated_files'").fetchone()["n"] == 0


def test_period_helpers():
    assert exports._months(date(2026, 11, 15), date(2027, 1, 2)) == ["2026-11", "2026-12", "2027-01"]


def test_tool_specs_route_reconciliations_to_make_xlsx():
    std = exports.tool_spec()["function"]["description"]
    custom = exports.custom_tool_spec()["function"]["description"]
    assert "ALWAYS prefer this tool over make_custom_xlsx" in std
    assert "report 'reconciliation'" in std
    assert "Suggested matches" in std
    assert "NEVER use this tool for monthly reconciliations" in custom
    assert "Never write ad-hoc keyword or string-matching code" in custom


def test_is_bank_fee_classifies_multilingual_fees_and_ignores_large_or_supplier_debits():
    from decimal import Decimal

    assert exports.is_bank_fee("МЕСЕЧНА ТАКСА РС", Decimal("16.00"))
    assert exports.is_bank_fee("КМР РЕФ. 925739513 ТАКСА ЗА ПРЕВОД", Decimal("0.95"))
    assert exports.is_bank_fee("FRAIS BANCAIRES MENSUELS", Decimal("12.50"))
    assert exports.is_bank_fee("COTISATION CARTE PRO", Decimal("15.00"))
    assert exports.is_bank_fee("Monthly account fee", Decimal("9.00"))
    assert not exports.is_bank_fee("CARTE RESTAURANT", Decimal("45.50"))
    assert not exports.is_bank_fee("PRLV EDF", Decimal("99.00"))
    assert not exports.is_bank_fee("BANK FEE CONSULTING", Decimal("3000.00"))


def test_with_no_public_address_the_document_column_is_its_name(conn, books):
    card, _ = exports.make(conn, team_id=1, user_id=None, kind="expenses", date_from="2026-10-01",
                           date_to="2026-11-30")
    cell = next(_book(card, data_only=False)["Expenses"].iter_rows(min_row=2))[11]
    assert cell.value.endswith(".pdf") and cell.hyperlink is None


def _mine(conn, name: str) -> int:
    return conn.execute("insert into entities (kind, name, is_me) values ('company', %s, true) returning id",
                        [name]).fetchone()["id"]


@pytest.fixture
def two_companies(conn, data_dir):
    """NorthstarTech and Lumiere Studio are both the user's; one bill of each, one of no company, one with no side read."""
    northstar, lumiere = _mine(conn, "NorthstarTech"), _mine(conn, "Lumiere Studio SAS")
    hetzner, windsurf = _entity(conn, "Hetzner"), _entity(conn, "Exafunction")
    _, doc = _bill(conn, hetzner, 120, "2026-10-05", number="H-1", net=100, tax=20)
    conn.execute("update records set own_entity = %s where document_id = %s", [northstar, doc])
    _, doc = _bill(conn, windsurf, 30, "2026-10-09", number="W-1", net=30, tax=0)
    conn.execute("update records set own_entity = %s where document_id = %s", [lumiere, doc])
    _bill(conn, hetzner, 55, "2026-10-12", number="H-2")  # no company read
    _bill(conn, _entity(conn, "CloudHost SAS"), 18, "2026-10-15", number="P-1", direction=None)
    return {"northstar": northstar, "lumiere": lumiere}


def test_a_report_for_one_company_counts_only_its_documents(conn, two_companies):
    card, text = _make(conn, "pnl", company="northstartech")
    wb = _book(card)
    assert card["filename"] == "P&L from invoices NorthstarTech 2026-10-01 to 2026-11-30.xlsx"
    assert wb["P&L"]["A1"].value == "P&L from invoices, NorthstarTech"
    assert [r[5] for r in _rows(wb["Lines"])] == ["Hetzner"] and _rows(wb["Lines"])[0][14] == "NorthstarTech"
    kinds = [(r[0], r[2]) for r in _rows(wb["Exceptions"])]
    assert ("No company read (not counted)", "Hetzner") in kinds
    assert ("Not known if sent or received (not counted)", "CloudHost SAS") in kinds
    assert ("Exafunction" not in {who for _, who in kinds})  # another company's bill: simply not in this report
    assert "NorthstarTech only" in text and "EUR 1 rows, 18.00" in text


def test_without_a_company_every_company_is_counted_and_named(conn, two_companies):
    card, _ = _make(conn, "expenses")
    rows = _rows(_book(card)["Expenses"])
    assert {(r[3], r[12]) for r in rows} == {("Hetzner", "NorthstarTech"), ("Exafunction", "Lumiere Studio SAS"),
                                             ("Hetzner", None)}


def test_an_unknown_company_names_the_users_own(conn, two_companies):
    with pytest.raises(exports.ExportError, match="Who I am lists: NorthstarTech, Lumiere Studio SAS"):
        _make(conn, "pnl", company="Export Solutions")


def test_the_file_speaks_the_language_of_the_question(conn, books):
    result = exports.run_tool(conn, {"report": "pnl", "date_from": "2026-10-01", "date_to": "2026-11-30",
                                     "language": "en"}, team_id=1, user_id=None, lang="fr", base_url="")
    assert result.file["filename"].startswith("P&L from invoices")
    result = exports.run_tool(conn, {"report": "pnl", "date_from": "2026-10-01", "date_to": "2026-11-30"},
                              team_id=1, user_id=None, lang="fr", base_url="")
    assert result.file["filename"].startswith("Compte de résultat")


def test_a_receipt_whose_parts_dont_add_up_counts_what_was_paid(conn, data_dir):
    """A Trip.com receipt: fare 2,324.03 as net, taxes and fees 478.27, seat fees in neither, total 3,045.99."""
    _bill(conn, _entity(conn, "Trip.com"), 3045.99, "2026-10-05", type="receipt", net=2324.03, tax=478.27)
    _bill(conn, _entity(conn, "OVH"), 120, "2026-10-06", net=100, tax=20)
    card, _ = _make(conn, "pnl")
    lines = {r[5]: (r[10], r[11]) for r in _rows(_book(card)["Lines"])}
    assert lines == {"Trip.com": (3045.99, "gross (net + tax don't add up)"), "OVH": (100, "net")}


def test_a_pnl_with_taxes_included(conn, data_dir):
    _bill(conn, _entity(conn, "OVH"), 120, "2026-10-06", net=100, tax=20)
    card, text = _make(conn, "pnl", amounts="gross")
    wb = _book(card)
    assert [(r[10], r[11]) for r in _rows(wb["Lines"])] == [(120, "gross (taxes included)")]
    assert "taxes included" in wb["P&L"]["A5"].value and "taxes included (what was paid)" in text
    with pytest.raises(exports.ExportError, match="amounts"):
        _make(conn, "pnl", amounts="both")


def test_no_file_for_an_empty_list_and_nothing_charged(conn, two_companies, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    _line(conn, -488.85, "2026-10-26", "AIRBNB * HMRA8N5TYM")
    with pytest.raises(exports.ExportError) as no:
        _make(conn, "expenses", start="2026-10-24", end="2026-11-01", company="NorthstarTech")
    said = str(no.value)
    assert "No file made" in said and "for NorthstarTech" in said and "1 payments out" in said
    assert "Nothing was charged" in said
    with pytest.raises(exports.ExportError, match="There are 2 for all"):
        _make(conn, "pnl", start="2026-10-06", end="2026-10-31", company="NorthstarTech")
    assert exports.files_left(conn, 1) == 2 and not list(exports.exports_dir().glob("*.xlsx"))


def _fake_sandbox(monkeypatch, ok=True, **kw):
    from classeur import xlsx_sandbox

    calls = []

    def run(conn, code, **opts):
        calls.append((code, opts))
        if not ok:
            return xlsx_sandbox.RunResult(False, reason=kw.get("reason", "error"), error=kw.get("error", "NameError"),
                                          stdout="hello")
        buf = io.BytesIO()
        wb = openpyxl.Workbook()
        wb.active.title = "Suppliers"
        wb.active["A1"] = "OVH"
        wb.save(buf)
        return xlsx_sandbox.RunResult(True, xlsx=buf.getvalue())

    monkeypatch.setattr(xlsx_sandbox, "enabled", lambda: True)
    monkeypatch.setattr(xlsx_sandbox, "run", run)
    return calls


def test_a_custom_file_is_stored_counted_and_tied_to_every_document(conn, books, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    monkeypatch.setenv("XLSX_FOOTER_TEXT", "Fait avec papertight")
    monkeypatch.setenv("XLSX_FOOTER_URL", "https://docs.example.test/?lang=fr")
    calls = _fake_sandbox(monkeypatch)
    card, text = exports.make_custom(conn, team_id=1, user_id=None, title="Suppliers / 2026", code="ws = 1",
                                     lang="fr")
    assert card["kind"] == "custom" and card["filename"] == "Suppliers - 2026.xlsx"
    assert openpyxl.load_workbook(exports.export_path(card["id"])).sheetnames == ["Suppliers"]
    assert calls[0][1]["trace_title"] == "Comment ce fichier a été fait" and "Custom file ready" in text
    assert calls[0][1]["footer_text"] == "Fait avec papertight"
    assert calls[0][1]["footer_url"] == "https://docs.example.test/?lang=fr"
    assert exports.files_left(conn, 1) == 1
    again, said = exports.make_custom(conn, team_id=1, user_id=None, title="Suppliers / 2026", code="ws = 1",
                                      lang="fr")
    assert again["id"] == card["id"] and "did not count" in said and len(calls) == 1
    delete_document(conn, books["statement"])  # any document it could have read
    assert exports.get_file(conn, card["id"]) is None


def test_a_failed_custom_run_tells_the_model_and_costs_nothing(conn, books, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    _fake_sandbox(monkeypatch, ok=False, error="NameError (code.py, line 2): name 'x' is not defined")
    result = exports.run_custom_tool(conn, {"title": "T", "code": "x"}, team_id=1, user_id=None, lang="en",
                                     base_url="")
    assert result.text.startswith("error: the code did not make a file (error): NameError (code.py, line 2)")
    assert "call make_custom_xlsx again" in result.text and "hello" in result.text
    assert exports.files_left(conn, 1) == 2


def test_custom_files_are_off_unless_the_sandbox_runs(conn, books):
    result = exports.run_custom_tool(conn, {"title": "T", "code": "x"}, team_id=1, user_id=None, lang="en",
                                     base_url="")
    assert "not switched on" in result.text


def test_suggested_matches_for_what_exact_matching_leaves(conn, data_dir):
    """The staging case of 2026-12-02: an Airbnb stay paid in instalments, another with fees on top, a Trip.com
    booking in yuan paid in euros, and a card payment nothing explains."""
    host = _entity(conn, "Thi Kim Thanh")
    conn.execute("update entities set aliases = '{}' where id = %s", [host])
    stay, stay_doc = _bill(conn, host, 3910.80, "2026-09-25", type="receipt")
    conn.execute("update records set fields = fields || %s where id = %s",
                 [Jsonb({"parties": ["Airbnb Payments", "Thi Kim Thanh"]}), stay])
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', %s)",
                 [stay_doc, "Confirmation code HMRA8N5TYM, Koh Pha-ngan, 24 Oct - 1 Nov"])
    second, _ = _bill(conn, _entity(conn, "Lan Nguyen"), 1899.80, "2026-10-28", type="receipt")
    conn.execute("update records set fields = fields || %s where id = %s",
                 [Jsonb({"parties": ["Airbnb Payments", "Lan Nguyen"]}), second])
    _bill(conn, _entity(conn, "Trip.com Travel Singapore"), 1680, "2026-10-17", type="receipt", currency="CNY")
    statement = _doc(conn, "statement-oct.pdf")
    _line(conn, -488.85, "2026-10-26", "POS AIRBNB * HM RA8N5TYM 318-488-4000", doc=statement)
    _line(conn, -1775.39, "2026-10-28", "POS AIRBNB * H MM54J5EDJ 318-488-4000", doc=statement)
    _line(conn, -243.46, "2026-11-02", "ANTTripcom Amsterdam", doc=statement)
    _line(conn, -89.90, "2026-11-03", "CB FNAC", doc=statement)
    card, text = _make(conn, start="2026-10-24", end="2026-11-05")
    wb = _book(card)
    got = {(r[2], r[5]): (r[10], r[11]) for r in _rows(wb["Suggested matches"])}
    assert got[(488.85, "Thi Kim Thanh")] == ("part payment (488.85 of 3,910.80); same code HMRA8N5TYM; name in the "
                                              "bank label", "likely")
    assert got[(1775.39, "Lan Nguyen")] == ("close amount (93%); name in the bank label", "likely")
    assert got[(243.46, "Trip.com Travel Singapore")] == ("other currency; name in the bank label", "possible")
    assert not any(amount == 89.9 for amount, _ in got)
    exceptions = {(r[2], r[5]) for r in _rows(wb["Exceptions"]) if r[0] == "Bank debit with no invoice"}
    assert ("CB FNAC", None) in exceptions and ("ANTTripcom Amsterdam", "see Suggested matches") in exceptions
    assert len(_rows(wb["Suggested matches"])) == 3  # a likely match stands alone
    assert "3 suggested matches to check" in wb["Summary"]["A5"].value
    assert "3 suggested matches (not confirmed" in text and "Thi Kim Thanh 3,910.80 EUR" in text
    assert [r[8] for r in _rows(wb["Expenses"])] == [0]  # the one receipt in these dates: nothing counted as paid


def test_suggestions_across_companies_foreign_cards_and_fees(conn, data_dir):
    """Stays in the owner's name paid on the company card, a label read with Cyrillic letters,
    a USD bill paid in EUR with "25.00 USD" in the label, and a 0.95 transfer fee next to an 18.00 bill."""
    me, company = _mine(conn, "Alex MARTIN"), _mine(conn, "NorthstarTech")
    host = _entity(conn, "Praravatee")
    stay, stay_doc = _bill(conn, host, 3910.80, "2026-09-25", type="receipt")
    conn.execute("update records set own_entity = %s, fields = fields || %s where id = %s",
                 [me, Jsonb({"parties": ["Praravatee", "Airbnb Payments Luxembourg S.A."]}), stay])
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', 'Code HMRA8N5TYM')",
                 [stay_doc])
    vast, _ = _bill(conn, _entity(conn, "Vast.ai Inc."), 25, "2026-11-22", currency="USD")
    pulse, _ = _bill(conn, _entity(conn, "SAS CloudHost"), 18, "2026-09-10")
    conn.execute("update records set own_entity = %s where id = any(%s)", [company, [vast, pulse]])
    statement = _doc(conn, "statement.pdf")
    lines = [_line(conn, -3910.80, "2026-10-01", "ПОС плащане 3910.80 EUR AIRBNB * Н MRA8N5TYM 318", doc=statement),
             _line(conn, -22.95, "2026-11-25", "ПОС плащане 25.00 USD AB12CDEF VAST.AI*", doc=statement),
             _line(conn, -0.95, "2026-09-14", "SAS CLOUDHOST ТАКСА ЗА ПРЕВОД", doc=statement)]
    conn.execute("update records set own_entity = %s where id = any(%s)", [company, lines])
    _bill(conn, _entity(conn, "OVH"), 10, "2026-10-05")  # something to list in these dates
    card, _ = _make(conn, start="2026-09-01", end="2026-11-30")
    got = {r[2]: (r[5], r[10], r[11]) for r in _rows(_book(card)["Suggested matches"])}
    # "Н MRA8N5TYM" (a Cyrillic H) reads back as the receipt's code HMRA8N5TYM.
    assert got[3910.80] == ("Praravatee", "same amount; same code HMRA8N5TYM; name in the bank label; paid from "
                                          "NorthstarTech's account, in Alex MARTIN's name", "likely")
    assert got[22.95] == ("Vast.ai Inc.", "25.00 USD on the bank label; name in the bank label", "likely")
    assert 0.95 not in got


def test_one_bill_paid_in_full_once(conn, data_dir):
    """Three monthly Vast.ai charges and one Vast.ai bill uploaded: only the nearest charge stays likely."""
    _bill(conn, _entity(conn, "Vast.ai Inc."), 25, "2026-11-22", currency="USD")
    statement = _doc(conn, "statement.pdf")
    for day, eur in (("2026-11-18", 22.40), ("2026-11-21", 22.82), ("2026-12-20", 23.10)):
        _line(conn, -eur, day, "POS 25.00 USD VAST.AI*", doc=statement)
    card, _ = _make(conn, start="2026-10-01", end="2026-12-31")
    got = {r[2]: (r[10], r[11]) for r in _rows(_book(card)["Suggested matches"])}
    assert got[22.82] == ("25.00 USD on the bank label; name in the bank label", "likely")
    assert got[23.10][1] == got[22.40][1] == "possible"
    assert got[23.10][0].endswith("another payment fits this invoice better")


# Zips of the user's own documents ("all the invoices of last month").

def _zip(conn, ids, title="Invoices October 2026"):
    return exports.make_zip(conn, team_id=1, user_id=None, title=title, document_ids=ids)


def test_a_zip_holds_the_documents_in_the_order_given(conn, client, client2, data_dir):
    first, _ = add_file(conn, b"%PDF-1 first", "F-1.pdf")
    second, _ = add_file(conn, b"%PDF-1 second", "F/2.pdf")
    card, text = _zip(conn, [second, first, second, 999_999])
    assert card["kind"] == "zip" and card["filename"] == "Invoices October 2026.zip" and card["documents"] == 2
    assert "2 document(s)" in text and "999999" in text
    got = client.get(f"/api/exports/{card['id']}")
    assert got.status_code == 200 and got.headers["content-type"] == exports.ZIP
    z = zipfile.ZipFile(io.BytesIO(got.content))
    assert z.namelist() == ["001 F_2.pdf", "002 F-1.pdf"] and z.read("002 F-1.pdf") == b"%PDF-1 first"
    assert client2.get(f"/api/exports/{card['id']}").status_code == 404


def test_zips_never_use_up_the_free_files(conn, books, data_dir, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "on")
    doc, _ = add_file(conn, b"%PDF-1 z", "z.pdf")
    _zip(conn, [doc])
    _zip(conn, [doc], title="Another")
    assert exports.files_left(conn, 1) == 2
    _make(conn)
    _make(conn, "pnl")
    assert _zip(conn, [doc], title="Third")[0]["kind"] == "zip"  # still made once both Excel files are used


def test_a_zip_needs_real_documents(conn, data_dir):
    with pytest.raises(exports.ExportError, match="document_ids is required"):
        _zip(conn, [])
    with pytest.raises(exports.ExportError, match="None of these ids"):
        _zip(conn, [123_456])
    with pytest.raises(exports.ExportError, match="whole numbers"):
        _zip(conn, ["abc"])
    with pytest.raises(exports.ExportError, match="title is required"):
        _zip(conn, [1], title=" ")


def test_deleting_a_document_removes_the_zip_made_from_it(conn, data_dir):
    doc, _ = add_file(conn, b"%PDF-1 gone", "gone.pdf")
    card, _ = _zip(conn, [doc])
    delete_document(conn, doc)
    assert exports.get_file(conn, card["id"]) is None and not exports.export_path(card["id"]).exists()


def test_the_chat_zip_tool_sends_a_file_event(conn, data_dir):
    doc, _ = add_file(conn, b"%PDF-1 a", "a.pdf")
    llm = StubLLM([reply(calls=[("make_zip", {"title": "Invoices", "document_ids": [doc]})]), reply("Here it is.")])
    tool = (exports.zip_tool_spec(), lambda args: exports.run_zip_tool(conn, args, team_id=1, user_id=None))
    events = ask(conn, llm, "All the invoices of last month", extra_tools={"make_zip": tool})
    assert [e["type"] for e in events] == ["step", "file", "answer"]
    assert events[1]["file"]["kind"] == "zip" and events[1]["file"]["filename"] == "Invoices.zip"
