"""CPU worker: reads queued files into elements, queues files found inside them, sends textless pages to OCR.

    python -m classeur.worker             # the parse worker
    python -m classeur.worker fallback    # Docling for the text PDFs the GPU queue kept waiting (GPU_AUTOSCALE=on)
"""
import multiprocessing
import os
import signal
import sys
import time
from collections.abc import Callable
from functools import partial

from psycopg import Connection

from classeur import exports, telemetry, usage
from classeur.db import apply_schema, connect, connect_admin, refuse_default_worker_secrets, set_team
from classeur.extraction import queue_extraction
from classeur.queue import claim, enqueue, fail, finish, reset_running
from classeur.readers import detect_kind, read
from classeur.readers.office import read_pdf
from classeur.store import add_file, element_methods, file_path, get_document, insert_elements, set_document

MAX_CHILDREN_PER_DOC = 500
MAX_CHILDREN_TOTAL_BYTES = 100 << 20
MAX_CHILD_DEPTH = 4


def _nesting_depth(conn: Connection, doc_id: int) -> int:
    row = conn.execute(
        """with recursive anc(id, parent_id, depth) as (
             select id, parent_id, 0 from documents where id = %s
             union all
             select d.id, d.parent_id, anc.depth + 1 from documents d join anc on d.id = anc.parent_id
             where anc.depth < %s
           ) select max(depth) as d from anc""",
        [doc_id, MAX_CHILD_DEPTH + 1],
    ).fetchone()
    return int(row["d"] or 0) if row else 0


def process_parse_job(conn: Connection, job: dict) -> None:
    doc = get_document(conn, job["document_id"])
    path = file_path(doc["sha256"])
    with open(path, "rb") as f:
        head = f.read(16)
    if not head:  # a phone sometimes hands over a 0-byte file; without this an empty image waits for a GPU
        set_document(conn, doc["id"], status="failed", error="EmptyFile: the file arrived with 0 bytes")
        telemetry.record("document.empty", level="warning", filename=doc["filename"])
        return
    kind = detect_kind(doc["filename"], head)
    set_document(conn, doc["id"], kind=kind, status="parsing")
    if kind == "unsupported":
        set_document(conn, doc["id"], status="unsupported")
        telemetry.record("document.unsupported", level="warning", filename=doc["filename"])
        return
    with conn.transaction():
        result = read(path, kind)
        # A rerun (worker killed after saving, before marking the job done) replaces instead of duplicating.
        conn.execute("delete from elements where document_id = %s", [doc["id"]])
        parsed = dict(result.parsed)
        if (w := (doc.get("parsed") or {}).get("weekly_reply")) is not None:
            parsed.setdefault("weekly_reply", w)
        if result.children:
            depth = _nesting_depth(conn, doc["id"])
            if depth >= MAX_CHILD_DEPTH:
                parsed["children_truncated"] = True
            else:
                children_out = []
                child_bytes = 0
                for child in result.children:
                    size = len(child.data) if isinstance(child.data, (bytes, bytearray)) else 0
                    if len(children_out) >= MAX_CHILDREN_PER_DOC or child_bytes + size > MAX_CHILDREN_TOTAL_BYTES:
                        parsed["children_truncated"] = True
                        break
                    child_bytes += size
                    children_out.append({
                        "filename": child.filename,
                        "document_id": add_file(conn, child.data, child.filename, doc["id"])[0],
                    })
                if children_out:
                    parsed["children"] = children_out
        insert_elements(conn, doc["id"], result.elements, default_method=result.method)
        if result.ocr_pages:
            parsed["ocr_pages"] = result.ocr_pages
            enqueue(conn, doc["id"], "ocr")
        method = element_methods(conn, doc["id"]) or result.method
        set_document(
            conn, doc["id"],
            status="ocr" if result.ocr_pages else "parsing",
            method=method,
            parsed=parsed,
            progress=None,  # a try again starts its page count over
        )
        if not result.ocr_pages:
            queue_extraction(conn, doc["id"])  # the document now waits for the model, or is done
    telemetry.record("document.parsed", scoped=True, kind=kind, method=method,
                     elements=len(result.elements), children=len(parsed.get("children", ())),
                     ocr_pages=len(result.ocr_pages))


