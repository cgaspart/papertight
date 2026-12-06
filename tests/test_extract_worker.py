import json
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from functools import partial
from pathlib import Path

import pytest

from classeur.extract_worker import backfill, fill, openrouter_ready, process_extract_job, requeue_legacy_facts
from classeur.extraction import Cooldown, openrouter_complete
from classeur.gpu import vast
from classeur.gpu.recipes import RECIPES
from classeur.http import HTTPStatusError, parse_retry_after
from classeur.queue import enqueue
from classeur.store import add_file, get_document
from classeur.worker import handle_next
from tests.helpers import doc_with, make_eml, process_all
from tests.test_extraction import INVOICE

FIXTURES = Path(__file__).parent / "fixtures"


def test_hosts_that_bill_downloads_are_skipped_when_the_model_downloads_at_start():
    bodies = []

    def http(method, url, body, headers, timeout):
        bodies.append(body)
        return {"offers": []}
    vast.offers("RTX 3090", "on-demand", RECIPES["olmocr"], http=http)
    vast.offers("RTX 3090", "on-demand", RECIPES["paddleocr-vl"], http=http)
    assert bodies[0]["inet_down_cost"] == {"lte": 0.005} and "inet_down_cost" not in bodies[1]
    assert "qwen3.8-27b" not in RECIPES


def test_a_parsed_document_waits_for_extraction(conn, data_dir):
    doc_id, _ = add_file(conn, b"Devis refonte\nTotal 300 EUR\n", "devis.txt")
    process_all(conn)
    assert get_document(conn, doc_id)["status"] == "extracting"
    assert conn.execute("select count(*) as n from jobs where stage = 'extract'").fetchone() == {"n": 1}


def test_bulk_mail_is_done_without_extraction(conn, data_dir):
    doc_id, _ = add_file(conn, make_eml(attachments=(), headers={"List-Unsubscribe": "<mailto:stop@example.com>"}),
                         "news.eml")
    process_all(conn)
    assert get_document(conn, doc_id)["status"] == "done"
    assert conn.execute("select count(*) as n from jobs where stage = 'extract'").fetchone() == {"n": 0}


def test_an_extraction_job_reads_resolves_and_finishes(conn, data_dir):
    doc = doc_with(conn, *INVOICE)
    enqueue(conn, doc, "extract")
    reply = json.loads((FIXTURES / "qwen_extraction_reply.json").read_text())
    assert handle_next(conn, "extract", partial(process_extract_job, complete=lambda body: reply), "t")
    assert get_document(conn, doc)["status"] == "done"
    assert conn.execute("select type, amount_gross from records").fetchall() == \
        [{"type": "invoice", "amount_gross": Decimal("1234.56")}]


def test_nothing_is_claimed_without_an_openrouter_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    assert openrouter_ready() is False
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    assert openrouter_ready() is True


