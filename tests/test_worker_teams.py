"""Workers and teams: a worker finds work across teams through four narrow functions, then does each job inside the
job's own team."""
import json
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import psycopg
import pytest
from psycopg import errors

from classeur import search
from classeur.db import agent_dsn, connect, current_team
from classeur.extract_worker import fill, process_extract_job
from classeur.identity import save_me
from classeur.queue import claim, enqueue, finish, reset_running
from classeur.store import add_file, get_document
from classeur.worker import handle_next, process_parse_job
from tests.conftest import TEST_URL
from tests.helpers import doc_with
from tests.test_extraction import INVOICE

REPLY = json.loads((Path(__file__).parent / "fixtures" / "qwen_extraction_reply.json").read_text())


@pytest.fixture
def worker(conn):
    """A worker's own connection: the app's login, and no team until it has claimed a job."""
    with connect() as c:
        yield c


def test_a_worker_claims_every_teams_jobs_oldest_first_and_learns_only_ids(conn, conn2, worker, data_dir):
    first, _ = add_file(conn, b"Team one's quote\n", "one.txt")
    second, _ = add_file(conn2, b"Team two's quote\n", "two.txt")
    assert worker.execute("select count(*) as n from jobs").fetchone()["n"] == 0  # it cannot look at the queue itself
    job1, job2 = claim(worker, "parse", "cpu"), claim(worker, "parse", "cpu")
    assert job1 == {"id": 1, "document_id": first, "attempts": 1, "team_id": 1}
    assert job2 == {"id": 2, "document_id": second, "attempts": 1, "team_id": 2}
    assert claim(worker, "parse", "cpu") is None


def test_each_job_is_done_inside_its_own_team(conn, conn2, worker, data_dir):
    first, _ = add_file(conn, b"Team one's quote\n", "one.txt")
    second, _ = add_file(conn2, b"Team two's quote\n", "two.txt")
    assert handle_next(worker, "parse", process_parse_job, "cpu") and current_team(worker) == 1
    assert handle_next(worker, "parse", process_parse_job, "cpu") and current_team(worker) == 2
    assert not handle_next(worker, "parse", process_parse_job, "cpu")
    assert [r["text"] for r in conn.execute("select text from elements")] == ["Team one's quote"]
    assert [r["text"] for r in conn2.execute("select text from elements")] == ["Team two's quote"]
    # What a job queues next (extraction) stays in its team too.
    assert [r["document_id"] for r in conn.execute("select document_id from jobs where stage = 'extract'")] == [first]
    assert [r["document_id"] for r in conn2.execute("select document_id from jobs where stage = 'extract'")] == [second]


def test_a_file_found_inside_a_file_belongs_to_the_same_team(conn, conn2, worker, data_dir):
    from tests.helpers import make_eml

    add_file(conn2, make_eml(), "mail.eml")
    while handle_next(worker, "parse", process_parse_job, "cpu"):
        pass
    assert conn.execute("select count(*) as n from documents").fetchone()["n"] == 0
    assert [r["filename"] for r in conn2.execute("select filename from documents order by id")] == ["mail.eml", "devis.pdf"]


def test_a_job_that_fails_marks_only_its_own_teams_document(conn, conn2, worker, data_dir, monkeypatch):
    monkeypatch.setattr("classeur.queue.MAX_ATTEMPTS", 1)
    mine, _ = add_file(conn, b"fine\n", "fine.txt")
    theirs, _ = add_file(conn2, b"broken\n", "broken.txt")

    def process(c, job):
        if job["team_id"] == 2:
            raise RuntimeError("cannot read this")
        process_parse_job(c, job)
    while handle_next(worker, "parse", process, "cpu"):
        pass
    assert get_document(conn, mine)["status"] != "failed"
    assert (get_document(conn2, theirs)["status"], get_document(conn2, theirs)["error"]) == \
        ("failed", "RuntimeError: cannot read this")


def test_interrupted_jobs_of_every_team_are_requeued_at_worker_start(conn, conn2, worker, doc):
    theirs = doc_with(conn2, "x")
    enqueue(conn, doc, "parse")
    enqueue(conn2, theirs, "parse")
    claim(worker, "parse", "cpu")
    claim(worker, "parse", "cpu")  # the worker dies here, both jobs left running
    assert reset_running(worker, "parse") == 2
    assert [r["status"] for r in conn.execute("select status from jobs")] == ["queued"]
    assert [r["status"] for r in conn2.execute("select status from jobs")] == ["queued"]


