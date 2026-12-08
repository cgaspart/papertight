"""Give a worker a read-only snapshot of one team's data and check the workbook before it can be downloaded."""
from __future__ import annotations

import io
import json
import os
import re
import secrets
import shutil
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree.ElementTree import ParseError

import duckdb
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from psycopg import Connection
from psycopg.pq import TransactionStatus

from classeur import db
from classeur.sandbox_client import EXAMPLES, JOINS, JSON_KEYS, NOTES, SNAPSHOT

JOBS_DIR = Path(os.environ.get("XLSX_JOBS_DIR", "/jobs"))
JOB_LOCK = 4247  # All requests share one inbox, protected by a transaction-scoped lock.
LOCK_WAIT_S = 30  # Bound wait so one slow job cannot pile up database connections indefinitely.
POLL_S = 0.1  # Let the supervisor publish its result without busy waiting.
STARTUP_GRACE_S = 20  # Allow the supervisor time to pick up the job and clean up.
BATCH_ROWS = 1000  # Insert one batch at a time to limit Python's conversion overhead.
MAX_XLSX_BYTES = 20 << 20  # Match the supervisor's maximum artifact size.
MAX_EXPANDED_BYTES = 128 << 20  # A small zip can otherwise make the app parse gigabytes of XML.
MAX_PARTS = 4096  # An ordinary workbook needs only a few parts per sheet or chart.
ALLOWED_FUNCTIONS = frozenset("""
SUM SUMIF SUMIFS SUMPRODUCT AVERAGE AVERAGEIF AVERAGEIFS COUNT COUNTA COUNTBLANK COUNTIF COUNTIFS MIN MAX MINIFS
MAXIFS MEDIAN LARGE SMALL RANK RANK.EQ STDEV STDEV.S VAR ROUND ROUNDUP ROUNDDOWN ABS INT MOD POWER SQRT PRODUCT
CEILING FLOOR IF IFS IFERROR AND OR NOT SWITCH CHOOSE ISBLANK ISNUMBER ISTEXT N VALUE TEXT DATE YEAR MONTH DAY
EOMONTH EDATE DATEDIF NETWORKDAYS LEFT RIGHT MID LEN UPPER LOWER TRIM CONCAT CONCATENATE TEXTJOIN VLOOKUP
HLOOKUP XLOOKUP INDEX MATCH XMATCH SUBTOTAL UNIQUE FILTER SORT SEQUENCE LET
""".split())
DENIED_PREFIXES = ("xl/externallinks/", "xl/querytables/", "xl/activex/", "xl/embeddings/", "customui/",
                   "customxml/", "xl/macrosheets/", "xl/dialogsheets/", "xl/webextensions/", "xl/richdata/",
                   "xl/pivotcache/", "xl/pivottables/")
DENIED_CONTENT_TYPES = ("macroenabled", "vbaproject", "activex", "oleobject", "externallink", "querytable",
                        "webextension", "richvalue", "connections", "macrosheet", "dialogsheet", "datamashup")
ALLOWED_CONTENT_TYPES = frozenset({
    "application/xml",
    "application/vnd.openxmlformats-package.relationships+xml",
    "application/vnd.openxmlformats-package.core-properties+xml",
    "application/vnd.openxmlformats-officedocument.extended-properties+xml",
    "application/vnd.openxmlformats-officedocument.custom-properties+xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.chartsheet+xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedstrings+xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.calcchain+xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.table+xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.comments+xml",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheetmetadata+xml",
    "application/vnd.openxmlformats-officedocument.drawing+xml",
    "application/vnd.openxmlformats-officedocument.drawingml.chart+xml",
    "application/vnd.openxmlformats-officedocument.drawingml.chartshapes+xml",
    "application/vnd.openxmlformats-officedocument.theme+xml",
    "application/vnd.openxmlformats-officedocument.vmldrawing",
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/bmp",
    "image/webp",
})
ALLOWED_REL_PREFIXES = frozenset({
    "http://schemas.openxmlformats.org/officedocument/2006",
    "http://schemas.openxmlformats.org/package/2006",
    "http://purl.oclc.org/ooxml/officedocument",
    "http://purl.oclc.org/ooxml/package",
})
ALLOWED_REL_SUFFIXES = frozenset({
    "officedocument",
    "worksheet",
    "chartsheet",
    "styles",
    "sharedstrings",
    "calcchain",
    "theme",
    "table",
    "comments",
    "vmldrawing",
    "drawing",
    "chart",
    "chartusershapes",
    "image",
    "sheetmetadata",
    "hyperlink",
    "metadata/core-properties",
    "extended-properties",
    "custom-properties",
    "metadata/thumbnail",
})
XML_SUFFIXES = (".xml", ".rels", ".vml")
FORMULA_TAGS = {"f", "formula", "formula1", "formula2", "calculatedColumnFormula", "totalsRowFormula", "definedName"}
FUNCTION = re.compile(r"([A-Z_][A-Z0-9._]*)\s*\(")
_ALLOWED_ZIP_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_UNSAFE_TARGET_SCHEMES = ("http:", "https:", "file:", "ftp:", "smb:", "mailto:", "javascript:", "data:")
HYPERLINK_TYPES = {
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
    "http://purl.oclc.org/ooxml/officeDocument/relationships/hyperlink",
}