def test_openrouter_retries_transient_errors_and_fails_fast_on_400(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    ok = {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
    responses = [HTTPStatusError(429, "rate"), OSError("reset"), ok]

    def http(method, url, body, headers, timeout):
        assert headers["Authorization"] == "Bearer k" and url.endswith("/chat/completions")
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    assert openrouter_complete(http=http, pause=0)({}) == ok

    calls = []

    def bad(*a):
        calls.append(a)
        raise HTTPStatusError(400, "bad request")

    with pytest.raises(HTTPStatusError):
        openrouter_complete(http=bad, pause=0)({})
    assert len(calls) == 1


def test_openrouter_exponential_backoff_retry_after_and_shared_429_cooldown(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    ok = {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
    now = [100.0]
    sleeps = []

    def fake_sleep(s: float) -> None:
        sleeps.append(s)
        now[0] += s

    gate = Cooldown(clock=lambda: now[0], sleep=fake_sleep)
    responses = [
        HTTPStatusError(429, "rate"),                   # attempt 0 -> base 5s
        HTTPStatusError(429, "rate", retry_after=18.0), # attempt 1 -> retry_after 18s (> base 10s)
        HTTPStatusError(503, "busy"),                   # attempt 2 -> base 20s
        ok,
    ]

    def http(*a):
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    complete = openrouter_complete(http=http, pause=5.0, max_pause=60.0, cooldown=gate,
                                   jitter=lambda base: base, sleep=fake_sleep)
    assert complete({}) == ok
    assert sleeps == [5.0, 18.0, 20.0]

    # A 429 on one thread pushes the shared cooldown so a peer thread pauses before calling http.
    peer_sleeps = []
    peer_gate = Cooldown(clock=lambda: now[0], sleep=lambda s: (peer_sleeps.append(s), now.__setitem__(0, now[0] + s)))
    peer_gate.push(12.0)
    peer = openrouter_complete(http=lambda *a: ok, pause=5.0, cooldown=peer_gate, sleep=lambda s: None)
    assert peer({}) == ok
    assert peer_sleeps == [12.0]

    assert parse_retry_after({"Retry-After": "15"}) == 15.0
    assert parse_retry_after({"Retry-After": "invalid"}) is None
    assert parse_retry_after({}) is None


def test_documents_read_before_phase_3_are_queued_once(conn):
    read = doc_with(conn, "Facture F-1")
    news = doc_with(conn, "Newsletter", kind="email", parsed={"bulk": True})
    conn.execute("update documents set status = 'done'")
    assert backfill(conn) == 1
    assert (get_document(conn, read)["status"], get_document(conn, news)["status"]) == ("extracting", "done")
    assert backfill(conn) == 0


def test_several_documents_are_read_at_once(conn, data_dir):
    docs = [doc_with(conn, *INVOICE) for _ in range(3)]
    for d in docs:
        enqueue(conn, d, "extract")
    reply = json.loads((FIXTURES / "qwen_extraction_reply.json").read_text())
    together = threading.Barrier(3, timeout=10)

    def complete(body):
        together.wait()  # opens only when three requests are in flight at once
        return reply
    running = set()
    with ThreadPoolExecutor(3) as pool:
        assert fill(conn, pool, running, lambda: True, concurrency=3,
                    process=partial(process_extract_job, complete=complete))
        for job in list(running):
            job.result(timeout=30)
    assert [get_document(conn, d)["status"] for d in docs] == ["done"] * 3


def test_requeue_legacy_facts_queues_only_done_docs_with_untitled_facts(conn):
    from tests.helpers import extracted

    legacy = extracted(conn, {
        "type": "contract", "occurred_at": "2026-09-14", "summary": "Contract.", "parties": [], "amounts": None,
        "fields": {}, "links": [], "bank_lines": [],
        "facts": [{"subject": "Dext", "predicate": "option_deadline", "object": None,
                   "value": "Option until 31/01/2027", "happens_at": "2027-01-31", "ref": 1}],
    })
    modern = extracted(conn, {
        "type": "contract", "occurred_at": "2026-09-14", "summary": "Contract.", "parties": [], "amounts": None,
        "fields": {}, "links": [], "bank_lines": [],
        "facts": [{"subject": "Dext", "predicate": "option_deadline", "object": None,
                   "title": "Dext option expires", "description": "Annual plan option ends.",
                   "happens_at": "2027-01-31", "ref": 1}],
    })
    no_facts = extracted(conn, {
        "type": "invoice", "occurred_at": "2026-09-14", "summary": "Invoice.", "parties": [], "amounts": None,
        "fields": {}, "facts": [], "links": [], "bank_lines": [],
    })
    assert requeue_legacy_facts(conn) == 1
    assert (get_document(conn, legacy)["status"], get_document(conn, modern)["status"],
            get_document(conn, no_facts)["status"]) == ("extracting", "done", "done")
    assert requeue_legacy_facts(conn) == 0
