import os

from psycopg import Connection

MAX_ATTEMPTS = 3
RETRY_DELAY_S = float(os.environ.get("RETRY_DELAY_S", "30"))  # a retry waits attempts × this (e.g. after HTTP 429)


def enqueue(conn: Connection, document_id: int, stage: str) -> int:
    return conn.execute(
        "insert into jobs (document_id, stage) values (%s, %s) returning id", [document_id, stage]
    ).fetchone()["id"]


def claim(conn: Connection, stage: str, worker: str) -> dict | None:
    """The next waiting job of any team (schema.sql's claim_job: teams take turns, PDFs and photos first, then the
    oldest), with its team: the worker then sets that team on its connection (worker.run_job) and does everything
    else under the row rule."""
    return conn.execute("select id, document_id, attempts, team_id from claim_job(%s, %s, %s)",
                        [stage, worker, RETRY_DELAY_S]).fetchone()


def finish(conn: Connection, job_id: int) -> None:
    conn.execute("update jobs set status = 'done', error = null, updated_at = now() where id = %s", [job_id])


def fail(conn: Connection, job_id: int, error: str) -> bool:
    """Returns True when the job goes back in the queue, False when it has used its attempts."""
    row = conn.execute(
        """update jobs set status = case when attempts >= %s then 'failed' else 'queued' end,
                          error = %s, updated_at = now()
           where id = %s returning status""",
        [MAX_ATTEMPTS, error, job_id],
    ).fetchone()
    return row is not None and row["status"] == "queued"  # no row: its team was removed while it ran


def reset_running(conn: Connection, stage: str) -> int:
    """At worker start: jobs left 'running' were interrupted. Requeue them, or fail those that keep killing the worker."""
    # ponytail: assumes one worker container per stage, whose processes start after this reset (worker.run_loop);
    # with several containers, requeue by lease timeout instead.
    return conn.execute(
        "select reset_running(%s, %s, %s) as n",  # every team's jobs (schema.sql)
        [stage, MAX_ATTEMPTS, f"The worker stopped during this job {MAX_ATTEMPTS} times (crash or out of memory?)"],
    ).fetchone()["n"]
