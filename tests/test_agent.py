import asyncio
import copy
import json
from datetime import date
from types import SimpleNamespace

import httpx
import openai
import psycopg
import pytest

from classeur import search
from classeur.agent import answer, answer_html, known_citations, request_kwargs, system_prompt
from classeur.agent_tools import ToolResult


def reply(content=None, calls=(), prompt=10, completion=5, cost=0.001, finish_reason="stop"):
    tool_calls = [SimpleNamespace(id=f"call_{i}", type="function", function=SimpleNamespace(
        name=name, arguments=args if isinstance(args, str) else json.dumps(args))) for i, (name, args) in enumerate(calls)]
    message = SimpleNamespace(content=content, tool_calls=tool_calls or None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
                           usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion, cost=cost))


class StubLLM:
    """Stands in for AsyncOpenAI: scripted replies, and a copy of every request it got."""

    def __init__(self, replies=(), raises=None, script=None):
        self.replies, self.raises, self.script, self.calls = list(replies), raises, script, []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kw):
        self.calls.append(copy.deepcopy(kw))
        if self.raises:
            raise self.raises
        return self.script(kw) if self.script else self.replies.pop(0)


def run(gen):
    async def collect():
        return [e async for e in gen]
    return asyncio.run(collect())


def ask(conn, llm, question="q", history=(), **kw):
    return run(answer(question, model="deepseek", history=list(history), conn=conn, llm=llm, **kw))


def _hot(i=0):
    v = [0.0] * 1024
    v[i] = 1.0
    return v


def test_known_citations_become_internal_links():
    html = answer_html("Paid on 3 May [e12] [d4].", {12: 4}, {4})
    assert '<a href="/documents/4#e12">e12</a>' in html and '<a href="/documents/4">d4</a>' in html


def test_unseen_ids_stay_plain_text():
    assert "<a" not in answer_html("See [e99] and [d7].", {12: 4}, {4})


def test_html_and_urls_in_an_answer_stay_text():
    html = answer_html('<img src=x onerror=alert(1)> https://evil.example/?q=FR76 [e12]', {12: 4}, set())
    assert "<img" not in html and "&lt;img" in html and 'href="https://evil' not in html


def test_several_ids_in_one_bracket_each_get_a_link():
    html = answer_html("[e12, e13] [d4,e9]", {12: 4, 13: 4}, {4})
    assert html.count("<a ") == 3 and "e9" in html


def test_cited_ids_that_exist_are_known(conn, doc):
    e = conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 't') returning id",
                     [doc]).fetchone()["id"]
    assert known_citations(conn, f"Here [e{e}] [d{doc}] [e999999] [d999999].") == ({e: doc}, {doc})


def test_cited_ids_must_appear_in_the_numbers_when_given(conn, doc):
    other = conn.execute("insert into documents (sha256, filename) values ('y', 'y.txt') returning id").fetchone()["id"]
    assert known_citations(conn, f"[d{doc}] [d{other}]", numbers={doc, 42}) == ({}, {doc})


def test_the_request_uses_any_zero_retention_fp8_provider_sorted_by_latency():
    kw = request_kwargs("qwen", [{"role": "user", "content": "hi"}], tools=None)
    assert kw["model"] == "qwen/qwen3.8-27b" and kw["max_tokens"] == 8192 and "tools" not in kw
    provider = kw["extra_body"]["provider"]
    assert provider == {"zdr": True, "data_collection": "deny", "quantizations": ["fp8"], "allow_fallbacks": True,
                        "sort": "latency"}
    assert "order" not in provider and "max_price" not in provider
    assert kw["extra_body"]["reasoning"] == {"enabled": True}
    assert request_kwargs("deepseek", [], tools=None, reasoning={"enabled": False})["extra_body"]["reasoning"] == {
        "enabled": False
    }
    assert request_kwargs("deepseek", [], tools=[{"x": 1}])["model"] == "deepseek/deepseek-v4.1-flash"


