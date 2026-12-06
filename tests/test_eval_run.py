import asyncio
import collections

import psycopg
import pytest

from classeur.eval_run import (check_key, preflight, require_database, require_eval_database, retryable,
                                row_from_events, run)


@pytest.fixture
def conn(admin):
    """The owner's tools run as the superuser: ocr_runs and eval_runs are not the app's to read."""
    return admin


ANSWER = {"type": "answer", "text": "512.34 EUR [e5]", "ending": "answered", "blank": False, "cited_elements": [5],
          "cited_documents": [], "tokens": {"prompt": 100, "completion": 20}, "cost": 0.002, "seconds": 3.1}
STEP = {"type": "step", "tool": "sql", "args": {"query": "select 1"}, "summary": "1 row", "result": "512.34",
        "seconds": 0.2, "failed": False}
KEY = [{"id": 1, "question": "q1", "expected": "x"}, {"id": 2, "question": "q2", "expected": "y"}]


def test_an_answer_is_stored_once_per_run_pass_question_memory_and_model(conn):
    row = dict(run="r", pass_=1, q=1, m="a", model="deepseek")
    sql = """insert into eval_runs (run, pass, question_id, memory, model, commit, key_sha256, ending)
             values (%(run)s, %(pass_)s, %(q)s, %(m)s, %(model)s, 'c', 'k', 'answered')"""
    conn.execute(sql, row)
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(sql, row)


def test_check_key_refuses_a_changed_key(tmp_path):
    (tmp_path / "k.json").write_text("[]")
    (tmp_path / "doc.md").write_text("sha256: " + "0" * 64 + "\n")
    with pytest.raises(SystemExit):
        check_key(str(tmp_path / "k.json"), str(tmp_path / "doc.md"))


def test_require_database_refuses_any_other_database(conn):
    with pytest.raises(SystemExit):
        require_database(conn, "classeur_eval")


def test_retryable_only_for_transient_transport_failures():
    assert retryable({"ending": "transport", "status": 503}) and retryable({"ending": "transport", "status": 429})
    assert retryable({"ending": "transport", "status": None})
    assert not retryable({"ending": "transport", "status": 400})
    assert not retryable({"ending": "timeout", "status": None})


def test_row_from_events_keeps_steps_citations_and_spend():
    row = row_from_events([STEP, ANSWER], "deepseek")
    assert row["answer"] == "512.34 EUR [e5]" and row["ending"] == "answered" and row["cited_elements"] == [5]
    assert row["steps"] == [{"tool": "sql", "args": {"query": "select 1"}, "result": "512.34", "seconds": 0.2,
                             "failed": False}]
    assert (row["tokens_prompt"], row["cost"], row["cost_estimated"]) == (100, 0.002, False)


def test_a_blank_or_failed_turn_stores_no_answer_and_an_estimated_cost():
    err = {"type": "error", "text": "The question took longer than 150 s.", "ending": "timeout", "status": None,
           "tokens": {"prompt": 1_000_000, "completion": 0}, "cost": None, "seconds": 150.0}
    row = row_from_events([err], "deepseek")
    assert row["answer"] is None and row["error"].startswith("The question") and row["cost_estimated"] is True
    assert row["cost"] == pytest.approx(0.11)
    assert row_from_events([{**ANSWER, "blank": True}], "deepseek")["answer"] is None


def _ask_with(events_for):
    calls = []

    async def ask(entry, model):
        calls.append((entry["id"], model))
        return events_for(len(calls))
    return ask, calls


def test_a_run_stores_every_model_and_resumes_without_asking_again(conn):
    ask, calls = _ask_with(lambda n: [ANSWER])
    models = ["deepseek", "qwen"]
    assert asyncio.run(run(conn, key=KEY, run_name="r", passes=1, commit="c", key_sha="k", cap=10, ask=ask,
                           models=models)) == 4
    asyncio.run(run(conn, key=KEY, run_name="r", passes=1, commit="c", key_sha="k", cap=10, ask=ask, models=models))
    assert len(calls) == 4 and conn.execute("select count(*) from eval_runs").fetchone()["count"] == 4
    assert {r["memory"] for r in conn.execute("select memory from eval_runs")} == {"a"}


def test_a_run_asks_the_default_model_unless_told_otherwise(conn):
    ask, calls = _ask_with(lambda n: [ANSWER])
    asyncio.run(run(conn, key=KEY[:1], run_name="r", passes=1, commit="c", key_sha="k", cap=10, ask=ask))
    assert calls == [(1, "deepseek-1017")]


def test_a_memory_b_row_from_phase_6_does_not_count_as_asked(conn):
    conn.execute("""insert into eval_runs (run, pass, question_id, memory, model, commit, key_sha256, ending)
                    values ('r', 1, 1, 'b', 'deepseek', 'c', 'k', 'answered')""")
    ask, calls = _ask_with(lambda n: [ANSWER])
    asyncio.run(run(conn, key=KEY[:1], run_name="r", passes=1, commit="c", key_sha="k", cap=10, ask=ask,
                    models=["deepseek"]))
    assert calls == [(1, "deepseek")]


