"""Income statements inside the user's own workbooks (hotel budgets, management accounts): a column per month, a row
per P&L line, as planning tools export them. Read from the original file, so every number is the cell's own value
and keeps its place (sheet, cell); exports.build_statements puts the properties side by side.

Nothing here guesses a number: a line is a row label with numbers under month columns, nothing else."""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import openpyxl
import xlrd
from xlsxwriter.utility import xl_rowcol_to_cell

# Words that mark a P&L line, to find the statement among a workbook's sheets.
PNL = re.compile(r"revenue|expense|profit|income|ebitda|payroll|total|chiffre d.affaires|charges|résultat|produits",
                 re.I)
# The totals only an income statement has: they pick the statement among a planning workbook's many monthly sheets.
KEY = re.compile(r"gross operating profit|\bgop\b|ebitda|net income|net operating income|\bnoi\b|"
                 r"total (?:operating )?revenue|total departmental|operating profit|résultat net|excédent brut|"
                 r"résultat d.exploitation|total des produits|total des charges", re.I)
# Lines that are rates or ratios: shown per property, never added up across properties.
RATIO = re.compile(r"%|\badr\b|revpar|occupancy|occupation|\bpor\b|average|moyen|per occupied|per available|"
                   r"\brate\b|\bindex\b|\bflow\b|\bmargin\b|\bmarge\b", re.I)
PROPERTY = re.compile(r"^\s*(hotel|hôtel|property|propriété|site|entity|entité|company|société)\s*:?\s*$", re.I)
CURRENCY_LABEL = re.compile(r"^\s*(currency|devise)\s*:?\s*$", re.I)
MONTHS = {m: n for n, names in enumerate((
    ("jan", "january", "janv", "janvier"), ("feb", "february", "févr", "fevr", "février", "fevrier"),
    ("mar", "march", "mars"), ("apr", "april", "avr", "avril"), ("may", "mai"), ("jun", "june", "juin"),
    ("jul", "july", "juil", "juillet"), ("aug", "august", "août", "aout"),
    ("sep", "sept", "september", "septembre"), ("oct", "october", "octobre"),
    ("nov", "november", "novembre"), ("dec", "december", "déc", "décembre", "decembre")), start=1) for m in names}
_MONTH_TEXT = re.compile(r"^\s*([a-zéû]+)\.?[\s-]+(\d{4})\s*$", re.I)
_ISO_MONTH = re.compile(r"^\s*(\d{4})[-/](\d{1,2})\s*$")
_MONTH_YEAR = re.compile(r"^\s*(\d{1,2})[-/](\d{4})\s*$")
SCAN_ROWS = 80        # a statement's head is near the top
MIN_MONTHS = 3        # fewer month columns than this is not a monthly statement
MIN_LINES = 5


def month_of(value) -> date | None:
    """The month a header cell names on its own ("Jan 2023", 2023-01-01, "2023-01"), else None ("Dec 2023 T12")."""
    if isinstance(value, datetime):
        return date(value.year, value.month, 1)
    if isinstance(value, date):
        return date(value.year, value.month, 1)
    if not isinstance(value, str):
        return None
    if m := _MONTH_TEXT.match(value):
        month = MONTHS.get(m[1].lower())
        year = int(m[2])
        return date(year, month, 1) if month and 1 <= year <= 9999 else None
    for pattern, (y, mo) in ((_ISO_MONTH, (1, 2)), (_MONTH_YEAR, (2, 1))):
        if (m := pattern.match(value)) and 1 <= int(m[mo]) <= 12 and 1 <= int(m[y]) <= 9999:
            return date(int(m[y]), int(m[mo]), 1)
    return None