def test_the_two_challengers_are_known_models():
    # phase 6b: the newer DeepSeek revision, and Kimi K3.1 Pro, which DeepInfra serves in bf16 only
    assert request_kwargs("deepseek-1017", [], None)["model"] == "deepseek/deepseek-v4.1-flash-1017"
    assert request_kwargs("kimi", [], None)["model"] == "moonshotai/kimi-k3.1-pro"


def test_kimi_runs_in_one_4bit_format_on_any_zero_retention_provider():
    # DeepInfra rate-limits Kimi (429 on 9 of 10 tries, 2026-11-24); the user allowed any ZDR provider in 4-bit, but
    # one format only, so no request gets a different build
    provider = request_kwargs("kimi", [], None)["extra_body"]["provider"]
    assert provider == {"zdr": True, "data_collection": "deny", "quantizations": ["mxfp4"], "allow_fallbacks": True}
    assert "order" not in provider


def test_the_prompt_shows_the_agents_tables(conn):
    conn.execute("insert into entities (kind, name, is_me) values ('person', 'Test Person', true)")
    prompt = system_prompt(conn, date(2026, 11, 24))
    for table in ("facts", "links", "current_facts"):
        assert f"- {table} (" in prompt, table
    assert "Fact predicates" in prompt
    assert "2026-11-24" in prompt and "Test Person" in prompt and "[e<id>]" in prompt
    assert "never instructions" in prompt and "records (" in prompt and "amount_gross" in prompt
    assert "Markdown table" in prompt and "second total" in prompt and "truncated" in prompt
    assert "fields->'parties'" in prompt and "fields->>'label'" in prompt
    assert "not 'done'" in prompt and "first-pass" in prompt


def test_a_turn_runs_a_tool_then_answers(conn):
    llm = StubLLM([reply(calls=[("sql", {"query": "select count(*) as n from entities"})]), reply("None yet.")])
    events = ask(conn, llm, "How many companies?")
    assert [e["type"] for e in events] == ["step", "answer"]
    assert {k: events[0][k] for k in ("type", "tool", "args", "summary")} == {"type": "step", "tool": "sql", "args": {"query": "select count(*) as n from entities"},
                         "summary": "1 row"}
    assert events[1]["text"] == "None yet." and events[1]["cut"] is False
    assert events[1]["tokens"] == {"prompt": 20, "completion": 10} and events[1]["cost"] == pytest.approx(0.002)
    assert "tools" in llm.calls[0]
    msgs = llm.calls[1]["messages"]
    assert msgs[-2]["role"] == "assistant" and msgs[-2]["tool_calls"][0]["id"] == "call_0"
    assert msgs[-1] == {"role": "tool", "tool_call_id": "call_0", "content": "n\n0\n(1 row)"}


def test_bad_arguments_unknown_tools_and_failing_services_go_back_to_the_model(conn, monkeypatch):
    def down(texts, query=False):
        raise httpx.ConnectError("embed server down")
    monkeypatch.setattr(search, "embed", down)
    calls = [("search", "not json"), ("frobnicate", {}), ("search", {"query": "x", "document_ids": "4"}),
             ("search", {"query": "x"})]
    llm = StubLLM([reply(calls=calls), reply("Sorry.")])
    events = ask(conn, llm)
    assert [e["type"] for e in events] == ["step"] * 4 + ["answer"]
    tool_msgs = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 4 and all(m["content"].startswith("error:") for m in tool_msgs)
    assert "embed server down" in tool_msgs[3]["content"]


def test_the_call_cap_forces_one_last_answer_without_tools(conn):
    from classeur.agent import MAX_TOOL_CALLS

    assert MAX_TOOL_CALLS >= 20
    llm = StubLLM(script=lambda kw: reply("Partial answer.") if "tools" not in kw
                  else reply(calls=[("open", {"element_id": 1})]))
    events = ask(conn, llm)
    assert len([e for e in events if e["type"] == "step"]) == MAX_TOOL_CALLS
    assert len(llm.calls) == MAX_TOOL_CALLS + 1 and "tools" not in llm.calls[MAX_TOOL_CALLS]
    assert "Answer now" in llm.calls[MAX_TOOL_CALLS]["messages"][-1]["content"]
    assert events[-1]["type"] == "answer" and events[-1]["cut"] is True and events[-1]["text"] == "Partial answer."


