"""Income statements in the user's own workbooks (classeur/statements.py) and the P&L across properties built from
them (exports.build_statements). The workbooks below are invented, laid out as hotel planning tools export them."""
import io
from datetime import date, datetime
from decimal import Decimal

import openpyxl
import pytest

from classeur import exports, statements
from classeur.readers.sheets import read_xlsx
from classeur.store import add_file, file_path, insert_elements, set_document

MONTHS = [datetime(2023, m, 1) for m in range(1, 13)]
LINES = [("Rooms Available", 3100), ("Rooms Sold", 2400), ("ADR", 95.5), ("Occupancy%", 0.77),
         ("Rooms Revenue", 229200), ("Food & Beverage Revenue", 61000), ("Total Operating Revenue", 290200),
         ("Rooms Expense", 70000), ("Total Departmental Expenses", 90000), ("Total Departmental Profit", 200200),
         ("Non Op Inc & Exp", None), ("Insurance Expenses", 4000), ("Non Op Inc & Exp", 4000),
         ("Gross Operating Profit", 150000), ("EBITDA", 120000), ("Net Income", 80000)]


def _workbook(hotel: str, scale: float, extra_line: bool = False) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws.append(["Data Cube:", "AIM:Planning", 1])
    ws.append(["Currency:", "Local"])
    ws.append(["Hotel:", hotel])
    ws.append(["Time:", *MONTHS])                                   # a month row that is not the statement's
    ws.append(["Version:", "Actual", "Act+Forecast"])
    ws.append(["For POR Calculation", *[1] * 12])
    ws.append([])
    ws.append([hotel])
    ws.append(["Statement of Income"])
    head = ["", *[m.strftime("%b %Y") for m in MONTHS], "Total", None, None, "Dec 2023 T12", None, None, None, "Rooms",
            None, None, "Actual, Budget, Forecast"]
    ws.append(head)
    ws.append(["", *["Actual"] * 12, None, "%", None, "Act+Forecast", "Variance", None, None])
    lines = LINES + ([("Spa Revenue", 5000)] if extra_line else [])
    for label, base in lines:
        if base is None:
            ws.append([label])
            continue
        values = [round(base * scale * (1 + m / 100), 2) for m in range(12)]
        ws.append([label, *values, sum(values), 0.5, None, sum(values) * 1.1, 12, None, None, label])
    wb.create_sheet("FB_Stats").append(["Breakfast covers", *[100] * 12])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _upload(conn, name: str, data: bytes) -> int:
    doc, _ = add_file(conn, data, name)
    path = file_path(conn.execute("select sha256 from documents where id = %s", [doc]).fetchone()["sha256"])
    insert_elements(conn, doc, read_xlsx(path).elements, "openpyxl")
    set_document(conn, doc, method="openpyxl", status="done")
    return doc


@pytest.fixture
def hotels(conn, data_dir):
    return [_upload(conn, "harbour.xlsx", _workbook("Harbour View Hotel", 1.0)),
            _upload(conn, "hillside.xlsx", _workbook("Hillside Inn", 0.5, extra_line=True))]


def test_month_headers():
    assert statements.month_of("Jan 2023") == date(2023, 1, 1)
    assert statements.month_of("janv. 2024") == date(2024, 1, 1)
    assert statements.month_of(datetime(2023, 5, 1)) == date(2023, 5, 1)
    assert statements.month_of("2023-07") == date(2023, 7, 1)
    assert statements.month_of("Dec 2023 T12") is None and statements.month_of("Total") is None


def test_the_statement_is_found_below_the_planning_rows(conn, hotels):
    found = statements.find_all(conn, file_path)
    st = found[0].statement
    assert (st.sheet, st.property, st.currency, st.header_row) == ("Summary", "Harbour View Hotel", "Local", 9)
    assert [(c.label, c.version) for c in st.columns] == [
        *[(m.strftime("%b %Y"), "Actual") for m in MONTHS], ("Total", ""), ("Dec 2023 T12", "Act+Forecast")]
    labels = [line.label for line in st.lines]
    assert labels[:3] == ["Rooms Available", "Rooms Sold", "ADR"] and "Net Income" in labels
    assert labels.count("Non Op Inc & Exp") == 1 and "Rooms" not in labels  # its empty heading row is no line
    assert {line.label for line in st.lines if line.ratio} == {"ADR", "Occupancy%"}
    rooms = next(line for line in st.lines if line.label == "Rooms Revenue")
    assert rooms.values[1] == Decimal("229200") and st.cell(rooms.row, 1) == "Summary!B16"


