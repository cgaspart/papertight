"""Execute one team's Excel job at a time, with each worker confined to its own uid and run directory."""
from __future__ import annotations

import argparse
import atexit
import itertools
import json
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

JOB_ID = re.compile(r"[0-9a-f]{32}")
JOB_UID_BASE = 20000  # Keep job identities away from the supervisor and image accounts.
JOB_UID_COUNT = 1000  # Reuse an identity only after its processes and files are gone.
MAX_XLSX_BYTES = 20 << 20  # Bound the bytes handed back to the app.
MAX_FILE_BYTES = 25 << 20  # Allow room for XlsxWriter's intermediate files and cap worker output.
MAX_ERROR_CHARS = 2000  # Bound what the worker can report back about an exception.
MAX_STDOUT_CHARS = 4000  # Keep only the output tail for debugging.
POLL_S = 0.2  # Avoid spinning when the app has no job ready.
RESTART_ERROR = "the sandbox kept state after a job: restarting"
ERROR_MARKER = b"\nXLSX_WORKER_ERROR:"
SETTINGS = ("LOAD json", "SET threads = 1", "SET memory_limit = '{memory_mb}MB'", "SET max_temp_directory_size = '0B'",
            "SET enable_external_access = false", "SET autoload_known_extensions = false",
            "SET autoinstall_known_extensions = false", "SET allow_community_extensions = false",
            "SET lock_configuration = true")
DENIED_EVENTS = ("socket.", "subprocess.", "os.system", "os.exec", "os.posix_spawn", "os.fork",
                 "os.spawn", "os.kill", "ctypes.", "os.putenv")


def _audit(event: str, args: tuple) -> None:
    if event.startswith(DENIED_EVENTS):
        raise PermissionError(f"{event} is disabled in the sandbox")


def _error(exc: BaseException) -> str:
    line = getattr(exc, "lineno", None) if getattr(exc, "filename", None) == "code.py" else None
    for frame in traceback.extract_tb(exc.__traceback__):
        if frame.filename == "code.py":
            line = frame.lineno
    where = f" (code.py, line {line})" if line is not None else ""
    return (type(exc).__name__ + where + ": " + str(exc))[:MAX_ERROR_CHARS]