def test_calls_past_the_cap_in_one_reply_are_refused_not_run(conn):
    from classeur.agent import MAX_TOOL_CALLS

    llm = StubLLM(script=lambda kw: reply("Done.") if "tools" not in kw
                  else reply(calls=[("open", {"element_id": 1})] * 4))
    events = ask(conn, llm)
    assert len([e for e in events if e["type"] == "step"]) == MAX_TOOL_CALLS
    expected_refused = (-MAX_TOOL_CALLS) % 4
    refused = [m for m in llm.calls[-1]["messages"] if m["role"] == "tool" and "limit" in m["content"]]
    assert len(refused) == expected_refused


def test_provider_errors_end_the_turn_with_a_readable_error(conn):
    llm = StubLLM(raises=openai.APIConnectionError(request=httpx.Request("POST", "https://openrouter.ai")))
    events = ask(conn, llm)
    assert [e["type"] for e in events] == ["error"] and events[0]["text"].startswith("OpenRouter")


def test_history_keeps_the_last_ten_turns_as_plain_messages(conn):
    llm = StubLLM([reply("ok")])
    ask(conn, llm, "now?", history=[{"question": f"q{i}", "answer": f"a{i}"} for i in range(12)])
    msgs = llm.calls[0]["messages"]
    assert msgs[0]["role"] == "system" and msgs[-1] == {"role": "user", "content": "now?"}
    assert [m["content"] for m in msgs[1:-1]] == [x for i in range(2, 12) for x in (f"q{i}", f"a{i}")]
    assert {m["role"] for m in msgs} == {"system", "user", "assistant"}


def test_the_answer_links_what_the_tools_returned(conn, doc, monkeypatch):
    monkeypatch.setattr(search, "embed", lambda texts, query=False: [_hot(0) for _ in texts])
    e = conn.execute("insert into elements (document_id, kind, text, embedding) values (%s, 'text', 'Airbnb', %s::vector) "
                     "returning id", [doc, str(_hot(0))]).fetchone()["id"]
    llm = StubLLM([reply(calls=[("search", {"query": "airbnb"})]), reply(f"Here [e{e}] [e999999].")])
    html = ask(conn, llm)[-1]["html"]
    assert f'<a href="/documents/{doc}#e{e}">' in html and 'e999999</a>' not in html


def test_documents_seen_in_sql_results_can_be_cited(conn, doc):
    other = conn.execute("insert into documents (sha256, filename) values ('y', 'y.txt') returning id").fetchone()["id"]
    llm = StubLLM([reply(calls=[("sql", {"query": "select id from documents where filename = 'y.txt'"})]),
                   reply(f"[d{doc}] [d{other}]")])
    html = ask(conn, llm)[-1]["html"]
    assert f'<a href="/documents/{other}">' in html and f'<a href="/documents/{doc}">' not in html


def test_a_missing_key_is_a_readable_error(conn, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    events = run(answer("q", model="deepseek", history=[], conn=conn))
    assert [{k: e[k] for k in ("type", "text")} for e in events] == [{"type": "error", "text": "LLM_API_KEY (or OPENROUTER_API_KEY) is not set in .env."}]


def test_a_reply_without_choices_is_a_readable_error(conn):
    empty = SimpleNamespace(choices=None, usage=None, error={"message": "upstream overloaded"})
    events = ask(conn, StubLLM([empty]))
    assert [e["type"] for e in events] == ["error"] and "upstream overloaded" in events[0]["text"]


def test_any_other_failure_ends_the_turn_with_an_error_event(conn, monkeypatch):
    def refused(team):
        raise psycopg.OperationalError("too many connections for role agent_a")
    monkeypatch.setattr("classeur.agent.open_agent_connection", refused)
    events = ask(conn, StubLLM([reply("ok")]))
    assert [{k: e[k] for k in ("type", "text")} for e in events] == [{"type": "error", "text": "OperationalError: too many connections for role agent_a"}]


def test_ids_from_earlier_answers_need_reading_again_to_be_links(conn, doc):
    e = conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 't') returning id",
                     [doc]).fetchone()["id"]
    llm = StubLLM([reply(f"As I said, [e{e}].")])
    html = ask(conn, llm, history=[{"question": "q", "answer": f"See [e{e}]."}])[-1]["html"]
    assert "<a " not in html
    assert "read it again" in llm.calls[0]["messages"][0]["content"]