@dataclass
class RunResult:
    ok: bool
    xlsx: bytes | None = None
    reason: str | None = None
    error: str | None = None
    stdout: str = ""
    problems: list[str] = field(default_factory=list)
    data_version: int | None = None
    sources: list[int] | None = None


def enabled() -> bool:
    return os.environ.get("XLSX_SANDBOX") == "on"


# Spreadsheet rows, as the readers stored them (classeur/readers/sheets.py: "Header: value | Header: value", or
# "value | value" for a row with no header above it). Only this sandbox gets them: the MCP's run_sql copy has a row cap
# per table, and one workspace of hotel workbooks alone holds over 100,000 rows.
SHEET_READERS = ("openpyxl", "xlrd", "csv")
SHEET_ROWS = {"id": "BIGINT", "document_id": "BIGINT", "sheet": "VARCHAR", "row": "INTEGER", "header": "BOOLEAN",
              "text": "VARCHAR", "cells": "JSON"}
SHEET_NOTE = ("every row of the uploaded spreadsheets (Excel, CSV), one per sheet row: header true for a table's "
              "header row; cells maps each column name to its value as text (a row with no header above it has "
              "col1, col2, ...); a computed cell holds the value Excel saved. id is the element id that [e<id>] cites")
SHEET_JOINS = ("sheet_rows.document_id = documents.id (documents.filename is the workbook); order by document_id, "
               "sheet, row to read a sheet top to bottom",)
SHEET_EXAMPLES = (
    "select row, cells from sheet_rows where document_id = 12 and sheet = 'Summary' order by row limit 40",
    "select k, count(*) as n from (select unnest(json_keys(cells)) as k from sheet_rows where document_id = 12) "
    "group by k order by n desc",
    "select cells->>'Month' as month, try_cast(cells->>'Revenue' as decimal(18, 2)) as revenue from sheet_rows "
    "where document_id = 12 and not header",
)
_LABELLED = re.compile(r"([^:|]+?): (.*)", re.S)
_FORMULA = re.compile(r"\s*\(=.*\)$", re.S)


def sheet_cells(text: str) -> dict[str, str]:
    """{"Revenue": "120000", ...} from a row element's text; col1, col2... when the row had no header above it."""
    parts = text.split(" | ")
    matches = [_LABELLED.fullmatch(part) for part in parts]
    if not all(matches):
        return {f"col{n}": _FORMULA.sub("", part) for n, part in enumerate(parts, 1)}
    return {m[1].strip(): _FORMULA.sub("", m[2]) for m in matches}


def _sheet_rows(conn: Connection, copy, folder: Path) -> int:
    columns = ", ".join(f'"{column}" {kind}' for column, kind in SHEET_ROWS.items())
    copy.execute(f"create table sheet_rows ({columns})")
    # One JSON-lines file loaded in one statement: row-by-row inserts take minutes for a large workbook.
    lines = folder / f".sheet-rows-{secrets.token_hex(8)}.jsonl"
    count = 0
    try:
        with lines.open("w", encoding="utf-8") as out, conn.execute(
                """select id, document_id, locator->>'sheet' as sheet, (locator->>'row')::int as row,
                          kind = 'header' as header, text
                   from elements where method = any(%s) and kind in ('header', 'row')
                   order by document_id, id""", [list(SHEET_READERS)]) as cursor:
            while rows := cursor.fetchmany(BATCH_ROWS):
                for r in rows:
                    out.write(json.dumps(r | {"cells": None if r["header"] else sheet_cells(r["text"])},
                                         ensure_ascii=False) + "\n")
                count += len(rows)
        if count:
            types = ", ".join(f"'{column}': '{kind}'" for column, kind in SHEET_ROWS.items())
            copy.execute(f"insert into sheet_rows select {', '.join(SHEET_ROWS)} "
                         f"from read_json(?, format = 'newline_delimited', columns = {{{types}}})", [str(lines)])
    finally:
        lines.unlink(missing_ok=True)
    return count