def test_a_run_refuses_to_resume_on_another_commit(conn):
    ask, _ = _ask_with(lambda n: [ANSWER])
    asyncio.run(run(conn, key=KEY[:1], run_name="r", passes=1, commit="c", key_sha="k", cap=10, ask=ask))
    with pytest.raises(SystemExit):
        asyncio.run(run(conn, key=KEY, run_name="r", passes=1, commit="other", key_sha="k", cap=10, ask=ask))


def test_transport_failures_are_retried_and_counted(conn, monkeypatch):
    monkeypatch.setattr("classeur.eval_run.RETRY_PAUSE_S", 0)
    down = {"type": "error", "text": "OpenRouter 503", "ending": "transport", "status": 503,
            "tokens": {"prompt": 0, "completion": 0}, "cost": 0.0, "seconds": 1.0}
    ask, _ = _ask_with(lambda n: [down] if n < 3 else [ANSWER])
    asyncio.run(run(conn, key=KEY[:1], run_name="r", passes=1, commit="c", key_sha="k", cap=10, ask=ask,
                    models=["deepseek"]))
    row = conn.execute("select attempts, ending from eval_runs").fetchone()
    assert (row["attempts"], row["ending"]) == (3, "answered")


def test_a_run_stops_at_its_spend_cap(conn, monkeypatch):
    monkeypatch.setattr("classeur.eval_run.PER_MODEL", 1)
    ask, calls = _ask_with(lambda n: [{**ANSWER, "cost": 1.0}])
    asyncio.run(run(conn, key=KEY, run_name="r", passes=2, commit="c", key_sha="k", cap=2.0, ask=ask))
    assert len(calls) == 2


def test_no_more_than_two_questions_per_model_run_at_once(conn):
    live, peak = collections.Counter(), collections.Counter()

    async def ask(entry, model):
        live[model] += 1
        peak[model] = max(peak[model], live[model])
        await asyncio.sleep(0.01)
        live[model] -= 1
        return [ANSWER]
    asyncio.run(run(conn, key=KEY, run_name="r", passes=3, commit="c", key_sha="k", cap=10, ask=ask,
                    models=["deepseek", "qwen"]))
    assert peak == {"deepseek": 2, "qwen": 2}


def test_preflight_refuses_elements_without_vectors(conn, doc):
    preflight(conn)
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'x')", [doc])
    with pytest.raises(SystemExit):
        preflight(conn)


def test_an_account_or_route_failure_stops_the_run_without_storing_it(conn, monkeypatch):
    monkeypatch.setattr("classeur.eval_run.PER_MODEL", 1)
    refused = {"type": "error", "text": "OpenRouter 404: no endpoints", "ending": "transport", "status": 404,
               "tokens": {"prompt": 0, "completion": 0}, "cost": 0.0, "seconds": 0.5}
    ask, calls = _ask_with(lambda n: [ANSWER] if n == 1 else [refused])
    with pytest.raises(SystemExit):
        asyncio.run(run(conn, key=KEY, run_name="r", passes=2, commit="c", key_sha="k", cap=10, ask=ask))
    assert len(calls) == 2 and conn.execute("select count(*) from eval_runs").fetchone()["count"] == 1


def test_our_own_failures_are_not_stored_so_a_rerun_asks_again(conn):
    ours = {"type": "error", "text": "OperationalError: too many connections for role agent_a", "ending": "error",
            "status": None, "tokens": {"prompt": 0, "completion": 0}, "cost": None, "seconds": 0.0}
    ask, calls = _ask_with(lambda n: [ours] if n == 1 else [ANSWER])
    asyncio.run(run(conn, key=KEY[:1], run_name="r", passes=1, commit="c", key_sha="k", cap=10, ask=ask))
    assert conn.execute("select count(*) from eval_runs").fetchone()["count"] == 0
    asyncio.run(run(conn, key=KEY[:1], run_name="r", passes=1, commit="c", key_sha="k", cap=10, ask=ask))
    assert len(calls) == 2 and conn.execute("select count(*) from eval_runs").fetchone()["count"] == 1


def test_a_run_can_ask_only_the_models_it_is_given(conn):
    ask, calls = _ask_with(lambda n: [ANSWER])
    asyncio.run(run(conn, key=KEY[:1], run_name="r", passes=1, commit="c", key_sha="k", cap=10, ask=ask,
                    models=["kimi"]))
    assert calls == [(1, "kimi")]
    rows = conn.execute("select settings->'provider'->'quantizations' as q from eval_runs").fetchall()
    assert [r["q"] for r in rows] == [["mxfp4"]]


def test_challenger_costs_can_be_estimated():
    from classeur.eval_run import estimate_cost
    assert estimate_cost("kimi", {"prompt": 1_000_000, "completion": 0}) == pytest.approx(1.80)
    assert estimate_cost("deepseek-1017", {"prompt": 0, "completion": 1_000_000}) == pytest.approx(0.24)


def test_eval_commands_refuse_anything_but_an_eval_copy(conn):
    with pytest.raises(SystemExit):
        require_eval_database(conn)
