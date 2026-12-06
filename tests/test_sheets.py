from datetime import datetime
from pathlib import Path

import openpyxl

from classeur.readers.sheets import format_cell, read_csv, read_xls, read_xlsx, rows_to_elements
from tests.helpers import write


def test_format_cell():
    assert format_cell(1250.0) == "1250"
    assert format_cell(0.1 + 0.2) == "0.3"
    assert format_cell(1234567.891) == "1234567.891"
    assert format_cell(datetime(2026, 10, 3)) == "2026-10-03"
    assert format_cell(datetime(2026, 10, 3, 14, 2)) == "2026-10-03T14:02:00"
    assert (format_cell(True), format_cell(None), format_cell(" Acme ")) == ("true", "", "Acme")


def test_xlsx_rows_with_headers_and_formulas(tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Q3"
    ws.append(["Client", "Amount"])
    ws.append(["Acme", 1000])
    ws.append([])
    ws.append(["Total", "=SUM(B2:B2)"])
    wb.save(tmp_path / "s.xlsx")
    assert [(e.kind, e.text, e.locator) for e in read_xlsx(tmp_path / "s.xlsx").elements] == [
        ("header", "Client | Amount", {"sheet": "Q3", "row": 1}),
        ("row", "Client: Acme | Amount: 1000", {"sheet": "Q3", "row": 2}),
        ("row", "Client: Total | Amount: (=SUM(B2:B2))", {"sheet": "Q3", "row": 4})]


def test_french_bank_csv_cp1252_semicolons(tmp_path):
    p = write(tmp_path, "releve.csv", "Date;Libellé;Montant\n03/10/2026;VIR SEPA ACME SA;-1 234,56\n".encode("cp1252"))
    r = read_csv(p)
    assert r.elements[1].text == "Date: 03/10/2026 | Libellé: VIR SEPA ACME SA | Montant: -1 234,56"
    assert r.elements[1].locator == {"row": 2}


def test_rows_without_header_and_missing_header_cells():
    els = rows_to_elements([[1, 2], ["x", None, "z"]], None)
    assert [e.text for e in els] == ["1 | 2", "x | z"]
    els = rows_to_elements([["A", None], ["x", "y"]], "S")
    assert els[1].text == "A: x | col2: y"


def test_bank_csv_without_header(tmp_path):
    p = write(tmp_path, "r.csv", "03/10/2026;VIR SEPA ACME SA;-1 234,56\n04/10/2026;CB CARREFOUR;-19,99\n".encode("cp1252"))
    assert [(e.kind, e.text) for e in read_csv(p).elements] == [
        ("row", "03/10/2026 | VIR SEPA ACME SA | -1 234,56"), ("row", "04/10/2026 | CB CARREFOUR | -19,99")]


def test_bank_csv_with_an_account_line_above_the_header(tmp_path):
    p = write(tmp_path, "sg.csv",
              '="0123456789";\nDate;Libellé;Montant;Devise\n03/10/2026;VIR SEPA ACME SA;-1234,56;EUR\n'.encode("cp1252"))
    assert [(e.kind, e.text) for e in read_csv(p).elements] == [
        ("row", '="0123456789"'),
        ("header", "Date | Libellé | Montant | Devise"),
        ("row", "Date: 03/10/2026 | Libellé: VIR SEPA ACME SA | Montant: -1234,56 | Devise: EUR")]


def test_title_row_above_the_header_is_not_the_header():
    els = rows_to_elements([["Relevé de compte"], ["Date", "Montant"], ["2026-10-03", 12.5], ["2026-10-04", 3]], "S")
    assert [(e.kind, e.text) for e in els] == [
        ("row", "Relevé de compte"), ("header", "Date | Montant"),
        ("row", "Date: 2026-10-03 | Montant: 12.5"), ("row", "Date: 2026-10-04 | Montant: 3")]


def test_xlsx_multi_table_sheet_switches_header_per_table(tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Dept_Schedules"
    ws.append(["Table 1: Rooms"])
    ws.append(["Segment", "Room Nights", "ADR"])
    ws.append(["Transient", 1000, 250])
    ws.append([])
    ws.append(["Table 2: F&B Outlets"])
    ws.append(["Outlet", "Covers", "Avg Check", "Profit"])
    ws.append(["Harbor Grill", 68400, 48.5, 1128916])
    wb.save(tmp_path / "multi.xlsx")

    els = read_xlsx(tmp_path / "multi.xlsx").elements
    by_row = {e.locator["row"]: (e.kind, e.text) for e in els}
    assert by_row[2] == ("header", "Segment | Room Nights | ADR")
    assert by_row[3] == ("row", "Segment: Transient | Room Nights: 1000 | ADR: 250")
    assert by_row[6] == ("header", "Outlet | Covers | Avg Check | Profit")
    assert by_row[7] == ("row", "Outlet: Harbor Grill | Covers: 68400 | Avg Check: 48.5 | Profit: 1128916")


def test_xlsx_merged_two_row_headers_disambiguate_repeated_columns_and_fill_blank_label(tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Portfolio"
    ws["A1"] = "PORTFOLIO SUMMARY"
    ws.merge_cells("A1:E1")
    ws["A2"] = "Property"
    ws["B2"] = "2025 Actual"
    ws.merge_cells("B2:C2")
    ws["D2"] = "2025 Budget"
    ws.merge_cells("D2:E2")
    # Row 3 has blank A3 under A2="Property", plus repeated Revenue/NOI under Actual & Budget
    ws.cell(3, 2, "Revenue")
    ws.cell(3, 3, "NOI")
    ws.cell(3, 4, "Revenue")
    ws.cell(3, 5, "NOI")
    ws.append(["Desert Palms", 16420000, 2210000, 18200000, 3150000])
    wb.save(tmp_path / "merged.xlsx")

    els = read_xlsx(tmp_path / "merged.xlsx").elements
    by_row = {e.locator["row"]: (e.kind, e.text) for e in els}
    assert by_row[1] == ("row", "PORTFOLIO SUMMARY")
    assert 2 not in by_row  # group header row merged into row 3 header
    assert by_row[3] == ("header", "Property | 2025 Actual - Revenue | 2025 Actual - NOI | 2025 Budget - Revenue | 2025 Budget - NOI")
    assert by_row[4] == (
        "row",
        "Property: Desert Palms | 2025 Actual - Revenue: 16420000 | 2025 Actual - NOI: 2210000"
        " | 2025 Budget - Revenue: 18200000 | 2025 Budget - NOI: 3150000",
    )


def test_xls_values_dates_and_merged_headers():
    # Excel 97-2003 (made with xlwt): the same tables as the .xlsx reader gives, without formulas.
    els = read_xls(Path(__file__).parent / "fixtures" / "portfolio.xls").elements
    by_row = {(e.locator["sheet"], e.locator["row"]): (e.kind, e.text) for e in els}
    assert by_row[("Portfolio", 1)] == ("row", "PORTFOLIO SUMMARY")
    assert ("Portfolio", 2) not in by_row  # the merged group header joins the row below it
    assert by_row[("Portfolio", 3)] == (
        "header", "Property | 2025 Actual - Revenue | 2025 Actual - NOI | 2025 Budget - Revenue | 2025 Budget - NOI")
    assert by_row[("Portfolio", 4)] == (
        "row", "Property: Desert Palms | 2025 Actual - Revenue: 16420000 | 2025 Actual - NOI: 2210000.5"
               " | 2025 Budget - Revenue: 18200000 | 2025 Budget - NOI: 3150000")
    assert by_row[("Q3", 2)] == ("row", "Date: 2026-10-03 | Client: Acme | Paid: true")