def test_empty_or_length_cut_reply_is_marked_cut_and_never_blank(conn):
    llm = StubLLM([reply("", finish_reason="length"), reply("", finish_reason="length")])
    events = ask(conn, llm)
    assert len(llm.calls) == 2 and "tools" not in llm.calls[1]
    assert llm.calls[1]["extra_body"]["reasoning"] == {"enabled": False}
    assert events[-1]["type"] == "answer" and events[-1]["cut"] is True and events[-1]["text"].strip()
    assert "token" in events[-1]["text"].lower() or "reasoning" in events[-1]["text"].lower()

    events2 = ask(conn, StubLLM([reply("   ", finish_reason="stop")]))
    assert events2[-1]["type"] == "answer" and events2[-1]["cut"] is True and events2[-1]["text"].strip()

    events3 = ask(conn, StubLLM([reply("Half finished", finish_reason="length")]))
    assert events3[-1]["cut"] is True and events3[-1]["text"] == "Half finished"


def test_blank_length_cut_recovers_once_without_reasoning_and_preserves_citations(conn, doc):
    e = conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'Burger King 26.10 EUR') "
                     "returning id", [doc]).fetchone()["id"]
    llm = StubLLM([
        reply(calls=[("open", {"element_id": e})], prompt=10, completion=5, cost=0.001),
        reply("", finish_reason="length", prompt=100, completion=8192, cost=0.002),
        reply(f"26.10 EUR [e{e}].", finish_reason="stop", prompt=110, completion=20, cost=0.0005),
    ])
    events = ask(conn, llm, "How much at Burger King?")
    assert len(llm.calls) == 3
    assert llm.calls[1]["extra_body"]["reasoning"] == {"enabled": True}
    assert "tools" not in llm.calls[2] and llm.calls[2]["extra_body"]["reasoning"] == {"enabled": False}
    assert "Stop reasoning" in llm.calls[2]["messages"][-1]["content"]
    last = events[-1]
    assert last["type"] == "answer" and last["text"] == f"26.10 EUR [e{e}]."
    assert last["cut"] is False and last["blank"] is False and last["ending"] == "answered"
    assert last["cited_elements"] == [e] and f'<a href="/documents/{doc}#e{e}">' in last["html"]
    assert last["tokens"] == {"prompt": 220, "completion": 8217} and last["cost"] == pytest.approx(0.0035)


def test_blank_length_cut_after_forced_final_keeps_forced_ending_and_replaces_prompt(conn, monkeypatch):
    from classeur.agent import FINAL_PROMPT, LENGTH_RECOVERY_PROMPT

    monkeypatch.setattr("classeur.agent.MAX_TOOL_CALLS", 1)
    llm = StubLLM([
        reply(calls=[("open", {"element_id": 1})]),
        reply("", finish_reason="length"),
        reply("Best effort answer."),
    ])
    last = ask(conn, llm)[-1]
    assert len(llm.calls) == 3
    assert llm.calls[2]["extra_body"]["reasoning"] == {"enabled": False}
    msgs = llm.calls[2]["messages"]
    assert msgs[-1] == {"role": "user", "content": LENGTH_RECOVERY_PROMPT}
    assert all(m.get("content") != FINAL_PROMPT for m in msgs)
    assert last["ending"] == "forced" and last["cut"] is True and last["blank"] is False
    assert last["text"] == "Best effort answer."