def _number(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        number = Decimal(str(round(value, 6))) if isinstance(value, float) else Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _text(value) -> str:
    if value is None or isinstance(value, (int, float, Decimal, datetime, date)):
        return ""
    return " ".join(str(value).split())


@dataclass
class Column:
    col: int                 # 0-based
    label: str               # as the header says it: "Jan 2023", "Total", "Dec 2023 T12"
    month: date | None       # the month for a monthly column
    version: str             # the line under the header: Actual, Budget, Act+Forecast, Variance (or "")


@dataclass
class Line:
    row: int                 # 0-based
    label: str               # as written; a label met again in the same statement gets " (2)"
    values: dict[int, Decimal] = field(default_factory=dict)  # column -> value
    ratio: bool = False


@dataclass
class Statement:
    sheet: str
    header_row: int
    columns: list[Column]
    lines: list[Line]
    property: str | None = None
    currency: str | None = None

    def cell(self, row: int, col: int) -> str:
        return f"{self.sheet}!{xl_rowcol_to_cell(row, col)}"


def _label_column(grid: list[list], start: int, first_value_col: int) -> int | None:
    counts = [sum(1 for row in grid[start:start + 200] if c < len(row) and _text(row[c]))
              for c in range(first_value_col)]
    return max(range(first_value_col), key=lambda c: counts[c]) if counts and max(counts) else None


def _try_header(grid: list[list], r: int, sheet: str) -> Statement | None:
    head = grid[r]
    months = [(c, m) for c, v in enumerate(head) if (m := month_of(v))]
    if len({m for _, m in months}) < MIN_MONTHS:
        return None
    first = months[0][0]
    under = grid[r + 1] if r + 1 < len(grid) else []
    # The version line: words, not numbers, under the month columns (Actual, Budget, Forecast...).
    has_version = sum(1 for c, _ in months if c < len(under) and _text(under[c])) >= len(months) / 2
    version_row = under if has_version else []
    start = r + 2 if has_version else r + 1
    label_col = _label_column(grid, start, first)
    if label_col is None:
        return None
    last_month = months[-1][0]
    columns = []
    for c in range(first, max(len(head), len(version_row))):
        # Past the months, a column of words is the next block's labels: the statement ends there.
        if c > last_month and sum(1 for row in grid[start:start + 200] if c < len(row) and _text(row[c])) >= MIN_LINES:
            break
        label = head[c] if c < len(head) else None
        version = _text(version_row[c]) if c < len(version_row) else ""
        month = month_of(label)
        text = label.strftime("%b %Y") if isinstance(label, (datetime, date)) else _text(label)
        if not text or version == "%":  # unlabelled helper columns and percentage-of-revenue columns
            continue
        columns.append(Column(c, text, month, version))
    wanted = {col.col for col in columns}
    lines, used_names = [], set()
    seen: dict[str, int] = {}
    for i in range(start, len(grid)):
        row = grid[i]
        label = _text(row[label_col]) if label_col < len(row) else ""
        if not label or label == "0" or month_of(label):
            continue
        values = {c: n for c in wanted if c < len(row) and (n := _number(row[c])) is not None}
        if not values:
            continue
        n = seen.get(label, 0) + 1
        name = label if n == 1 and label.casefold() not in used_names else f"{label} ({max(n, 2)})"
        while name.casefold() in used_names:
            n += 1
            name = f"{label} ({n})"
        seen[label] = n
        used_names.add(name.casefold())
        lines.append(Line(i, name, values, bool(RATIO.search(label))))
    if len(lines) < MIN_LINES:
        return None
    return Statement(sheet, r, columns, lines)


def _about(grid: list[list]) -> tuple[str | None, str | None]:
    """The property and currency a workbook states in its first rows ("Hotel: | Harbour View")."""
    prop = cur = None
    for row in grid[:30]:
        for c, value in enumerate(row[:-1]):
            text = _text(value)
            nxt = next((_text(v) for v in row[c + 1:] if _text(v)), "")
            if PROPERTY.match(text) and nxt and not prop:
                prop = nxt
            elif CURRENCY_LABEL.match(text) and nxt and not cur:
                cur = nxt
    return prop, cur


def read_sheet(grid: list[list], sheet: str) -> Statement | None:
    """The income statement on one sheet: the month header with the most P&L lines under it."""
    best = None
    for r in range(min(SCAN_ROWS, len(grid))):
        found = _try_header(grid, r, sheet)
        if found and (best is None or _score(found) > _score(best)):
            best = found
    if best:
        best.property, best.currency = _about(grid)
    return best


def _score(st: Statement) -> int:
    """P&L lines count most; a version line under the months, and no stray rows before the first P&L line, decide
    between the several month rows a planning sheet stacks above its statement."""
    pnl = [i for i, line in enumerate(st.lines) if PNL.search(line.label)]
    stray = pnl[0] if pnl else len(st.lines)
    keys = len({KEY.search(line.label)[0].lower() for line in st.lines if KEY.search(line.label)})
    return keys * 100 + len(pnl) * 10 + (5 if any(col.version for col in st.columns) else 0) - stray * 3


def _xls_value(cell, datemode):
    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
        return None
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate_as_datetime(cell.value, datemode)
        except xlrd.xldate.XLDateError:
            return None
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    return cell.value


def sheet_grid(path: Path, sheet: str, method: str) -> list[list] | None:
    """One sheet's saved values as rows of cells, or None when the sheet is gone."""
    data = path.read_bytes()
    if method == "xlrd":
        book = xlrd.open_workbook(file_contents=data, on_demand=True)
        if sheet not in book.sheet_names():
            return None
        ws = book.sheet_by_name(sheet)
        return [[_xls_value(ws.cell(r, c), book.datemode) for c in range(ws.ncols)] for r in range(ws.nrows)]
    from classeur.readers.sheets import check_xlsx_zip
    check_xlsx_zip(data)
    book = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    try:
        if sheet not in book.sheetnames:
            return None
        return [list(row) for row in book[sheet].iter_rows(values_only=True)]
    finally:
        book.close()


@dataclass
class Found:
    document_id: int
    filename: str
    statement: Statement | None
    why: str = ""            # when no statement was found


def find_all(conn, file_path, candidates: int = 3) -> list[Found]:
    """Every workbook of the team with its income statement, or why it has none. The stored rows pick the sheets
    worth opening (the ones naming the most key totals); the original file is then read for exact cells."""
    docs = conn.execute(
        """select id, filename, sha256, method from documents
           where method in ('openpyxl', 'xlrd') and status = 'done' order by id""").fetchall()
    if not docs:
        return []
    key = KEY.pattern.replace("\\b", "\\y")  # Postgres writes a word boundary \y
    sheets: dict[int, list[str]] = {}
    for r in conn.execute(
            """select document_id, sheet from (
                 select document_id, locator->>'sheet' as sheet,
                        count(distinct substring(lower(split_part(text, ' | ', 1)) from %s)) as keys
                 from elements where document_id = any(%s) and locator ? 'sheet' group by 1, 2) s
               where keys >= 2 order by document_id, keys desc, sheet""",
            [key, [d["id"] for d in docs]]):
        sheets.setdefault(r["document_id"], []).append(r["sheet"])
    out = []
    for d in docs:
        names = sheets.get(d["id"], [])[:candidates]
        path = file_path(d["sha256"])
        if not names:
            out.append(Found(d["id"], d["filename"], None, "no sheet with an income statement's totals"))
            continue
        if not path.is_file():
            out.append(Found(d["id"], d["filename"], None, "the original file is missing"))
            continue
        best = None
        for name in names:
            try:
                grid = sheet_grid(path, name, d["method"])
            except Exception as e:  # noqa: BLE001  a workbook the reader took but this one can't open again
                out.append(Found(d["id"], d["filename"], None, f"could not be opened again ({type(e).__name__})"))
                best = False
                break
            found = read_sheet(grid, name) if grid else None
            if found and (best is None or _score(found) > _score(best)):
                best = found
        if best is False:
            continue
        out.append(Found(d["id"], d["filename"], best, "" if best else "no month columns with P&L lines under them"))
    return out