def build_snapshot(conn: Connection, path: Path, *, meta: dict | None = None) -> dict[str, int]:
    counts = {}
    start_snapshot = conn.info.transaction_status == TransactionStatus.IDLE
    with conn.transaction(), duckdb.connect(str(path), config={"threads": 1}) as copy:
        if start_snapshot:
            conn.execute("set transaction isolation level repeatable read")
        if meta is not None:
            ver_row = conn.execute("select data_version from teams where id = current_team()").fetchone()
            if ver_row is not None:
                meta["data_version"] = ver_row["data_version"]
            meta["sources"] = [r["id"] for r in conn.execute("select id from documents order by id")]
        for name, (select, types) in SNAPSHOT.items():
            columns = ", ".join(f'"{column}" {kind}' for column, kind in types.items())
            copy.execute(f'create table "{name}" ({columns})')
            params = ", ".join("?" for _ in types)
            count = 0
            with conn.execute(select) as cursor:
                while rows := cursor.fetchmany(BATCH_ROWS):
                    values = [
                        [json.dumps(row[column]) if kind == "JSON" and row[column] is not None else row[column]
                         for column, kind in types.items()]
                        for row in rows
                    ]
                    copy.executemany(f'insert into "{name}" values ({params})', values)
                    count += len(rows)
            counts[name] = count
        counts["sheet_rows"] = _sheet_rows(conn, copy, path.parent)
    return counts


def describe() -> str:
    tables = [
        f"- {name}({', '.join(f'{column} {kind}' for column, kind in types.items())}): {NOTES[name]}"
        for name, (_, types) in SNAPSHOT.items()
    ] + [f"- sheet_rows({', '.join(f'{column} {kind}' for column, kind in SHEET_ROWS.items())}): {SHEET_NOTE}"]
    return "\n".join([
        "The sandbox has a read-only DuckDB copy of this workspace's data.",
        "Tables:", *tables,
        "How they join:", *(f"- {line}" for line in (*JOINS, *SHEET_JOINS)),
        "JSON keys:", *(f"- {line}" for line in JSON_KEYS),
        "DuckDB examples:", *(f"- {query}" for query in (*EXAMPLES, *SHEET_EXAMPLES)),
        "Group amounts by currency. Amounts in DuckDB are exact decimals.",
        "Python helpers:",
        "- con: the read-only DuckDB connection.",
        "- sql(query: str, params: list | None = None) -> list[dict]: fetch rows by column name.",
        "- wb: the XlsxWriter workbook. Add at least one sheet with wb.add_worksheet(name). The sandbox closes wb.",
        "- table(ws, rows: list[dict], row: int = 0, col: int = 0, money: list[str] = ()) -> int: "
        "write typed cells and a bold, frozen, filterable header. Text stays text, money names the columns "
        "formatted as #,##0.00, and the return value is the next free row.",
    ])