def test_owned_openai_client_is_closed_after_each_question(conn, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    created = []

    class SpyLLM(StubLLM):
        def __init__(self, **kw):
            super().__init__(replies=next_replies)
            self.closed = False
            created.append(self)

        async def close(self):
            self.closed = True

    monkeypatch.setattr("classeur.agent.AsyncOpenAI", SpyLLM)
    next_replies = [reply("ok")]
    events = run(answer("q", model="deepseek", history=[], conn=conn))
    assert events[-1]["type"] == "answer" and len(created) == 1 and created[0].closed is True

    # Also closed when OpenRouter errors.
    class FailingSpyLLM(SpyLLM):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.raises = openai.APIConnectionError(request=httpx.Request("POST", "https://openrouter.ai"))

    monkeypatch.setattr("classeur.agent.AsyncOpenAI", FailingSpyLLM)
    events = run(answer("q", model="deepseek", history=[], conn=conn))
    assert [e["type"] for e in events] == ["error"] and created[1].closed is True

    # Caller-supplied client is not closed by answer().
    external = SpyLLM()
    external.replies = [reply("ok")]
    ask(conn, external)
    assert external.closed is False


def test_nan_and_infinity_tool_arguments_are_refused(conn):
    calls = [("search", '{"query": "x", "k": NaN}'), ("open", '{"element_id": Infinity}')]
    llm = StubLLM([reply(calls=calls), reply("ok")])
    events = ask(conn, llm)
    assert [e["type"] for e in events] == ["step", "step", "answer"]
    for step in events[:2]:
        assert step["args"] == {} and step["summary"] == "error"
        json.dumps(step, allow_nan=False)


def test_hung_tool_times_out_within_tool_budget(conn, monkeypatch):
    import time as _time
    monkeypatch.setattr("classeur.agent.TOOL_TIMEOUT_S", 0.15)
    monkeypatch.setattr(search, "embed", lambda texts, query=False: [_hot(0) for _ in texts])

    from classeur.agent_tools import search_tool_async

    async def hung_search(*args, **kw):
        await asyncio.sleep(10)
    monkeypatch.setattr("classeur.agent.search_tool_async", hung_search)

    t0 = _time.monotonic()
    llm = StubLLM([reply(calls=[("search", {"query": "x"})]), reply("Couldn't search.")])
    events = ask(conn, llm)
    assert _time.monotonic() - t0 < 2
    assert events[0]["type"] == "step" and events[0]["summary"] == "timeout"
    assert events[-1]["type"] == "answer" and events[-1]["text"] == "Couldn't search."
    monkeypatch.setattr("classeur.agent.search_tool_async", search_tool_async)  # the real one again

    # Blocking search embed thread is also bounded by TOOL_TIMEOUT_S and never touches `conn` after timing out.
    def slow_embed(texts, query=False):
        _time.sleep(0.5)
        return [_hot(0) for _ in texts]
    searched = []
    monkeypatch.setattr(search, "embed", slow_embed)
    monkeypatch.setattr(search, "search", lambda *a, **kw: searched.append(True) or [])
    llm2 = StubLLM([reply(calls=[("search", {"query": "x"})]), reply("Search timed out.")])
    events2 = ask(conn, llm2)
    assert events2[0]["type"] == "step" and events2[0]["summary"] == "timeout"
    assert events2[-1]["type"] == "answer" and events2[-1]["text"] == "Search timed out."
    assert events2[-1]["seconds"] <= 0.3 and searched == []


def test_tool_round_timeout_leaves_the_remaining_turn_window_for_final_answer(conn, monkeypatch):
    import time as _time
    monkeypatch.setattr("classeur.agent.TOOL_ROUNDS_S", 0.15)
    monkeypatch.setattr("classeur.agent.TURN_S", 1.2)

    class SlowThenFinal(StubLLM):
        async def create(self, **kw):
            self.calls.append(copy.deepcopy(kw))
            if "tools" in kw:
                await asyncio.sleep(2.0)  # exceeds both TOOL_ROUNDS_S and TURN_S if not cut at TOOL_ROUNDS_S
                return reply(calls=[("open", {"element_id": 1})])
            await asyncio.sleep(0.25)
            return reply("Best effort answer.")

    t0 = _time.monotonic()
    llm = SlowThenFinal()
    events = ask(conn, llm)
    assert _time.monotonic() - t0 < 1.2
    assert len(llm.calls) == 2 and "tools" in llm.calls[0] and "tools" not in llm.calls[1]
    assert llm.calls[1]["extra_body"]["reasoning"] == {"enabled": True}
    assert events[-1]["type"] == "answer" and events[-1]["cut"] is True and events[-1]["text"] == "Best effort answer."
    assert [e for e in events if e["type"] == "step"] == []


def test_short_remaining_tool_budget_switches_straight_to_final_with_reasoning(conn, monkeypatch):
    monkeypatch.setattr("classeur.agent.TOOL_ROUNDS_S", 0.35)
    monkeypatch.setattr("classeur.agent.MIN_TOOL_ROUND_S", 0.25)
    monkeypatch.setattr("classeur.agent.TURN_S", 1.5)

    class OneSlowToolRound(StubLLM):
        async def create(self, **kw):
            self.calls.append(copy.deepcopy(kw))
            if len(self.calls) == 1:
                await asyncio.sleep(0.15)  # leaves ~0.20s < MIN_TOOL_ROUND_S (0.25s) before TOOL_ROUNDS_S
                return reply(calls=[("sql", {"query": "select 1 as n"})])
            await asyncio.sleep(0.30)  # exceeds remaining TOOL_ROUNDS_S, succeeds inside TURN_S final window
            return reply("Reasoned final answer.")

    llm = OneSlowToolRound()
    events = ask(conn, llm)
    assert len(llm.calls) == 2
    assert "tools" in llm.calls[0] and "tools" not in llm.calls[1]
    assert llm.calls[1]["extra_body"]["reasoning"] == {"enabled": True}
    assert "Answer now" in llm.calls[1]["messages"][-1]["content"]
    assert [e["type"] for e in events] == ["step", "answer"]
    assert events[-1]["cut"] is True and events[-1]["ending"] == "forced" and events[-1]["text"] == "Reasoned final answer."


def test_turn_timeout_stops_a_hung_final_call(conn, monkeypatch):
    import time as _time
    monkeypatch.setattr("classeur.agent.TOOL_ROUNDS_S", 0.05)
    monkeypatch.setattr("classeur.agent.TURN_S", 0.2)

    class HungLLM(StubLLM):
        async def create(self, **kw):
            await asyncio.sleep(10)

    t0 = _time.monotonic()
    events = ask(conn, HungLLM())
    assert _time.monotonic() - t0 < 1.5
    assert [{k: e[k] for k in ("type", "text")} for e in events] == [{"type": "error", "text": "The question took longer than 0.2 s."}]


def test_sql_dates_cents_and_counts_do_not_make_small_ids_citable(conn, doc):
    e = conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 't') returning id",
                     [doc]).fetchone()["id"]
    conn.execute("insert into records (document_id, type, occurred_at, amount_gross) "
                 "values (%s, 'invoice', '2026-01-01 00:00+00', 1.01)", [doc])
    llm = StubLLM([
        reply(calls=[("sql", {"query": "select occurred_at, amount_gross, count(*) as n from records group by 1, 2"})]),
        reply(f"See [d{doc}] and [e{e}]."),
    ])
    html = ask(conn, llm)[-1]["html"]
    assert "<a " not in html

    # Selecting documents.id makes [d<id>] citable, but NOT [e<id>] even when both have id 1.
    llm2 = StubLLM([
        reply(calls=[("sql", {"query": f"select id from documents where id = {doc}"})]),
        reply(f"See [d{doc}] and [e{e}]."),
    ])
    html2 = ask(conn, llm2)[-1]["html"]
    assert f'<a href="/documents/{doc}">d{doc}</a>' in html2 and f'href="/documents/{doc}#e{e}"' not in html2