def test_the_portfolio_adds_properties_up_from_their_cells(conn, hotels):
    card, text = exports.make(conn, team_id=1, user_id=None, kind="statements", date_from="2023-01-01",
                              date_to="2023-12-31")
    wb = openpyxl.load_workbook(exports.export_path(card["id"]), data_only=True)
    assert wb.sheetnames == ["Portfolio", "Data", "Properties", "Exceptions"]
    pf = wb["Portfolio"]
    rows = {r[0].value: [c.value for c in r[1:]] for r in pf.iter_rows(min_row=7) if r[0].value}
    assert rows["Rooms Revenue"][0] == pytest.approx(229200 + 114600)              # Jan: both hotels
    assert rows["Net Income"][13] == pytest.approx((80000 * 12.66 + 40000 * 12.66) * 1.1)  # T12 column
    assert rows["ADR"][0] == "rate: not added up"
    formulas = openpyxl.load_workbook(exports.export_path(card["id"]))["Portfolio"]
    assert str(formulas.cell(8, 2).value).startswith("=SUMIFS('Data'!$G$2:")
    data = list(wb["Data"].iter_rows(min_row=2, values_only=True))
    assert ("Harbour View Hotel", "Local", "Rooms Revenue", "Jan 2023", "2023-01", "Actual", 229200,
            "harbour.xlsx", "Summary!B16") in data
    exceptions = [r for r in wb["Exceptions"].iter_rows(min_row=2, values_only=True)]
    assert any(r[0] == "Line not in every property" and r[2] == "Spa Revenue" for r in exceptions)
    assert any(r[0] == "Currency to check" for r in exceptions)
    # Without XLSX_FOOTER_TEXT, no external footer link is stamped on self-hosted exports.
    assert pf.cell(pf.max_row, 1).hyperlink is None
    assert card["documents"] == 2 and "2 properties" in text and "Total Operating Revenue" in text


def test_a_shorter_period_keeps_its_months_and_drops_the_year_totals(conn, hotels):
    card, _ = exports.make(conn, team_id=1, user_id=None, kind="statements", date_from="2023-03-01",
                           date_to="2023-04-30")
    head = [c.value for c in openpyxl.load_workbook(exports.export_path(card["id"]))["Portfolio"][7]]
    assert head == ["Local", "Mar 2023\nActual", "Apr 2023\nActual"]


def test_dates_outside_the_workbooks_say_which_months_exist(conn, hotels):
    with pytest.raises(exports.ExportError, match="Jan 2023 to Dec 2023"):
        exports.make(conn, team_id=1, user_id=None, kind="statements", date_from="2026-01-01", date_to="2026-11-30")


def test_workbooks_without_a_statement_are_listed_not_counted(conn, data_dir):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Monthly"
    ws.append(["Date", "Occupancy - This Year", "ADR - This Year"])
    ws.append(["Jan 2023", 0.71, 90])
    out = io.BytesIO()
    wb.save(out)
    _upload(conn, "str.xlsx", out.getvalue())
    with pytest.raises(exports.ExportError, match="No uploaded workbook holds an income statement"):
        exports.make(conn, team_id=1, user_id=None, kind="statements", date_from="2023-01-01", date_to="2023-12-31")
    _upload(conn, "harbour.xlsx", _workbook("Harbour View Hotel", 1.0))
    card, text = exports.make(conn, team_id=1, user_id=None, kind="statements", date_from="2023-01-01",
                              date_to="2023-12-31")
    assert card["documents"] == 1 and "1 workbooks hold no income statement" in text