def _strip_excel_literals(formula: str) -> tuple[str, bool]:
    """Single-pass Excel formula scanner replacing double-quoted string literals with "" and single-quoted sheet names
    ('Sheet'! with escaped '') in strict left-to-right order so a `"` inside a sheet name can never swallow tokens.
    Returns (stripped_expression, has_external_or_dde)."""
    out: list[str] = []
    i, n = 0, len(formula)
    external = False
    while i < n:
        ch = formula[i]
        if ch == '"':
            i += 1
            while i < n:
                if formula[i] == '"':
                    if i + 1 < n and formula[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append('""')
        elif ch == "'":
            start = i + 1
            i += 1
            closed = False
            while i < n:
                if formula[i] == "'":
                    if i + 1 < n and formula[i + 1] == "'":
                        i += 2
                        continue
                    closed = True
                    end = i
                    i += 1
                    break
                i += 1
            if closed and i < n and formula[i] in ("!", "#"):
                sheet_inner = formula[start:end]
                if ("[" in sheet_inner or "]" in sheet_inner or "|" in sheet_inner
                        or "://" in sheet_inner or "\\\\" in sheet_inner or "#" in sheet_inner
                        or formula[i] == "#"):
                    external = True
                out.append("''")
            else:
                # Unclosed or non-sheet single quote (e.g. DDE cmd|'/C calc'!A0): preserve chars so checks see them.
                out.append("'")
                i = start
        else:
            if ch == "[" or ch == "|":
                external = True
            out.append(ch)
            i += 1
    return "".join(out), external


def _formula_problem(value: str) -> str | None:
    expression, external = _strip_excel_literals(value)
    if external or "[" in expression or "|" in expression or "://" in expression or "\\\\" in expression:
        return "external workbook reference or DDE formula"
    for function in FUNCTION.findall(expression.upper()):
        short = function.removeprefix("_XLFN.").removeprefix("_XLWS.")
        if short not in ALLOWED_FUNCTIONS:
            return f"formula function {short[:80]} is not allowed"
    return None


class _BoundedStream:
    """Caps total decompressed bytes read across an archive even when central-directory file_size lies."""

    def __init__(self, stream, budget: list[int]):
        self._stream = stream
        self._budget = budget

    def read(self, size: int = -1) -> bytes:
        want = size if size and size > 0 else 65536
        chunk = self._stream.read(min(want, max(1, self._budget[0] + 1)))
        self._budget[0] -= len(chunk)
        if self._budget[0] < 0:
            raise ValueError("expanded workbook is too large")
        return chunk


def _xml_problem(file, base_url: str, allowed_urls: frozenset[str] = frozenset()) -> str | None:
    parents = []
    for event, element in ElementTree.iterparse(file, events=("start", "end"), forbid_dtd=True):
        if event == "start":
            parents.append(element)
            continue
        tag = element.tag.rsplit("}", 1)[-1]
        if tag in FORMULA_TAGS:
            formula_text = "".join(element.itertext())
            if formula_text:
                if problem := _formula_problem(formula_text):
                    return problem
        if tag == "cfvo" and element.get("type", "").strip().lower() == "formula":
            if problem := _formula_problem(element.get("val", "")):
                return problem
        if tag in ("calculatedField", "calculatedItem") and element.get("formula"):
            if problem := _formula_problem(element.get("formula", "")):
                return problem
        if tag == "Relationship":
            target = element.get("Target", "").strip()
            target_mode = element.get("TargetMode", "").strip().lower()
            rel_type = element.get("Type", "").strip()
            if "/relationships/" not in rel_type:
                return "unsafe workbook relationship type"
            rel_prefix, rel_suffix = rel_type.lower().split("/relationships/", 1)
            if rel_prefix not in ALLOWED_REL_PREFIXES or rel_suffix not in ALLOWED_REL_SUFFIXES:
                return "unsafe workbook relationship type"
            if target_mode == "external":
                link = (target.startswith("mailto:") or target in allowed_urls
                        or bool(base_url and target.startswith(base_url + "/")))
                if not link or rel_type not in HYPERLINK_TYPES:
                    return "external relationship is not an allowed hyperlink"
            elif target_mode in ("", "internal"):
                low_target = target.lower()
                if ("://" in low_target or "\\" in low_target or "%" in low_target
                        or low_target.startswith(_UNSAFE_TARGET_SCHEMES)):
                    return "internal relationship has an unsafe target"
            else:
                return "relationship has an unknown target mode"
        if tag in ("Default", "Override"):
            content_type = element.get("ContentType", "").partition(";")[0].strip().lower()
            if (any(kind in content_type for kind in DENIED_CONTENT_TYPES)
                    or content_type not in ALLOWED_CONTENT_TYPES):
                return "unsafe workbook content type"
            if content_type.endswith(("+xml", "/xml")):
                name = element.get("PartName", "." + element.get("Extension", ""))
                if not name.lower().endswith(XML_SUFFIXES):
                    return "XML part has an unchecked extension"
        parents.pop()
        if parents:
            parents[-1].remove(element)
        element.clear()
    return None


def _verify_trace_sheet(workbook: zipfile.ZipFile, parts_by_lower: dict[str, zipfile.ZipInfo], budget: list[int],
                        expected_title: str, expected_code: str) -> str | None:
    """Host-side check that the expected trace sheet exists and carries the exact code lines that were executed."""
    want_title = expected_title[:31]
    wb_part = parts_by_lower.get("xl/workbook.xml")
    rels_part = parts_by_lower.get("xl/_rels/workbook.xml.rels")
    if wb_part is None or rels_part is None:
        return "missing trace sheet metadata"
    rel_id = None
    with workbook.open(wb_part) as f:
        root = ElementTree.parse(_BoundedStream(f, budget)).getroot()
        for el in root.iter():
            if el.tag.rsplit("}", 1)[-1] == "sheet" and el.get("name") == want_title:
                for k, v in el.attrib.items():
                    if k == "id" or k.endswith("}id"):
                        rel_id = v
                        break
                if rel_id:
                    break
    if not rel_id:
        return "missing required trace sheet"
    target = None
    with workbook.open(rels_part) as f:
        root = ElementTree.parse(_BoundedStream(f, budget)).getroot()
        for el in root.iter():
            if el.tag.rsplit("}", 1)[-1] == "Relationship" and el.get("Id") == rel_id:
                target = el.get("Target", "").strip()
                break
    if not target:
        return "missing trace sheet target"
    sheet_path = target.lstrip("/") if target.startswith("/") else f"xl/{target.lstrip('./')}"
    sheet_part = parts_by_lower.get(sheet_path.lower())
    if sheet_part is None:
        return "missing trace worksheet part"
    shared: list[str] = []
    ss_part = parts_by_lower.get("xl/sharedstrings.xml")
    if ss_part is not None:
        with workbook.open(ss_part) as f:
            root = ElementTree.parse(_BoundedStream(f, budget)).getroot()
            for el in root:
                if el.tag.rsplit("}", 1)[-1] == "si":
                    shared.append("".join(t.text or "" for t in el.iter() if t.tag.rsplit("}", 1)[-1] == "t"))
    col_a: dict[int, str] = {}
    with workbook.open(sheet_part) as f:
        root = ElementTree.parse(_BoundedStream(f, budget)).getroot()
        for cell in root.iter():
            if cell.tag.rsplit("}", 1)[-1] != "c":
                continue
            ref = cell.get("r", "")
            if not (ref.startswith("A") and ref[1:].isdecimal()):
                continue
            row_num = int(ref[1:])
            ctype = cell.get("t", "")
            if ctype == "s":
                v = next((c.text for c in cell if c.tag.rsplit("}", 1)[-1] == "v"), None)
                if v is not None and v.isdecimal() and int(v) < len(shared):
                    col_a[row_num] = shared[int(v)]
            elif ctype == "inlineStr":
                col_a[row_num] = "".join(t.text or "" for t in cell.iter() if t.tag.rsplit("}", 1)[-1] == "t")
            elif ctype == "str":
                v = next((c.text or "" for c in cell if c.tag.rsplit("}", 1)[-1] == "v"), "")
                col_a[row_num] = v
    code_lines = expected_code.splitlines()
    non_empty = [(i, line) for i, line in enumerate(code_lines) if line != ""]
    if not non_empty:
        return None
    for start_row in (3, 4):
        if all(col_a.get(start_row + i) == line for i, line in non_empty):
            return None
    return "trace sheet does not match executed code"


def validate_xlsx(data: bytes, base_url: str, allowed_urls: tuple[str, ...] = (), *,
                  expected_trace_title: str | None = None, expected_code: str | None = None) -> list[str]:
    if len(data) > MAX_XLSX_BYTES:
        return ["workbook exceeds 20 MB"]
    base_url = base_url.rstrip("/")
    extra = frozenset(url for url in allowed_urls if url)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as workbook:
            parts = workbook.infolist()
            if "xl/workbook.xml" not in workbook.namelist():
                return ["workbook is missing xl/workbook.xml"]
            if len(parts) > MAX_PARTS or sum(part.file_size for part in parts) > MAX_EXPANDED_BYTES:
                return ["expanded workbook is too large"]
            problems = []
            parts_by_lower: dict[str, zipfile.ZipInfo] = {}
            budget = [MAX_EXPANDED_BYTES]
            for part in parts:
                if part.compress_type not in _ALLOWED_ZIP_METHODS:
                    return ["workbook uses an unsupported zip compression method"]
                name = part.filename.lower()
                if (name in parts_by_lower or "\\" in name or "%" in name
                        or any(segment in ("", ".", "..") for segment in name.split("/"))):
                    return ["workbook has an ambiguous part name"]
                parts_by_lower[name] = part
                if (name.startswith(DENIED_PREFIXES) or name == "xl/connections.xml"
                        or name.rsplit("/", 1)[-1] == "vbaproject.bin"):
                    problems.append(f"unsafe workbook part: {part.filename[:120]}")
                elif name.endswith(XML_SUFFIXES):
                    with workbook.open(part) as xml:
                        if problem := _xml_problem(_BoundedStream(xml, budget), base_url, extra):
                            problems.append(f"{part.filename[:120]}: {problem}")
            if "[content_types].xml" not in parts_by_lower:
                problems.append("workbook is missing [Content_Types].xml")
            if not problems and expected_trace_title is not None and expected_code is not None:
                if trace_problem := _verify_trace_sheet(workbook, parts_by_lower, budget,
                                                        expected_trace_title, expected_code):
                    problems.append(trace_problem)
            return problems
    except (zipfile.BadZipFile, ParseError, DefusedXmlException, RuntimeError, ValueError, OSError, zlib.error):
        return ["invalid XLSX zip or XML"]


def run(conn: Connection, code: str, *, timeout_s: int = 45, memory_mb: int = 768,
        trace_title: str = "How this was made", trace_note: str = "", base_url: str = "",
        footer_text: str = "", footer_url: str = "") -> RunResult:
    timeout_s = max(1, min(60, timeout_s))
    with db.connect() as lock, lock.transaction():
        lock_deadline = time.monotonic() + LOCK_WAIT_S
        while not lock.execute("select pg_try_advisory_xact_lock(%s, 0) as ok", [JOB_LOCK]).fetchone()["ok"]:
            if time.monotonic() >= lock_deadline:
                return RunResult(False, reason="busy", error="the Excel sandbox is busy; try again shortly")
            time.sleep(POLL_S)
        job_id = secrets.token_hex(16)
        temp = JOBS_DIR / f".tmp-{job_id}"
        job = JOBS_DIR / job_id
        try:
            temp.mkdir(mode=0o700)
            snap_meta: dict = {}
            build_snapshot(conn, temp / "data.duckdb", meta=snap_meta)
            (temp / "code.py").write_text(code, encoding="utf-8")
            (temp / "job.json").write_text(json.dumps({
                "timeout_s": timeout_s, "memory_mb": memory_mb, "trace_title": trace_title, "trace_note": trace_note,
                "footer_text": footer_text, "footer_url": footer_url,
            }), encoding="utf-8")
            for path in temp.iterdir():
                path.chmod(0o600)
            temp.rename(job)

            result_file = job / "result.json"
            deadline = time.monotonic() + timeout_s + STARTUP_GRACE_S
            while not result_file.exists():
                if time.monotonic() >= deadline:
                    return RunResult(False, reason="unavailable", error="the Excel sandbox did not return a result")
                time.sleep(POLL_S)
            result = json.loads(result_file.read_text(encoding="utf-8"))
            stdout = result["stdout"]
            if not result["ok"]:
                return RunResult(False, reason=result["reason"], error=result["error"], stdout=stdout)
            with (job / "out.xlsx").open("rb") as output:
                data = output.read(MAX_XLSX_BYTES + 1)
            allowed = (footer_url,) if footer_url else ()
            if problems := validate_xlsx(data, base_url, allowed,
                                         expected_trace_title=trace_title, expected_code=code):
                return RunResult(False, reason="unsafe", error="the workbook contains unsafe content",
                                 stdout=stdout, problems=problems)
            return RunResult(True, xlsx=data, stdout=stdout,
                             data_version=snap_meta.get("data_version"), sources=snap_meta.get("sources"))
        except FileNotFoundError:
            return RunResult(False, reason="unavailable", error="the Excel sandbox job or output is missing")
        except (OSError, duckdb.Error, ValueError, KeyError) as exc:
            return RunResult(False, reason="error", error=str(exc))
        finally:
            # Remove the inbox entry before deleting files. A timed-out supervisor may still be publishing its result.
            try:
                job.rename(temp)
            except FileNotFoundError:
                pass
            try:
                shutil.rmtree(temp)
            except FileNotFoundError:
                pass