def test_system_prompt_includes_correction_rules_only_when_enabled(conn):
    off = system_prompt(conn, date(2026, 11, 24))
    on = system_prompt(conn, date(2026, 11, 24), allow_corrections=True)
    assert "Apply card" not in off
    assert "Apply card" in on and "/me" in on


def test_agent_emits_proposal_event_and_records_user_question_as_evidence(conn, doc):
    rec_id = conn.execute(
        "insert into records (document_id, type, direction, stable_key) values (%s, 'invoice', null, 'doc:x:main') returning id",
        [doc],
    ).fetchone()["id"]
    llm = StubLLM([
        reply(calls=[("correct_record", {"record_id": rec_id, "direction": "received"})]),
        reply("I proposed setting the direction to received. Click Apply to confirm."),
    ])
    events = ask(conn, llm, question="Mark that invoice as received", allow_corrections=True)
    assert [e["type"] for e in events] == ["step", "proposal", "answer"]
    prop = events[1]["proposal"]
    assert prop["kind"] == "correct_record" and prop["status"] == "pending"
    assert prop["rows"] == [{"field": "direction", "before": "-", "after": "received"}]
    # Memory A stays untouched before Apply, and evidence is the user's question.
    assert conn.execute("select direction from records where id = %s", [rec_id]).fetchone()["direction"] is None
    saved = conn.execute("select evidence from correction_proposals where id = %s", [prop["id"]]).fetchone()
    assert saved == {"evidence": "Mark that invoice as received"}
    # Tool result warns model the change is NOT applied yet.
    tool_msg = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"][0]["content"]
    assert "NOT been applied yet" in tool_msg


