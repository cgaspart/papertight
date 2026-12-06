"""The Excel job protocol, Linux uid isolation, and the workbook checks before download."""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import duckdb
import openpyxl
import pytest
import xlsxwriter

RUNNER = Path("docker/xlsx-sandbox/runner.py").resolve()
SPEND = 'ws = wb.add_worksheet("Spend")\ntable(ws, sql("select * from spend"), money=["amount"])'
BASE_URL = "https://example.test"


@pytest.fixture
def runner():
    spec = importlib.util.spec_from_file_location("xlsx_runner", RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def sandbox_dirs():
    if sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("The Excel supervisor requires Linux and root to switch each job's uid")
    # pytest's tmp_path has root-only ancestors. The job uid needs to traverse /tmp to its own run dir.
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        jobs = Path(tmp) / "jobs"
        jobs.mkdir(mode=0o700)
        yield Path(tmp), jobs


def _job(dirs, number, code, **settings):
    job = dirs[1] / f"{number:032x}"
    job.mkdir(mode=0o700)
    with duckdb.connect(str(job / "data.duckdb")) as con:
        con.execute("create table spend as select 42.50::decimal(14, 2) as amount")
    (job / "code.py").write_text(code)
    (job / "job.json").write_text(json.dumps(settings))
    os.utime(job, (number, number))
    return job


def _start(dirs, *args):
    return subprocess.Popen([sys.executable, "-I", str(RUNNER), str(dirs[1]), *args],
                            env={**os.environ, "TMPDIR": str(dirs[0])})


def _once(dirs):
    with _start(dirs, "--once") as proc:
        try:
            assert proc.wait(timeout=15) == 0
        finally:
            if proc.poll() is None:
                proc.kill()


def _result(job):
    return json.loads((job / "result.json").read_text())


def test_worker_writes_workbook_and_trace(sandbox_dirs):
    job = _job(sandbox_dirs, 1, SPEND, trace_title="Trace", trace_note="The purpose")
    _once(sandbox_dirs)
    assert _result(job)["ok"], _result(job)
    with (job / "out.xlsx").open("rb") as file:
        book = openpyxl.load_workbook(file)
    assert book.sheetnames == ["Spend", "Trace"]
    spend = book["Spend"]
    assert spend["A1"].value == "amount"
    assert spend["A1"].font.bold
    assert spend["A2"].value == 42.50
    assert spend["A2"].number_format == "#,##0.00"
    assert spend.freeze_panes == "A2"
    assert spend.auto_filter.ref == "A1:A2"
    assert book["Trace"]["A1"].value == "The purpose"
    assert book["Trace"]["A3"].value == SPEND.splitlines()[0]
    assert book["Trace"]["A4"].value == SPEND.splitlines()[1]


def test_timeout_removes_run_dir(sandbox_dirs):
    job = _job(sandbox_dirs, 1, "while True: pass", timeout_s=2)
    start = time.monotonic()
    _once(sandbox_dirs)
    assert time.monotonic() - start < 5
    assert _result(job)["reason"] == "timeout"
    assert not list(sandbox_dirs[0].glob("run-*"))


def test_memory_failure_does_not_stop_next_job(sandbox_dirs):
    oversized = _job(sandbox_dirs, 1, 'x = "a" * 10**10')
    next_job = _job(sandbox_dirs, 2, SPEND)
    _once(sandbox_dirs)
    assert _result(oversized)["reason"] == "memory"
    assert _result(next_job)["ok"]


@pytest.mark.parametrize(("code", "message"), [
    ('import socket\nsocket.create_connection(("1.1.1.1", 80))', "PermissionError"),
    ('import subprocess\nsubprocess.run(["ls"])', "PermissionError"),
    ("""sql("select * from read_csv('/etc/passwd')")""", "file system operations are disabled"),
    ('wb.add_worksheet()\nwb.close()', "do not call wb.close(): the sandbox closes the workbook"),
    ('print("nothing")', "the code wrote no sheet"),
])
def test_worker_refuses_unsafe_operations_and_invalid_workbooks(sandbox_dirs, code, message):
    job = _job(sandbox_dirs, 1, code)
    _once(sandbox_dirs)
    result = _result(job)
    assert not result["ok"]
    assert result["reason"] == "error"
    assert message in result["error"]
    assert "code.py" in result["error"] or code.startswith(('print(', 'wb.'))
    assert not (job / "out.xlsx").exists()


def test_table_writes_formula_like_text_as_a_string(sandbox_dirs):
    code = """ws = wb.add_worksheet()
table(ws, [{"label": '=HYPERLINK("http://x")'}])"""
    job = _job(sandbox_dirs, 1, code)
    _once(sandbox_dirs)
    assert _result(job)["ok"]
    cell = openpyxl.load_workbook(job / "out.xlsx").worksheets[0]["A2"]
    assert cell.value == '=HYPERLINK("http://x")'
    assert cell.data_type == "s"


def _xlsx(write):
    data = io.BytesIO()
    with xlsxwriter.Workbook(data) as book:
        write(book, book.add_worksheet("Spend"))
    return data.getvalue()


@pytest.mark.parametrize("formula", ['=WEBSERVICE("http://x")', '=WEBSERVICE ("http://x")', "=[other]Sheet1!A1"])
def test_validator_rejects_external_formulas(formula):
    from classeur.xlsx_sandbox import validate_xlsx

    assert validate_xlsx(_xlsx(lambda _, sheet: sheet.write_formula("A1", formula)), BASE_URL)


def test_validator_checks_formulas_in_defined_names():
    from classeur.xlsx_sandbox import validate_xlsx

    data = _xlsx(lambda book, _: book.define_name("Unsafe", '=WEBSERVICE("http://x")'))
    assert validate_xlsx(data, BASE_URL)


def test_validator_rejects_external_link_parts():
    from classeur.xlsx_sandbox import validate_xlsx

    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("xl/workbook.xml", "<workbook/>")
        z.writestr("xl/externalLinks/externalLink1.xml", "<externalLink/>")
    assert validate_xlsx(data.getvalue(), BASE_URL)


def test_validator_rejects_xml_parts_with_unchecked_extensions():
    from classeur.xlsx_sandbox import validate_xlsx

    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("xl/workbook.xml", "<workbook/>")
        z.writestr("xl/worksheets/sheet1.dat", "<worksheet/>")
        z.writestr("[Content_Types].xml",
                   '<Types><Override PartName="/xl/worksheets/sheet1.dat" '
                   'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                   '</Types>')
    assert validate_xlsx(data.getvalue(), BASE_URL)


def test_validator_rejects_off_site_urls():
    from classeur.xlsx_sandbox import validate_xlsx

    data = _xlsx(lambda _, sheet: sheet.write_url("A1", "https://evil.example"))
    assert validate_xlsx(data, BASE_URL)


def test_validator_accepts_explicit_footer_url_without_matching_base_url():
    from classeur.xlsx_sandbox import validate_xlsx

    footer_url = "https://example.test/?utm_source=xlsx"
    data = _xlsx(lambda _, sheet: sheet.write_url("A1", footer_url, string="Built with example.test"))
    assert validate_xlsx(data, "", (footer_url,)) == []
    assert validate_xlsx(data, "https://staging.example.test", (footer_url,)) == []
    assert validate_xlsx(data, "https://staging.example.test")


def test_worker_writes_footer_link_on_first_and_trace_sheets(sandbox_dirs):
    footer_url = "https://example.test/?utm_source=xlsx"
    job = _job(sandbox_dirs, 1, SPEND, trace_title="Trace", trace_note="The purpose",
               footer_text="Built with example.test", footer_url=footer_url)
    _once(sandbox_dirs)
    assert _result(job)["ok"], _result(job)
    book = openpyxl.load_workbook(job / "out.xlsx")
    spend = book["Spend"]
    assert spend.auto_filter.ref == "A1:A2"
    assert spend["A3"].value is None
    assert spend["A4"].value == "Built with example.test"
    assert spend["A4"].hyperlink.target == footer_url
    trace = book["Trace"]
    assert trace["A1"].value == "The purpose"
    assert trace["A2"].value == "Built with example.test"
    assert trace["A2"].hyperlink.target == footer_url
    assert trace["A4"].value == SPEND.splitlines()[0]


def test_validator_accepts_formulas_charts_and_document_links():
    from classeur.xlsx_sandbox import validate_xlsx

    def populate(book, sheet):
        sheet.write_number("A1", 3)
        sheet.write_formula("A2", "=SUM(A1,2)")
        sheet.write_formula("A3", '=IF(A1=3,"a|(b)[c]","")')
        sheet.write_url("A4", f"{BASE_URL}/documents/12")
        chart = book.add_chart({"type": "column"})
        chart.add_series({"values": "=Spend!$A$1:$A$3"})
        sheet.insert_chart("C1", chart)

    assert validate_xlsx(_xlsx(populate), BASE_URL) == []


def test_snapshot_preserves_types_and_only_includes_the_current_team(conn, conn2, tmp_path):
    from psycopg.types.json import Jsonb

    from classeur.xlsx_sandbox import build_snapshot

    when = datetime(2026, 10, 5, 12, tzinfo=timezone.utc)
    for team, connection in enumerate((conn, conn2), 1):
        filename = f"team-{team}.pdf"
        document_id = connection.execute("insert into documents (sha256, filename) values (%s, %s) returning id",
                                         [filename, filename]).fetchone()["id"]
        amount = Decimal(f"{team}.01")
        connection.execute("""insert into records (document_id, type, amount_gross, occurred_at, fields, sources)
                              values (%s, 'invoice', %s, %s, %s, %s)""",
                           [document_id, amount, when, Jsonb({"team": team}), [41, 42]])
        path = tmp_path / f"team-{team}.duckdb"
        assert build_snapshot(connection, path)["records"] == 1
        with duckdb.connect(str(path), read_only=True) as snapshot:
            rows = snapshot.execute("""select filename, amount_gross, occurred_at, fields->>'team', sources
                                       from records join documents on documents.id = records.document_id""").fetchall()
        assert rows == [(filename, amount, when, str(team), [41, 42])]


def test_run_publishes_checks_and_cleans_up_the_workbook(conn, sandbox_dirs, monkeypatch):
    from classeur import xlsx_sandbox

    monkeypatch.setattr(xlsx_sandbox, "JOBS_DIR", sandbox_dirs[1])
    proc = _start(sandbox_dirs)
    try:
        result = xlsx_sandbox.run(conn, 'wb.add_worksheet("Spend")\nprint("done")', timeout_s=2)
        assert result.ok, result
        assert result.stdout == "done\n"
        assert openpyxl.load_workbook(io.BytesIO(result.xlsx)).sheetnames == ["Spend", "How this was made"]
        unsafe = xlsx_sandbox.run(conn, 'wb.add_worksheet().write_url("A1", "https://evil.example")', timeout_s=2)
        assert unsafe.reason == "unsafe"
        assert unsafe.xlsx is None and unsafe.problems
        assert not list(sandbox_dirs[1].iterdir())
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_run_returns_unavailable_if_supervisor_is_down(conn, tmp_path, monkeypatch):
    from classeur import xlsx_sandbox

    monkeypatch.setattr(xlsx_sandbox, "JOBS_DIR", tmp_path)
    result = xlsx_sandbox.run(conn, "", timeout_s=1)
    assert result.reason == "unavailable"
    assert not list(tmp_path.iterdir())


def test_job_cannot_write_outside_its_run_dir_or_list_jobs(sandbox_dirs):
    parent, jobs = sandbox_dirs
    codes = [f'open({str(parent / "leak")!r}, "w")', f'open({str(jobs / "x")!r}, "w")',
             f"import os\nos.listdir({str(jobs)!r})"]
    written = [_job(sandbox_dirs, n, code) for n, code in enumerate(codes, 1)]
    _once(sandbox_dirs)
    for job in written:
        result = _result(job)
        assert not result["ok"]
        assert "PermissionError" in result["error"]
    assert not (parent / "leak").exists()
    assert not (jobs / "x").exists()


def test_consecutive_jobs_use_different_unprivileged_uids_and_cannot_share_files(sandbox_dirs):
    first = _job(sandbox_dirs, 1, 'import os\nprint(os.getuid())\nopen("stash.txt", "w").write("private")\n' + SPEND)
    stash = sandbox_dirs[0] / f"run-{first.name}" / "stash.txt"
    second = _job(sandbox_dirs, 2, f"import os\nprint(os.getuid())\nopen({str(stash)!r}).read()")
    _once(sandbox_dirs)
    a, b = _result(first), _result(second)
    assert a["ok"] and not b["ok"]
    assert "FileNotFoundError" in b["error"]
    assert int(a["stdout"]) >= 20000
    assert int(b["stdout"]) >= 20000
    assert a["stdout"] != b["stdout"]
    assert not stash.parent.exists()


def test_timeout_leaves_no_process_of_the_jobs_uid(sandbox_dirs):
    code = """from threading import Thread
import os
import time
print(os.getuid(), flush=True)
Thread(target=time.sleep, args=(30,)).start()
"""
    job = _job(sandbox_dirs, 1, code, timeout_s=1)
    _once(sandbox_dirs)
    result = _result(job)
    assert result["reason"] == "timeout", result
    uid = result["stdout"].strip()
    assert uid.isdecimal()
    for status in Path("/proc").glob("[0-9]*/status"):
        try:
            lines = status.read_text().splitlines()
        except (FileNotFoundError, ProcessLookupError):
            continue
        assert not any(line.startswith("Uid:") and line.split()[1] == uid for line in lines)


def test_ipc_leftovers_reports_all_kinds(runner, tmp_path):
    proc = tmp_path / "proc"
    sysvipc = proc / "sysvipc"
    sysvipc.mkdir(parents=True)
    mqueue = tmp_path / "mqueue"
    mqueue.mkdir()
    for name in ("shm", "msg", "sem"):
        (sysvipc / name).write_text("key id perms\n")
    assert runner.ipc_leftovers(proc, mqueue) == []
    for name in ("shm", "msg", "sem"):
        (sysvipc / name).write_text("key id perms\n0 99 666\n")
    (mqueue / "pending").touch()
    leftovers = runner.ipc_leftovers(proc, mqueue)
    assert len(leftovers) == 4
    assert all(any(name in entry for entry in leftovers) for name in ("shm", "msg", "sem", "pending"))


def test_supervisor_restarts_if_a_job_leaves_ipc_objects(runner, sandbox_dirs, monkeypatch):
    job = _job(sandbox_dirs, 1, SPEND)
    checks = iter(([], ["shm: 0 99 666"]))
    monkeypatch.setattr(runner, "ipc_leftovers", lambda: next(checks))
    monkeypatch.setenv("TMPDIR", str(sandbox_dirs[0]))
    with pytest.raises(SystemExit) as exc:
        runner.supervise(sandbox_dirs[1], once=True)
    assert exc.value.code == 3
    result = _result(job)
    assert not result["ok"] and result["reason"] == "error"
    assert result["error"] == "the sandbox kept state after a job: restarting"
    assert not (job / "out.xlsx").exists()


def test_supervisor_rejects_ipc_objects_at_startup(runner, sandbox_dirs, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(sandbox_dirs[0]))
    monkeypatch.setattr(runner, "ipc_leftovers", lambda: ["mqueue: pending"])
    with pytest.raises(SystemExit) as exc:
        runner.supervise(sandbox_dirs[1], once=True)
    assert exc.value.code == 3


# Spreadsheets the user uploaded: their rows reach the sandbox as sheet_rows, with named cells.

def test_sheet_cells_reads_labelled_and_bare_rows():
    from classeur.xlsx_sandbox import sheet_cells

    assert sheet_cells("Month: Jan | Revenue: 120000 | Note: paid: in full") == {
        "Month": "Jan", "Revenue": "120000", "Note": "paid: in full"}
    assert sheet_cells("Total: 360 (=SUM(B2:B4)) | col3: x") == {"Total": "360", "col3": "x"}
    assert sheet_cells("Data Cube: | AIM:Planning | 1") == {"col1": "Data Cube:", "col2": "AIM:Planning", "col3": "1"}


def _hotel_workbook(path: Path) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "P&L"
    ws.append(["Hotel budget 2026"])
    ws.append([])
    ws.append(["Month", "Rooms revenue", "F&B revenue", "Payroll"])
    for month, rooms, fnb, payroll in (("Jan", 120000, 30500.5, 61000), ("Feb", 98000, 28000, 59000),
                                       ("Mar", 131000, 33000, 62500)):
        ws.append([month, rooms, fnb, payroll])
    ws.append(["Total", "=SUM(B4:B6)", "=SUM(C4:C6)", "=SUM(D4:D6)"])
    wb.save(path)
    return path


def test_the_snapshot_holds_spreadsheet_rows_with_named_cells(conn, tmp_path):
    from classeur.readers.sheets import read_xlsx
    from classeur.store import insert_elements
    from classeur.xlsx_sandbox import SHEET_EXAMPLES, build_snapshot

    doc = conn.execute("insert into documents (sha256, filename) values ('h', 'budget.xlsx') returning id").fetchone()["id"]
    insert_elements(conn, doc, read_xlsx(_hotel_workbook(tmp_path / "budget.xlsx")).elements, "openpyxl")
    other = conn.execute("insert into documents (sha256, filename) values ('p', 'scan.pdf') returning id").fetchone()["id"]
    conn.execute("insert into elements (document_id, kind, text, method) values (%s, 'row', 'A: 1', 'docling')", [other])
    path = tmp_path / "data.duckdb"
    assert build_snapshot(conn, path)["sheet_rows"] == 6  # title, header, 3 months, total; not the PDF's table
    assert not list(tmp_path.glob(".sheet-rows-*"))
    with duckdb.connect(str(path), read_only=True) as copy:
        months = copy.execute("""select cells->>'Month', try_cast(cells->>'Rooms revenue' as decimal(18, 2)),
                                        try_cast(cells->>'F&B revenue' as decimal(18, 2))
                                 from sheet_rows where document_id = ? and not header and row between 4 and 6
                                 order by row""", [doc]).fetchall()
        assert months == [("Jan", Decimal("120000"), Decimal("30500.5")), ("Feb", Decimal("98000"), Decimal("28000")),
                          ("Mar", Decimal("131000"), Decimal("33000"))]
        assert copy.execute("select sheet, header, text from sheet_rows where row = 3").fetchone() == (
            "P&L", True, "Month | Rooms revenue | F&B revenue | Payroll")
        for query in SHEET_EXAMPLES:  # the description never teaches a query DuckDB refuses
            copy.execute(query.replace("12", str(doc))).fetchall()


def test_a_large_workbook_loads_in_seconds(conn, tmp_path):
    from classeur.xlsx_sandbox import build_snapshot

    doc = conn.execute("insert into documents (sha256, filename) values ('b', 'big.xlsx') returning id").fetchone()["id"]
    conn.execute("""insert into elements (document_id, kind, text, locator, method)
                    select %s, 'row', 'Hotel: Mercure ' || n || ' | Month: Jan | Revenue: ' || n * 10,
                           jsonb_build_object('sheet', 'Data', 'row', n), 'openpyxl'
                    from generate_series(1, 150000) n""", [doc])
    started = time.monotonic()
    assert build_snapshot(conn, tmp_path / "data.duckdb")["sheet_rows"] == 150000
    assert time.monotonic() - started < 20


def test_code_in_the_sandbox_builds_a_workbook_from_an_uploaded_spreadsheet(conn, sandbox_dirs, monkeypatch, tmp_path):
    from classeur import xlsx_sandbox
    from classeur.readers.sheets import read_xlsx
    from classeur.store import insert_elements

    doc = conn.execute("insert into documents (sha256, filename) values ('h', 'budget.xlsx') returning id").fetchone()["id"]
    insert_elements(conn, doc, read_xlsx(_hotel_workbook(tmp_path / "budget.xlsx")).elements, "openpyxl")
    monkeypatch.setattr(xlsx_sandbox, "JOBS_DIR", sandbox_dirs[1])
    proc = _start(sandbox_dirs)
    try:
        code = ("rows = sql(\"select cells->>'Month' as month, try_cast(cells->>'Rooms revenue' as decimal(18, 2)) + "
                "try_cast(cells->>'F&B revenue' as decimal(18, 2)) as revenue from sheet_rows where not header and "
                "cells->>'Month' in ('Jan', 'Feb', 'Mar') order by row\")\n"
                "table(wb.add_worksheet('Revenue'), rows, money=['revenue'])")
        result = xlsx_sandbox.run(conn, code, timeout_s=5)
        assert result.ok, result
        ws = openpyxl.load_workbook(io.BytesIO(result.xlsx))["Revenue"]
        assert [[c.value for c in r] for r in ws.iter_rows(min_row=2, max_row=4)] == [
            ["Jan", 150500.5], ["Feb", 126000], ["Mar", 164000]]
    finally:
        proc.terminate()
        proc.wait(timeout=5)