def requeue_unsupported(admin: Connection) -> int:
    """At parse-worker start (so on each deploy): files marked unsupported whose type this release reads go back in line."""
    rows = admin.execute("select id, filename from documents where status = 'unsupported'").fetchall()
    ids = [r["id"] for r in rows if detect_kind(r["filename"], b"") != "unsupported"]
    if ids:
        with admin.transaction():
            admin.execute("update documents set status = 'queued', error = null where id = any(%s)", [ids])
            admin.execute("insert into jobs (document_id, stage, team_id) select id, 'parse', team_id from documents "
                          "where id = any(%s)", [ids])
        telemetry.record("document.requeued_unsupported", documents=len(ids))
    return len(ids)


HANDOVER_S = 10 * 60  # a text PDF queued this long for the GPU is read by the fallback's Docling instead


def sweep_ocr_queue(conn: Connection) -> int:
    """The fallback worker's tick, over every team's GPU queue (schema.sql's sweep_ocr_queue): how many it moved."""
    moved = conn.execute("select sweep_ocr_queue(%s) as n", [HANDOVER_S]).fetchone()["n"]
    if moved:
        telemetry.record("ocr.swept", moved=moved)
    return moved


def process_fallback_job(conn: Connection, job: dict) -> None:
    """A text PDF the GPU kept waiting or could not read: Docling reads its text pages on this machine's CPU, and the
    pages with no text layer stay queued for the GPU. Done once per document (parsed.fallback_done)."""
    doc = get_document(conn, job["document_id"])
    result = read_pdf(file_path(doc["sha256"]))
    with conn.transaction():
        conn.execute("delete from elements where document_id = %s", [doc["id"]])  # the first glance's text
        insert_elements(conn, doc["id"], result.elements, default_method=result.method)
        parsed = {**(doc["parsed"] or {}), **result.parsed, "ocr_pages": result.ocr_pages, "fallback_done": True}
        set_document(conn, doc["id"], status="ocr", method=element_methods(conn, doc["id"]) or result.method,
                     parsed=parsed, progress=None)
        if result.ocr_pages:
            enqueue(conn, doc["id"], "ocr")
        else:
            queue_extraction(conn, doc["id"])
    telemetry.record("document.fallback_read", scoped=True, elements=len(result.elements),
                     ocr_pages=len(result.ocr_pages))


def handle_next(conn: Connection, stage: str, process: Callable[[Connection, dict], None], worker: str = "cpu") -> bool:
    """Runs one job of `stage`. Returns False when there was none."""
    job = claim(conn, stage, worker)
    if job is None:
        return False
    run_job(conn, job, stage, process, worker)
    return True


def run_job(conn: Connection, job: dict, stage: str, process: Callable[[Connection, dict], None], worker: str) -> None:
    """Runs a claimed job: done, or back in the queue, or failed with its document once it has used its attempts."""
    started = time.monotonic()
    with telemetry.bind({"job_id": job["id"], "document_id": job["document_id"], "attempt": job["attempts"],
                         "stage": stage, "worker": worker, "team_id": job.get("team_id")}):
        set_team(conn, job["team_id"])  # all document reads and writes stay inside the job's team
        telemetry.record("job.started")
        try:
            process(conn, job)
            finish(conn, job["id"])
        except Exception as e:
            telemetry.record_exception("job.error", e, elapsed_ms=telemetry.elapsed_ms(started))
            error = f"{type(e).__name__}: {e}"[:500]
            requeued = fail(conn, job["id"], error)
            if not requeued:
                set_document(conn, job["document_id"], status="failed", error=error)
            telemetry.record("job.finished", level="warning" if requeued else "error",
                             status="retry" if requeued else "failed", elapsed_ms=telemetry.elapsed_ms(started))
            shown = error if job["team_id"] in telemetry.full_teams() else type(e).__name__  # messages can quote documents
            print(f"{worker}: {stage} document {job['document_id']} {'will retry' if requeued else 'failed'}: {shown}",
                  flush=True)
        else:
            telemetry.record("job.finished", status="done", elapsed_ms=telemetry.elapsed_ms(started))
            print(f"{worker}: {stage} document {job['document_id']} ok", flush=True)


def step(conn: Connection, stage: str, process: Callable[[Connection, dict], None], worker: str,
         ready: Callable[[], bool]) -> bool:
    """Runs one job of `stage`, but claims nothing while `ready()` is false (e.g. no GPU answers)."""
    return ready() and handle_next(conn, stage, process, worker)