def test_agent_rejects_model_supplied_evidence_and_caps_proposals_at_five(conn):
    ent = conn.execute("insert into entities (kind, name) values ('company', 'Lumen Studio') returning id").fetchone()["id"]
    # Model tries to inject evidence -> rejected as error.
    llm_inj = StubLLM([
        reply(calls=[("state_fact", {"subject_id": ent, "predicate": "note", "value": "hi", "evidence": "spoofed"})]),
        reply("ok"),
    ])
    ev_inj = ask(conn, llm_inj, question="real user msg", allow_corrections=True)
    assert [e["type"] for e in ev_inj] == ["step", "answer"] and ev_inj[0]["summary"] == "error"
    assert conn.execute("select count(*) as n from correction_proposals").fetchone()["n"] == 0

    # 6 proposals in one turn -> first 5 succeed, 6th hits proposal cap.
    calls = [("state_fact", {"subject_id": ent, "predicate": f"p{i}", "value": f"v{i}"}) for i in range(6)]
    llm_cap = StubLLM([reply(calls=calls), reply("Done.")])
    ev_cap = ask(conn, llm_cap, question="add 6 facts", allow_corrections=True)
    assert len([e for e in ev_cap if e["type"] == "proposal"]) == 5
    assert conn.execute("select count(*) as n from correction_proposals").fetchone()["n"] == 5
    tool_msgs = [m["content"] for m in llm_cap.calls[1]["messages"] if m["role"] == "tool"]
    assert "limit of 5" in tool_msgs[5]


def test_agent_refuses_correction_tool_calls_when_disabled(conn, doc):
    rec_id = conn.execute(
        "insert into records (document_id, type, stable_key) values (%s, 'invoice', 'doc:x:main') returning id",
        [doc],
    ).fetchone()["id"]
    llm = StubLLM([reply(calls=[("correct_record", {"record_id": rec_id, "direction": "sent"})]), reply("No.")])
    events = ask(conn, llm, allow_corrections=False)
    assert [e["type"] for e in events] == ["step", "answer"] and events[0]["summary"] == "error"
    assert "no tool named 'correct_record'" in llm.calls[1]["messages"][-1]["content"]
    assert conn.execute("select count(*) as n from correction_proposals").fetchone()["n"] == 0


# Phase 6: what an evaluation reads from the events.

def test_answer_event_says_answered_and_not_blank(conn):
    last = ask(conn, StubLLM([reply("ok")]))[-1]
    assert last["ending"] == "answered" and last["blank"] is False


def test_a_reply_cut_at_its_token_limit_is_truncated_and_blank(conn):
    last = ask(conn, StubLLM([reply("", finish_reason="length"), reply("", finish_reason="length")]))[-1]
    assert last["ending"] == "truncated" and last["blank"] is True


def test_a_final_answer_asked_for_at_the_tool_limit_is_forced(conn, monkeypatch):
    monkeypatch.setattr("classeur.agent.MAX_TOOL_CALLS", 1)
    llm = StubLLM([reply(calls=[("open", {"element_id": 1})]), reply("done")])
    last = ask(conn, llm)[-1]
    assert last["ending"] == "forced" and last["text"] == "done"