def worker(rundir: Path, settings: dict) -> int:
    import duckdb
    import xlsxwriter

    sys.addaudithook(_audit)
    try:
        # Leave room for job threads under RLIMIT_NPROC, as in the SQL sandbox.
        with duckdb.connect("data.duckdb", read_only=True, config={"threads": 1, "async_threads": 1}) as con:
            for setting in SETTINGS:
                con.execute(setting.format(memory_mb=settings["memory_mb"] // 2))

            wb = xlsxwriter.Workbook("out.xlsx", {
                "strings_to_formulas": False, "strings_to_urls": False, "strings_to_numbers": False,
                "nan_inf_to_errors": True, "default_date_format": "yyyy-mm-dd",
            })
            heading = wb.add_format({"bold": True})
            currency = wb.add_format({"num_format": "#,##0.00"})
            day = wb.add_format({"num_format": "yyyy-mm-dd"})

            def sql(query: str, params: list | None = None) -> list[dict]:
                result = con.execute(query, params)
                columns = [column[0] for column in result.description or ()]
                return [dict(zip(columns, row)) for row in result.fetchall()]

            def table(ws, rows: list[dict], row: int = 0, col: int = 0, money: list[str] = ()) -> int:
                columns = list(dict.fromkeys(key for record in rows for key in record))
                if not columns:
                    return row
                for offset, column in enumerate(columns, col):
                    ws.write_string(row, offset, str(column), heading)
                for index, record in enumerate(rows, row + 1):
                    for offset, column in enumerate(columns, col):
                        value = record.get(column)
                        if value is None:
                            ws.write_blank(index, offset, None)
                        elif isinstance(value, bool):
                            ws.write_string(index, offset, str(value))
                        elif isinstance(value, (int, float, Decimal)):
                            ws.write_number(index, offset, value, currency if column in money else None)
                        elif isinstance(value, (date, datetime)):
                            if isinstance(value, datetime):
                                value = value.replace(tzinfo=None)
                            ws.write_datetime(index, offset, value, day)
                        else:
                            ws.write_string(index, offset, str(value))
                ws.freeze_panes(row + 1, 0)
                ws.autofilter(row, col, row + len(rows), col + len(columns) - 1)
                return row + len(rows) + 1

            orig_add_worksheet = xlsxwriter.Workbook.add_worksheet
            orig_add_format = xlsxwriter.Workbook.add_format
            orig_worksheets = xlsxwriter.Workbook.worksheets
            orig_close = xlsxwriter.Workbook.close
            code = (rundir / "code.py").read_text(encoding="utf-8")
            exec(compile(code, "code.py", "exec"),
                 {"con": con, "sql": sql, "wb": wb, "table": table, "__name__": "__sandbox__"})
            # Restore any instance-level monkeypatches on wb so untrusted code cannot suppress the trace sheet or close().
            for attr in ("add_worksheet", "add_format", "worksheets", "close"):
                if attr in wb.__dict__:
                    del wb.__dict__[attr]
            if wb.fileclosed:
                raise ValueError("do not call wb.close(): the sandbox closes the workbook")
            sheets = orig_worksheets(wb)
            if not sheets:
                raise ValueError("the code wrote no sheet")
            footer_text = settings.get("footer_text", "")
            footer_url = settings.get("footer_url", "")
            footer_fmt = orig_add_format(wb, {"italic": True, "font_color": "#555555", "underline": 1}) if footer_text else None
            if footer_text:
                first = next((s for s in sheets if hasattr(s, "write_url") and hasattr(s, "dim_rowmax")), None)
                if first is not None:
                    row = (first.dim_rowmax + 2) if first.dim_rowmax is not None else 0
                    if footer_url:
                        first.write_url(row, 0, footer_url, footer_fmt, string=footer_text)
                    else:
                        first.write_string(row, 0, footer_text, footer_fmt)
            trace = orig_add_worksheet(wb, settings["trace_title"][:31])
            trace.set_column("A:A", 120)
            trace.write_string(0, 0, settings["trace_note"])
            code_start = 2
            if footer_text:
                if footer_url:
                    trace.write_url(1, 0, footer_url, footer_fmt, string=footer_text)
                else:
                    trace.write_string(1, 0, footer_text, footer_fmt)
                code_start = 3
            for index, line in enumerate(code.splitlines(), code_start):
                trace.write_string(index, 0, line)
            atexit._clear()
            if wb.filename != "out.xlsx":
                raise ValueError("wb.filename must not be changed")
            orig_close(wb)
    except BaseException as exc:
        sys.stdout.flush()
        print(ERROR_MARKER.decode() + json.dumps(_error(exc), ensure_ascii=False), file=sys.stderr, flush=True)
        return 42 if isinstance(exc, (MemoryError, duckdb.OutOfMemoryException)) else 1
    return 0


def _restrict(uid: int, timeout_s: int, memory_mb: int) -> None:
    limits = {
        resource.RLIMIT_AS: memory_mb << 20,
        resource.RLIMIT_CPU: timeout_s + 1,
        resource.RLIMIT_FSIZE: MAX_FILE_BYTES,
        resource.RLIMIT_NOFILE: 64,
        resource.RLIMIT_CORE: 0,
        resource.RLIMIT_NPROC: 16,
        resource.RLIMIT_MSGQUEUE: 0,
    }
    for category, limit in limits.items():
        resource.setrlimit(category, (limit, limit))
    os.setgroups([])
    os.setgid(uid)
    os.setuid(uid)
    os.umask(0o077)


def _processes(uid: int):
    for status in Path("/proc").glob("[0-9]*/status"):
        try:
            lines = status.read_text().splitlines()
        except (FileNotFoundError, ProcessLookupError):
            continue
        fields = dict(line.split(":\t", 1) for line in lines if ":\t" in line)
        if fields.get("Uid", "").split()[:1] == [str(uid)] and not fields["State"].startswith("Z"):
            yield int(status.parent.name)


def _kill_uid(uid: int) -> None:
    # Repeat the scan if a worker spawned between listing /proc and getting SIGKILL.
    deadline = time.monotonic() + 2
    while pids := list(_processes(uid)):
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if time.monotonic() >= deadline:
            raise RuntimeError("the job's processes did not exit")
        time.sleep(0.01)
    # The supervisor is PID 1 in the container, so orphans from the job are its children.
    if os.getpid() == 1:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass


def ipc_leftovers(proc_root="/proc", mqueue_dir="/dev/mqueue") -> list[str]:
    leftovers = []
    for name in ("shm", "msg", "sem"):
        lines = (Path(proc_root) / "sysvipc" / name).read_text().splitlines()
        leftovers.extend(f"{name}: {line}" for line in lines[1:] if line.strip())
    leftovers.extend(f"mqueue: {entry.name}" for entry in Path(mqueue_dir).glob("*"))
    return leftovers


def _run_worker(rundir: Path, uid: int, settings: dict, capture) -> tuple[str | None, str | None]:
    timeout_s = settings["timeout_s"]
    proc = subprocess.Popen(
        [sys.executable, "-I", str(Path(__file__).resolve()), "--worker", str(rundir), json.dumps(settings)],
        cwd=rundir, env={"MALLOC_ARENA_MAX": "1", "HOME": str(rundir), "TMPDIR": str(rundir)},
        stdin=subprocess.DEVNULL, stdout=capture, stderr=subprocess.STDOUT, start_new_session=True,
        preexec_fn=lambda: _restrict(uid, timeout_s, settings["memory_mb"]),
    )
    try:
        code = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=2)
        return "timeout", "the code exceeded its time limit"
    if code == 0:
        return None, None
    if code in (42, -signal.SIGSEGV, -signal.SIGABRT):
        return "memory", "the code exceeded its memory limit"
    return "error", f"the worker exited with status {code}"


def _captured(capture) -> tuple[str, str | None]:
    # Read a bounded tail even if the code filled the file. Leave room for JSON escapes in the error.
    size = capture.seek(0, os.SEEK_END)
    capture.seek(max(0, size - 4 * MAX_STDOUT_CHARS - 6 * MAX_ERROR_CHARS - 256))
    raw = capture.read(4 * MAX_STDOUT_CHARS + 6 * MAX_ERROR_CHARS + 256)
    output, marker, report = raw.rpartition(ERROR_MARKER)
    if marker:
        try:
            error = json.loads(report)
            if isinstance(error, str):
                return output.decode("utf-8", errors="replace")[-MAX_STDOUT_CHARS:], error[:MAX_ERROR_CHARS]
        except (ValueError, UnicodeError, RecursionError):
            pass
    return raw.decode("utf-8", errors="replace")[-MAX_STDOUT_CHARS:], None


def _copy_output(rundir: Path, job: Path) -> None:
    path = rundir / "out.xlsx"
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ValueError("the code produced no workbook") from None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_XLSX_BYTES:
        raise ValueError("the workbook must be a regular file of at most 20 MB")
    shutil.copyfile(path, job / "out.xlsx")
    (job / "out.xlsx").chmod(0o600)


def _job(job: Path, parent: Path, uid: int) -> None:
    start = time.monotonic()
    rundir = parent / f"run-{job.name}"
    stdout = ""
    restart = False
    created = False
    try:
        settings = json.loads((job / "job.json").read_text())
        settings = {
            "timeout_s": max(1, min(60, int(settings.get("timeout_s", 45)))),
            "memory_mb": max(128, min(1024, int(settings.get("memory_mb", 768)))),
            "trace_title": settings.get("trace_title", "How this was made"),
            "trace_note": settings.get("trace_note", ""),
            "footer_text": settings.get("footer_text", ""),
            "footer_url": settings.get("footer_url", ""),
        }
        rundir.mkdir(mode=0o700)
        created = True
        for name in ("data.duckdb", "code.py"):
            dest = rundir / name
            shutil.copyfile(job / name, dest)
            dest.chmod(0o600)
            os.chown(dest, uid, uid)
        os.chown(rundir, uid, uid)

        # An anonymous file keeps a descendant holding stdout open from extending the deadline.
        with tempfile.TemporaryFile(dir=parent) as capture:
            try:
                reason, error = _run_worker(rundir, uid, settings, capture)
            finally:
                try:
                    _kill_uid(uid)
                    restart = bool(ipc_leftovers())
                except Exception:
                    restart = True
            stdout, worker_error = _captured(capture)
            if reason in ("memory", "error") and worker_error:
                error = worker_error
        if reason is None and not restart:
            _copy_output(rundir, job)
    except Exception as exc:
        reason, error = "error", _error(exc)
    finally:
        if created:
            try:
                shutil.rmtree(rundir)
            except OSError:
                restart = True

    if restart:
        reason, error = "error", RESTART_ERROR
    result = {"ok": reason is None, "reason": reason, "error": error, "stdout": stdout,
              "seconds": round(time.monotonic() - start, 3)}
    try:
        part = job / "result.json.part"
        part.write_text(json.dumps(result), encoding="utf-8")
        part.chmod(0o600)
        os.replace(part, job / "result.json")
    except FileNotFoundError:
        pass  # The app removed the job when its deadline expired.
    finally:
        if restart:
            sys.exit(3)


def supervise(jobs_dir: Path, *, once: bool = False) -> None:
    if os.geteuid() != 0 or sys.platform != "linux":
        raise SystemExit("the Excel sandbox requires Linux root to switch jobs to their own uids")
    parent = Path(os.environ.get("TMPDIR", "/tmp")).resolve()
    jobs_dir.chmod(0o700)
    parent.chmod(0o711)
    if ipc_leftovers():
        sys.exit(3)
    counter = itertools.count()
    while True:
        ready = []
        for job in jobs_dir.iterdir():
            if JOB_ID.fullmatch(job.name) and job.is_dir():
                try:
                    if not (job / "result.json").exists():
                        ready.append(((job / "job.json").stat().st_mtime_ns, job))
                except FileNotFoundError:
                    pass  # The app can time out while we are listing the directory.
        for _, job in sorted(ready):
            uid = JOB_UID_BASE + next(counter) % JOB_UID_COUNT
            _job(job, parent, uid)
        if once:
            return
        time.sleep(POLL_S)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        sys.exit(worker(Path(sys.argv[2]), json.loads(sys.argv[3])))
    parser = argparse.ArgumentParser()
    parser.add_argument("jobs_dir", type=Path)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    supervise(args.jobs_dir, once=args.once)