def serve(conn: Connection, stage: str, process: Callable[[Connection, dict], None], worker: str,
          ready: Callable[[], bool] = lambda: True, tick: Callable[[Connection], None] | None = None) -> None:
    while True:
        if tick:
            tick(conn)  # e.g. rent or return the GPU
        if not step(conn, stage, process, worker, ready):
            time.sleep(1)


def serve_alone(stage: str, process: Callable[[Connection, dict], None], worker: str) -> None:
    """One of run_loop's processes: its own connection; the parent runs the tick."""
    with connect() as conn:
        serve(conn, stage, process, worker)


def run_processes(target: Callable[[], None], count: int, tick: Callable[[Connection], None] | None) -> None:
    """Runs `target` in `count` processes and the tick here. Raises once one of them stops: the container then
    restarts, and the next start's reset_running puts the job it was reading back in line."""
    spawn = multiprocessing.get_context("spawn")  # a fresh interpreter: nothing forked mid-way through a library
    children = [spawn.Process(target=target, daemon=True) for _ in range(count)]  # daemon: they end with this one
    # Docker stops a container with SIGTERM, which by default ends this process without its exit steps, so the
    # children would read on until the SIGKILL. As an exit, multiprocessing ends them first.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    for child in children:
        child.start()
    with connect() as conn:
        while all(child.is_alive() for child in children):
            if tick:
                tick(conn)
            time.sleep(1)
    codes = [child.exitcode for child in children if not child.is_alive()]
    raise RuntimeError(f"a worker process stopped (exit code {codes[0]})")


def run_loop(stage: str, process: Callable[[Connection, dict], None], worker: str,
             ready: Callable[[], bool] = lambda: True, tick: Callable[[Connection], None] | None = None,
             processes: int = 1) -> None:
    """`processes` > 1 reads that many files at once (`ready` is then ignored)."""
    try:
        refuse_default_worker_secrets()
        if os.environ.get("DATABASE_ADMIN_URL"):
            with connect_admin() as admin:
                apply_schema(admin)
                if stage == "parse":
                    requeue_unsupported(admin)
        with connect() as conn:
            recovered = reset_running(conn, stage)
            telemetry.record("worker.started", level="warning" if recovered else "info",
                             worker=worker, stage=stage, interrupted_jobs=recovered, processes=processes)
            print(f"{worker}: {recovered} interrupted {stage} job(s) requeued or failed, "
                  f"{processes} file(s) at a time", flush=True)
            if processes == 1:
                serve(conn, stage, process, worker, ready, tick)
        # Only once the reset above is done: a process starting later would requeue the jobs the others are reading.
        run_processes(partial(serve_alone, stage, process, worker), processes, tick)
    except Exception as exc:
        telemetry.record_exception("worker.crashed", exc, stage=stage, worker=worker)
        raise


# Files read at once. A big workbook takes about 40 s and 2 GB, so one file at a time kept a 56-file upload (and every
# other team's files behind it) waiting half an hour on 2026-11-29.
PARSE_PROCESSES = int(os.environ.get("PARSE_PROCESSES", "3"))

RELEASE_EVERY_S = 30
_released_at = 0.0


def release_held(_conn: Connection) -> None:
    """The parse worker's tick: held documents go to be read once the month turns or the plan grows (classeur.usage)."""
    global _released_at
    if not os.environ.get("DATABASE_ADMIN_URL"):
        return
    if time.monotonic() - _released_at < RELEASE_EVERY_S:
        return
    _released_at = time.monotonic()
    try:
        with connect_admin() as admin:
            usage.release_held(admin)
    except Exception as exc:  # reading what is in line matters more; try again next tick
        telemetry.record_exception("usage.release_failed", exc)
    try:
        with connect_admin() as admin:
            exports.purge_expired(admin)  # Excel files past their 30 days
    except Exception as exc:
        telemetry.record_exception("export.purge_failed", exc)


if __name__ == "__main__":
    if sys.argv[1:] == ["fallback"]:
        run_loop("fallback", process_fallback_job, "fallback", tick=sweep_ocr_queue)
    else:
        run_loop("parse", process_parse_job, "cpu", tick=release_held, processes=PARSE_PROCESSES)