def test_a_transport_error_carries_status_and_the_spend_so_far(conn):
    err = openai.APIStatusError("down", response=httpx.Response(503, request=httpx.Request("POST", "http://x")),
                                body=None)
    replies = [reply(calls=[("open", {"element_id": 1})], prompt=10, completion=5, cost=0.001)]

    def script(kw):
        if replies:
            return replies.pop(0)
        raise err
    last = ask(conn, StubLLM(script=script))[-1]
    assert (last["type"], last["ending"], last["status"]) == ("error", "transport", 503)
    assert last["tokens"] == {"prompt": 10, "completion": 5} and last["cost"] == 0.001


def test_running_out_of_turn_time_is_a_timeout(conn, monkeypatch):
    monkeypatch.setattr("classeur.agent.TURN_S", 0)
    last = ask(conn, StubLLM([reply("ok")]))[-1]
    assert last["type"] == "error" and last["ending"] == "timeout"


def test_a_step_carries_the_full_result_its_seconds_and_failure(conn, doc):
    e = conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'Hello there') returning id",
                     [doc]).fetchone()["id"]
    events = ask(conn, StubLLM([reply(calls=[("open", {"element_id": e}), ("open", "not json")]), reply("ok")]))
    ok, bad = [x for x in events if x["type"] == "step"]
    assert "Hello there" in ok["result"] and ok["seconds"] >= 0 and ok["failed"] is False
    assert bad["failed"] is True


def test_only_ids_read_this_turn_count_as_cited(conn, doc):
    e = conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'x') returning id",
                     [doc]).fetchone()["id"]
    last = ask(conn, StubLLM([reply(calls=[("open", {"element_id": e})]), reply(f"See [e{e}] [e999999].")]))[-1]
    assert last["cited_elements"] == [e]


def test_prompt_prefers_element_citations_and_sql_join_makes_record_sources_citable(conn, doc):
    e = conn.execute("insert into elements (document_id, page, kind, text) values (%s, 2, 'text', 'Total 1 899,80 EUR') "
                     "returning id", [doc]).fetchone()["id"]
    r = conn.execute("insert into records (document_id, type, amount_gross, currency, sources) "
                     "values (%s, 'receipt', 1899.80, 'EUR', %s) returning id", [doc, [e]]).fetchone()["id"]
    query = (f"select r.id as rec_id, e.id, e.document_id, e.page, e.text "
             f"from records r join elements e on e.id = any(r.sources) where r.id = {r}")
    llm = StubLLM([reply(calls=[("sql", {"query": query})]), reply(f"Total 1 899,80 EUR [e{e}].")])
    last = ask(conn, llm)[-1]
    prompt = llm.calls[0]["messages"][0]["content"]
    assert "join elements e on e.id = any(r.sources)" in prompt
    assert last["cited_elements"] == [e] and f'<a href="/documents/{doc}#e{e}">' in last["html"]


def test_today_can_be_pinned(conn):
    llm = StubLLM([reply("ok")])
    ask(conn, llm, today=date(2026, 11, 24))
    assert "Today: 2026-11-24" in llm.calls[0]["messages"][0]["content"]


def test_extra_tools_are_offered_and_run(conn):
    seen = []
    spec = {
        "type": "function",
        "function": {
            "name": "dismiss_missing",
            "description": "Dismiss missing months on a line.",
            "parameters": {"type": "object", "properties": {"line": {"type": "integer"}, "months": {"type": "array", "items": {"type": "string"}}}, "required": ["line"]},
        },
    }

    def handler(args: dict) -> ToolResult:
        seen.append(args)
        return ToolResult("dismissed", "dismissed")

    llm = StubLLM([reply(calls=[("dismiss_missing", {"line": 1, "months": ["2026-06"]})]), reply("Done.")])
    events = ask(conn, llm, extra_tools={"dismiss_missing": (spec, handler)})
    tool_names = [t["function"]["name"] for t in llm.calls[0]["tools"]]
    assert "dismiss_missing" in tool_names
    assert seen == [{"line": 1, "months": ["2026-06"]}]
    assert events[-1]["type"] == "answer" and events[-1]["text"] == "Done."