def test_the_extraction_prompt_comes_from_the_documents_own_team(conn, conn2, worker):
    save_me(conn, [{"kind": "company", "name": "Team One SARL", "aliases": [], "identifiers": {}}])
    save_me(conn2, [{"kind": "company", "name": "Team Two GmbH", "aliases": [], "identifiers": {}}])
    conn.execute("insert into records (document_id, type) values (%s, 'payslip')", [doc_with(conn, "x")])
    theirs = doc_with(conn2, *INVOICE)
    conn2.execute("insert into records (document_id, type) values (%s, 'lease')", [theirs])
    enqueue(conn2, theirs, "extract")
    prompts = []

    def complete(body):
        prompts.append(body["messages"][1]["content"])
        return REPLY
    with ThreadPoolExecutor(1) as pool:  # the extract worker's own path: a thread and a connection per job
        running = set()
        assert fill(worker, pool, running, lambda: True, concurrency=1,
                    process=partial(process_extract_job, complete=complete))
        for job in running:
            job.result(timeout=30)
    [prompt] = prompts
    assert "Team Two GmbH" in prompt and "Record types already in use: lease" in prompt
    assert "Team One SARL" not in prompt and "payslip" not in prompt
    # What it read went to team 2; team 1's records are as they were.
    assert get_document(conn2, theirs)["status"] == "done"
    assert [r["type"] for r in conn.execute("select type from records")] == ["payslip"]
    assert [r["type"] for r in conn2.execute("select type from records")] == ["invoice"]


def test_the_vector_watcher_embeds_every_teams_elements(conn, conn2, worker, doc, monkeypatch):
    monkeypatch.setattr(search, "embed_server", lambda url, texts, **kw: [[0.0] * 1023 + [1.0] for _ in texts])
    doc_with(conn2, "Team two's line")
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'Team one''s line')", [doc])
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'row', '0 | 1')", [doc])  # no words
    assert [r["team"] for r in worker.execute("select team from teams_with_unembedded() as team")] == [1, 2]
    assert search.embed_new(worker) == 1
    for c in (conn, conn2):
        assert c.execute("select count(*) as n from elements where embedding is null and not embed_skip").fetchone()["n"] == 0
    assert worker.execute("select team from teams_with_unembedded() as team").fetchall() == []


def test_a_text_is_embedded_once_per_team_and_never_borrowed_from_another(conn, conn2, worker, doc, monkeypatch):
    sent = []
    monkeypatch.setattr(search, "embed_server",
                        lambda url, texts, **kw: sent.extend(texts) or [[0.0] * 1023 + [1.0] for _ in texts])
    doc_with(conn2, "Rooms Sold")
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'Rooms Sold')", [doc])
    assert search.embed_new(worker) == 1
    assert sent == ["Rooms Sold", "Rooms Sold"]  # once for each team: no vector crosses teams
    doc_with(conn2, "Rooms Sold")
    assert search.embed_new(worker) == 1 and len(sent) == 2  # team 2's second copy reuses team 2's vector
    assert conn2.execute("select count(*) as n from elements where embedding is null").fetchone()["n"] == 0


def test_the_gpu_renting_counts_every_teams_waiting_passages_but_not_their_rows(conn, conn2, worker, doc):
    doc_with(conn2, "Team two's passage")
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', 'Team one''s passage')", [doc])
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'row', 'EBITDA | 12')", [doc])
    waiting = lambda n: worker.execute("select embed_waiting(%s) as w", [n]).fetchone()["w"]  # noqa: E731
    assert waiting(2) and not waiting(3)  # both teams' passages; the row is not counted


def test_the_gpu_renting_counts_every_teams_scans(conn, conn2, worker, doc):
    theirs = doc_with(conn2, "x")
    queue = lambda: worker.execute("select queued, running, pages from ocr_queue()").fetchone()  # noqa: E731
    assert queue() == {"queued": 0, "running": 0, "pages": 0}
    enqueue(conn, doc, "ocr")
    enqueue(conn2, theirs, "ocr")
    enqueue(conn2, theirs, "extract")
    assert queue() == {"queued": 2, "running": 0, "pages": 2}  # no page list yet: one page each
    claim(worker, "ocr", "ocr")
    assert queue() == {"queued": 1, "running": 1, "pages": 2}


def test_the_models_login_cannot_call_the_workers_functions(conn):
    with psycopg.connect(agent_dsn(1, TEST_URL), autocommit=True) as model:
        for call in ("public.claim_job('parse', 'x', 0)", "public.reset_running('parse', 3, 'x')",
                     "public.teams_with_unembedded()", "public.embed_waiting(1)", "public.ocr_queue()",
                     "public.sweep_ocr_queue(0)"):
            with pytest.raises(errors.InsufficientPrivilege):
                model.execute(f"select * from {call}")
