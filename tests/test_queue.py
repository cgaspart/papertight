from classeur import queue
from classeur.db import apply_schema, connect_admin
from classeur.queue import claim, enqueue, fail, finish, reset_running


def test_claim_takes_oldest_queued_job_once(conn, doc):
    a, b = enqueue(conn, doc, "parse"), enqueue(conn, doc, "parse")
    assert claim(conn, "parse", "w1")["id"] == a
    assert claim(conn, "parse", "w2")["id"] == b
    assert claim(conn, "parse", "w3") is None


def test_claim_ignores_other_stages(conn, doc):
    enqueue(conn, doc, "ocr")
    assert claim(conn, "parse", "w") is None


def test_fail_requeues_until_third_attempt(conn, doc):
    enqueue(conn, doc, "parse")
    assert [fail(conn, claim(conn, "parse", "w")["id"], "boom") for _ in range(3)] == [True, True, False]
    assert conn.execute("select status, attempts, error from jobs").fetchone() == {
        "status": "failed", "attempts": 3, "error": "boom"}


def test_failing_a_job_that_is_gone_does_not_crash_the_worker(conn, doc):
    # Its team was removed while the job ran: there is nothing left to mark.
    assert fail(conn, 999_999, "boom") is False


def test_reset_running_requeues_crashed_jobs(conn, doc):
    enqueue(conn, doc, "parse")
    claim(conn, "parse", "w")
    assert reset_running(conn, "parse") == 1
    assert claim(conn, "parse", "w") is not None


def test_applying_an_unchanged_schema_waits_on_no_table(admin):
    # Every service applies the schema when it starts. Altering the tables again while a worker was mid-job
    # deadlocked three workers on 2026-11-25. With nothing changed, nothing is altered, so nothing waits.
    apply_schema(admin)
    with connect_admin() as worker, worker.transaction():
        worker.execute("lock table jobs, documents in row exclusive mode")  # a job in progress
        admin.execute("set lock_timeout = '500ms'")
        try:
            apply_schema(admin)
        finally:
            admin.execute("reset lock_timeout")


def test_apply_schema_is_idempotent(admin):
    apply_schema(admin)
    apply_schema(admin)


def test_a_job_that_keeps_killing_the_worker_ends_failed(conn, doc):
    enqueue(conn, doc, "parse")
    for _ in range(3):  # claimed, then the worker dies before fail() runs
        claim(conn, "parse", "w")
        reset_running(conn, "parse")
    assert conn.execute("select status from jobs").fetchone()["status"] == "failed"
    d = conn.execute("select status, error from documents where id = %s", [doc]).fetchone()
    assert d["status"] == "failed" and "stopped" in d["error"]
    assert claim(conn, "parse", "w") is None


def test_a_failed_job_waits_before_its_retry(conn, doc, monkeypatch):
    monkeypatch.setattr(queue, "RETRY_DELAY_S", 30)
    enqueue(conn, doc, "parse")
    fail(conn, claim(conn, "parse", "w")["id"], "HTTP 429")
    assert claim(conn, "parse", "w") is None
    conn.execute("update jobs set updated_at = now() - interval '31 seconds'")
    assert claim(conn, "parse", "w")["attempts"] == 2


def test_finish_clears_a_previous_attempts_error(conn, doc):
    job_id = enqueue(conn, doc, "extract")
    fail(conn, claim(conn, "extract", "w")["id"], "RuntimeError: HTTP 429")
    assert claim(conn, "extract", "w")["id"] == job_id
    finish(conn, job_id)
    assert conn.execute("select status, error from jobs where id = %s", [job_id]).fetchone() == {
        "status": "done", "error": None,
    }


def _queued(c, filename: str) -> int:
    doc = c.execute("insert into documents (sha256, filename) values (%s, %s) returning id",
                    [filename, filename]).fetchone()["id"]
    return enqueue(c, doc, "parse")


def test_a_big_upload_does_not_hold_up_another_team(conn, conn2):
    # 2026-11-29: one team's 56 files kept everything behind them waiting half an hour.
    big = [_queued(conn, f"sheet{i}.xlsx") for i in range(3)]
    other = _queued(conn2, "quote.txt")
    assert claim(conn, "parse", "w1")["id"] == big[0]
    assert claim(conn, "parse", "w2")["id"] == other  # team 1 already has a file being read
    assert claim(conn, "parse", "w3")["id"] == big[1]


def test_pdfs_and_photos_go_first_since_the_gpu_takes_minutes_to_rent(conn):
    sheet, pdf, photo = _queued(conn, "a.xlsx"), _queued(conn, "b.pdf"), _queued(conn, "IMG_1.JPG")
    assert [claim(conn, "parse", "w")["id"] for _ in range(3)] == [pdf, photo, sheet]
