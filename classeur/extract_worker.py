"""Extract worker: reads each document through OpenRouter (DeepInfra fp8, zero retention), then works out who is who,
whether it was sent or received, and which bank line paid what.

    python -m classeur.extract_worker                        # run the worker loop
    python -m classeur.extract_worker requeue-facts [--team N]  # queue legacy-fact docs for re-extraction
    python -m classeur.extract_worker resolve [--team N]        # rebuild memory A from stored extractions
"""
import argparse
import os
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from functools import partial

from psycopg import Connection

from classeur import llm as llm_cfg, telemetry
from classeur.db import apply_schema, connect, connect_admin, refuse_default_worker_secrets, set_team
from classeur.extraction import extract_document, openrouter_complete, queue_extraction
from classeur.payments import match_payments
from classeur.queue import claim, reset_running
from classeur.resolve import resolve_all, resolve_document
from classeur.store import set_document
from classeur.worker import run_job

EXTRACT_MODEL = llm_cfg.extract_model()
REASONING = os.environ.get("EXTRACT_REASONING", "off")  # "low" turns the model's thinking on, at low effort
CONCURRENCY = int(os.environ.get("EXTRACT_CONCURRENCY", "8"))


def openrouter_ready() -> bool:
    return llm_cfg.ready()


def process_extract_job(conn: Connection, job: dict, complete: Callable[[dict], dict] | None = None) -> None:
    if complete is None:
        if not openrouter_ready():
            raise RuntimeError(f"{llm_cfg.not_ready_reason()} The document waits for it.")
        complete = openrouter_complete()
    document_id = job["document_id"]
    model = llm_cfg.extract_model()
    output = extract_document(conn, document_id, complete, today=date.today(), reasoning=REASONING, model=model)
    with conn.transaction():
        resolve_document(conn, document_id)
        match_payments(conn)
        set_document(conn, document_id, status="done")
    ext = conn.execute("select extraction from documents where id = %s", [document_id]).fetchone()["extraction"] or {}
    counts = conn.execute(
        """select (select count(*) from records where document_id = %s and type <> 'bank_line') as records,
                  (select count(*) from records where document_id = %s and type = 'bank_line') as bank_lines,
                  (select count(*) from facts f join records r on r.id = f.record_id where r.document_id = %s) as facts""",
        [document_id, document_id, document_id],
    ).fetchone()
    telemetry.record("document.extracted", scoped=True, doc_type=output.get("type"),
                     truncated=bool(ext.get("truncated")), reasoning=ext.get("reasoning"),
                     records=counts["records"], bank_lines=counts["bank_lines"], facts=counts["facts"])


def backfill(conn: Connection) -> int:
    """Queues extraction once for the documents read before phase 3. Returns how many now wait for the model."""
    rows = conn.execute(
        """select id from documents d
           where status = 'done' and extraction is null
             and not exists (select 1 from jobs j where j.document_id = d.id and j.stage = 'extract')
           order by id""").fetchall()
    return sum(queue_extraction(conn, r["id"]) == "extracting" for r in rows)


def requeue_legacy_facts(conn: Connection) -> int:
    """Queues done documents whose stored extraction has at least one fact without a title for re-extraction."""
    rows = conn.execute(
        """select id from documents d
           where status = 'done' and extraction is not null
             and jsonb_typeof(extraction->'output'->'facts') = 'array'
             and exists (
               select 1 from jsonb_array_elements(extraction->'output'->'facts') f
               where nullif(btrim(coalesce(f->>'title', '')), '') is null
             )
             and not exists (
               select 1 from jobs j where j.document_id = d.id and j.stage = 'extract' and j.status in ('queued', 'running')
             )
           order by id""").fetchall()
    return sum(queue_extraction(conn, r["id"]) == "extracting" for r in rows)


def _run(job: dict, process) -> None:
    try:
        with connect(team=job["team_id"]) as conn:  # a connection of its own: psycopg connections don't cross threads
            run_job(conn, job, "extract", process, "extract")
    except Exception as exc:
        telemetry.record_exception("job.crashed", exc, stage="extract", worker="extract",
                                   job_id=job["id"], document_id=job["document_id"], attempt=job["attempts"],
                                   team_id=job.get("team_id"))
        raise


def fill(conn: Connection, pool: ThreadPoolExecutor, running: set, ready: Callable[[], bool], *,
         concurrency: int = CONCURRENCY, process=process_extract_job) -> bool:
    """Claims jobs while fewer than `concurrency` run and OpenRouter is configured. True when it claimed any."""
    running.difference_update({f for f in running if f.done()})
    claimed = False
    while len(running) < concurrency and ready():
        job = claim(conn, "extract", "extract")
        if job is None:
            break
        running.add(pool.submit(_run, job, process))
        claimed = True
    return claimed


def _team_ids(conn: Connection, team: int | None) -> list[int]:
    if team is not None:
        return [team]
    return [r["id"] for r in conn.execute("select id from teams order by id").fetchall()]


def _run_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m classeur.extract_worker",
                                     description="Maintenance commands for document extraction.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("requeue-facts", "queue done documents with untitled facts for re-extraction"),
                            ("resolve", "rebuild memory A from stored extractions")):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--team", type=int, default=None, help="limit to one team id (default: all teams)")
    args = parser.parse_args(argv)
    with connect_admin() as admin:
        apply_schema(admin)
    with connect() as conn:
        teams = _team_ids(conn, args.team)
        if args.command == "requeue-facts":
            total = 0
            for tid in teams:
                set_team(conn, tid)
                total += requeue_legacy_facts(conn)
            print(f"extract: {total} document(s) queued for fact title/description re-extraction", flush=True)
        elif args.command == "resolve":
            total = 0
            for tid in teams:
                set_team(conn, tid)
                total += resolve_all(conn)
            print(f"extract: {total} document(s) resolved", flush=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        raise SystemExit(_run_cli(sys.argv[1:]))
    try:
        refuse_default_worker_secrets()
        if os.environ.get("DATABASE_ADMIN_URL"):
            with connect_admin() as admin:
                apply_schema(admin)
        with connect() as conn, ThreadPoolExecutor(CONCURRENCY) as pool:
            recovered = reset_running(conn, "extract")
            telemetry.record("worker.started", level="warning" if recovered else "info",
                             worker="extract", stage="extract", interrupted_jobs=recovered)
            print(f"extract: {recovered} interrupted extract job(s) requeued or failed", flush=True)
            queued = 0
            for team in conn.execute("select id from teams order by id").fetchall():
                set_team(conn, team["id"])
                queued += backfill(conn)
            print(f"extract: {queued} document(s) read before phase 3 queued", flush=True)
            if not openrouter_ready():
                telemetry.record("worker.waiting", level="warning", worker="extract", stage="extract",
                                 reason="OpenRouter credentials are missing")
            running: set = set()
            while True:
                complete = openrouter_complete() if openrouter_ready() else None
                if not fill(conn, pool, running, ready=lambda: complete is not None,
                            process=partial(process_extract_job, complete=complete)):
                    time.sleep(1)
    except Exception as exc:
        telemetry.record_exception("worker.crashed", exc, stage="extract", worker="extract")
        raise
