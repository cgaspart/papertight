import csv
import io
import re
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

import openpyxl
import xlrd

from classeur.readers import Element, ReadResult, decode_text

# Cells that hold a value rather than a column name: amounts ("-1 234,56 €") and dates ("03/10/2026").
_NUMBER = re.compile(r"[-+]?[\d\s.,'  ]+(?:€|EUR|\$|USD|£|%)?", re.IGNORECASE)
_DATE = re.compile(r"\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?")
_MAX_VALUE_LEN = 64
_MAX_XLSX_PARTS = 4096
_MAX_XLSX_EXPANDED_BYTES = 128 << 20
_ALLOWED_ZIP_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)


def check_xlsx_zip(data: bytes) -> None:
    """Bounded streaming decompression pre-check to block ZIP bombs before openpyxl loads an archive."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        parts = zf.infolist()
        if len(parts) > _MAX_XLSX_PARTS:
            raise ValueError("XLSX archive has too many parts")
        total = 0
        for part in parts:
            if part.compress_type not in _ALLOWED_ZIP_METHODS:
                raise ValueError("XLSX archive uses unsupported compression")
            with zf.open(part) as fh:
                while chunk := fh.read(65536):
                    total += len(chunk)
                    if total > _MAX_XLSX_EXPANDED_BYTES:
                        raise ValueError("XLSX archive exceeds expanded size limit")


def format_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(round(value, 10))  # 0.1 + 0.2 → "0.3"
    if isinstance(value, datetime) and value.time() == datetime.min.time():
        return value.date().isoformat()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value).strip()


def _is_value(value) -> bool:
    if not isinstance(value, str):
        return value is not None  # numbers and dates typed by Excel
    text = value.strip()
    if not text:
        return False
    if text.startswith("(="):
        return True
    if len(text) > _MAX_VALUE_LEN:
        return False
    return (any(ch.isdigit() for ch in text) and bool(_NUMBER.fullmatch(text))) or bool(_DATE.fullmatch(text))


def _width(cells: list[str]) -> int:
    return max((i + 1 for i, c in enumerate(cells) if c), default=0)


def _is_header_row(raw_row: list, cells: list[str]) -> bool:
    return any(cells) and not any(_is_value(v) for v, c in zip(raw_row, cells) if c)


def _merge_parent_header(
    prev_idx: int,
    header_idx: int,
    raw_rows: list[list],
    cells_by_row: list[list[str]],
    merged_ranges: list[tuple[int, int, int, int]],
) -> list[str] | None:
    """Combines a group-header row immediately above `header_idx` (e.g. merged '2025 Actual' over 'Revenue | NOI',
    or 'Line Item' above a blank cell) into one composite header list, or returns None when `prev_idx` is just a title."""
    prev_cells, child_cells = cells_by_row[prev_idx], cells_by_row[header_idx]
    if not _is_header_row(raw_rows[prev_idx], prev_cells):
        return None
    width = max(_width(prev_cells), _width(child_cells))
    if width < 2:
        return None
    prev_row_no, child_row_no = prev_idx + 1, header_idx + 1
    parent = [prev_cells[j] if j < len(prev_cells) else "" for j in range(width)]
    child = [child_cells[j] if j < len(child_cells) else "" for j in range(width)]

    has_sub_span = False
    has_vertical_merge = False
    for r1, c1, r2, c2 in merged_ranges:
        if r1 <= prev_row_no <= r2 and c2 > c1:
            span = c2 - c1 + 1
            if span >= width:
                return None  # full-width banner title above the table, never a group header
            val = parent[c1 - 1] if c1 - 1 < width else ""
            if val:
                has_sub_span = True
                for j in range(c1 - 1, min(c2, width)):
                    parent[j] = val
        if r1 <= prev_row_no and r2 >= child_row_no and c1 == c2 and c1 - 1 < width and parent[c1 - 1]:
            has_vertical_merge = True

    fills_blank = any(p and not c for p, c in zip(parent, child))
    multi_prev = sum(1 for c in prev_cells if c) >= 2
    if not (has_sub_span or has_vertical_merge or (multi_prev and fills_blank)):
        return None
    return [f"{p} - {c}" if p and c and p != c else (c or p) for p, c in zip(parent, child)]


def rows_to_elements(
    rows: list[list],
    sheet: str | None,
    *,
    merged_ranges: list[tuple[int, int, int, int]] | None = None,
) -> list[Element]:
    """One element per non-empty row, as `Header: value` pairs when the table has a header row.

    Splits a sheet into blank-separated blocks so multiple stacked tables each get their own header while lone
    trailing/total rows inherit the active header. Merges a two-row group header (such as merged Actual/Budget
    spans or a label cell above a blank sub-header cell) into composite column names.
    """
    def locator(n: int) -> dict:
        return {"sheet": sheet, "row": n} if sheet is not None else {"row": n}

    merges = merged_ranges or []
    cells_by_row = [[format_cell(v) for v in row] for row in rows]
    widths = [_width(cells) for cells in cells_by_row]

    # Group contiguous non-empty rows into blocks separated by blank rows.
    blocks: list[list[int]] = []
    cur: list[int] = []
    for i, w in enumerate(widths):
        if w:
            cur.append(i)
        elif cur:
            blocks.append(cur)
            cur = []
    if cur:
        blocks.append(cur)

    elements: list[Element] = []
    header: list[str] | None = None
    for b_idx, block in enumerate(blocks):
        usual = Counter(widths[i] for i in block).most_common(1)
        first_full = next((i for i in block if usual and widths[i] == usual[0][0]), None)
        header_at = first_full if first_full is not None and _is_header_row(rows[first_full], cells_by_row[first_full]) else None
        # After a blank row, only switch headers when the new block actually introduces a new multi-column table.
        if b_idx > 0 and header is not None:
            if header_at is None or widths[header_at] < 2 or header_at == block[-1]:
                header_at = None

        merged_header: list[str] | None = None
        consumed_parent: int | None = None
        if header_at is not None and header_at > block[0]:
            merged_header = _merge_parent_header(header_at - 1, header_at, rows, cells_by_row, merges)
            if merged_header is not None:
                consumed_parent = header_at - 1

        if header_at is not None and b_idx > 0:
            header = None  # title lines above a new table stay plain rows instead of inheriting the prior table's header

        for i in block:
            if i == consumed_parent:
                continue
            cells = cells_by_row[i]
            if i == header_at:
                header = merged_header if merged_header is not None else cells
                elements.append(Element("header", " | ".join(c for c in header if c), locator=locator(i + 1)))
            elif header:
                text = " | ".join(
                    f"{header[j] if j < len(header) and header[j] else f'col{j + 1}'}: {c}" for j, c in enumerate(cells) if c
                )
                elements.append(Element("row", text, locator=locator(i + 1)))
            else:
                elements.append(Element("row", " | ".join(c for c in cells if c), locator=locator(i + 1)))
    return elements


def read_xlsx(path: Path) -> ReadResult:
    # File objects, not the path: openpyxl checks a path's extension, and stored files are named by hash.
    # Two loads: cached values for what Excel shows, formulas for how they were computed.
    data = path.read_bytes()
    check_xlsx_zip(data)
    values = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    formulas = openpyxl.load_workbook(io.BytesIO(data))
    elements = []
    for ws in values.worksheets:
        rows = []
        for value_row, formula_row in zip(ws.iter_rows(values_only=True), formulas[ws.title].iter_rows()):
            row = []
            for value, cell in zip(value_row, formula_row):
                if cell.data_type == "f":
                    body = str(getattr(cell.value, "text", cell.value)).removeprefix("=")  # array formulas have .text
                    value = f"{format_cell(value)} (={body})".strip()
                row.append(value)
            rows.append(row)
        merges = [(r.min_row, r.min_col, r.max_row, r.max_col) for r in ws.merged_cells.ranges]
        elements += rows_to_elements(rows, ws.title, merged_ranges=merges)
    return ReadResult(method="openpyxl", elements=elements)


def _xls_value(cell, datemode: int):
    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return None
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate_as_datetime(cell.value, datemode)
        except xlrd.xldate.XLDateError:
            return cell.value
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return xlrd.error_text_from_code.get(cell.value, "#ERROR")
    return cell.value


def read_xls(path: Path) -> ReadResult:
    """Excel 97-2003. xlrd gives the values Excel saved, not the formulas behind them."""
    book = xlrd.open_workbook(file_contents=path.read_bytes(), formatting_info=True)  # formatting: the merged cells
    elements = []
    for sheet in book.sheets():
        rows = [[_xls_value(cell, book.datemode) for cell in sheet.row(r)] for r in range(sheet.nrows)]
        # xlrd counts from 0 with the end left out; openpyxl's ranges (what rows_to_elements takes) from 1 inclusive.
        merges = [(r1 + 1, c1 + 1, r2, c2) for r1, r2, c1, c2 in sheet.merged_cells]
        elements += rows_to_elements(rows, sheet.name, merged_ranges=merges)
    return ReadResult(method="xlrd", elements=elements)


def _delimiter(sample: str) -> str:
    sniffer = csv.Sniffer()
    sniffer.preferred = [";", "\t", "|", ","]  # French exports use ';' and write decimals with ','
    try:
        return sniffer.sniff(sample, delimiters=";,\t|").delimiter
    except csv.Error:
        return ";" if sample.count(";") > sample.count(",") else ","


def read_csv(path: Path) -> ReadResult:
    text = decode_text(path.read_bytes())
    rows = list(csv.reader(io.StringIO(text), delimiter=_delimiter(text[:4096])))
    return ReadResult(method="csv", elements=rows_to_elements(rows, None))
