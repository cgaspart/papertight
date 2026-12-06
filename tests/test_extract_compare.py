import json
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

from classeur.agent import MODELS, PROVIDER
from classeur.extract_compare import (DEEPSEEK_SAMPLING, EXTRACT_MODELS, QWEN_SAMPLING, documents_to_read,
                                      openrouter_body, openrouter_complete, require_scratch, reread)
from classeur.extraction import MAX_OUTPUT_TOKENS, request_body
from classeur.http import HTTPStatusError
from tests.conftest import TEST_URL

FIXTURES = Path(__file__).parent / "fixtures"
OK = {"model": "deepseek/deepseek-v4.1-flash", "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
      "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0001}}


def test_the_openrouter_body_keeps_the_schema_and_sets_model_sampling():
    body = openrouter_body(request_body([{"role": "user", "content": "x"}]), "qwen")
    assert body["model"] == MODELS["qwen"] and "chat_template_kwargs" not in body
    assert body["provider"] == {**PROVIDER, "require_parameters": True} and body["reasoning"] == {"enabled": False}
    assert body["response_format"]["json_schema"]["strict"] is True and body["max_tokens"] == MAX_OUTPUT_TOKENS
    assert body["usage"] == {"include": True}
    assert {k: body[k] for k in QWEN_SAMPLING} == QWEN_SAMPLING
    ds = openrouter_body(request_body([{"role": "user", "content": "x"}]), "deepseek")
    assert {k: ds[k] for k in DEEPSEEK_SAMPLING} == DEEPSEEK_SAMPLING
    assert not (set(QWEN_SAMPLING) - set(DEEPSEEK_SAMPLING)) & set(ds)  # no Qwen-only setting leaks into DeepSeek's body
    t0 = openrouter_body(request_body([{"role": "user", "content": "x"}]), "mimo-flash", temperature=0.0)
    assert t0["model"] == EXTRACT_MODELS["mimo-flash"] and t0["temperature"] == 0.0 and "top_p" not in t0


def test_transient_failures_and_error_bodies_are_retried(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    answers = [HTTPStatusError(503, "down"), {"error": {"message": "upstream"}}, OK]

    def http(method, url, body, headers, timeout):
        assert headers["Authorization"] == "Bearer k" and url.endswith("/chat/completions")
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    log = []
    assert openrouter_complete("deepseek", log, http=http, pause=0)(request_body([])) == OK
    assert log[0]["retries"] == 2 and log[0]["cost"] == 0.0001 and log[0]["prompt"] == 10


def test_a_bad_request_is_not_retried(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    calls = []

    def http(*a):
        calls.append(a)
        raise HTTPStatusError(400, "bad")
    with pytest.raises(HTTPStatusError):
        openrouter_complete("qwen", [], http=http, pause=0)(request_body([]))
    assert len(calls) == 1


def test_retries_that_run_out_raise(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    with pytest.raises(RuntimeError):
        openrouter_complete("qwen", [], http=lambda *a: {"error": "busy"}, pause=0)(request_body([]))


def test_require_scratch_refuses_other_databases(conn):
    with pytest.raises(SystemExit):
        require_scratch(conn)


def test_documents_to_read_are_those_the_worker_would_read(conn):
    def doc(sha, parsed=None, text="x"):
        d = conn.execute("insert into documents (sha256, filename, parsed) values (%s, %s, %s) returning id",
                         [sha, sha, Jsonb(parsed) if parsed else None]).fetchone()["id"]
        if text:
            conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', %s)", [d, text])
        return d
    read, bulk, empty = doc("a"), doc("b", {"bulk": True}), doc("c", text=None)
    assert documents_to_read(conn) == [read]


def test_a_failed_reread_leaves_the_document_empty_not_the_old_answer(conn):
    d1, d2 = (conn.execute("insert into documents (sha256, filename, extraction) values (%s, %s, %s) returning id",
                           [s, s, Jsonb({"model": "qwen3.8-27b", "output": {}})]).fetchone()["id"] for s in ("d1", "d2"))
    for d in (d1, d2):
        conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'Invoice')", [d])
    reply = json.loads((FIXTURES / "qwen_extraction_reply.json").read_text()) | {"model": OK["model"]}
    made = []

    def fake_factory(model, log):
        made.append(model)
        if len(made) == 1:
            def ok(body):
                log.append({"prompt": 10, "completion": 5, "cost": 0.001, "seconds": 0.1, "retries": 0})
                return reply
            return ok

        def broken(body):
            raise RuntimeError("OpenRouter kept failing")
        return broken
    out = reread(TEST_URL, "deepseek", [d1, d2], concurrency=1, factory=fake_factory)
    assert out["summary"]["failed"] == 1 and out["summary"]["cost"] == pytest.approx(0.001)
    assert conn.execute("select extraction from documents where id = %s", [d2]).fetchone()["extraction"] is None
    assert conn.execute("select extraction->>'model' as m from documents where id = %s",
                        [d1]).fetchone()["m"] == OK["model"]
