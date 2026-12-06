import json

import pytest

from tests.helpers import doc_with

STEP = {"type": "step", "tool": "sql", "args": {"query": "select 1"}, "summary": "1 row"}
ANSWER = {"type": "answer", "text": "Hi", "html": "Hi", "cut": False, "tokens": {"prompt": 10, "completion": 5},
          "cost": 0.001, "seconds": 1.0}


# What a guest's screen gets of ANSWER: which document each cited element is in, and neither tokens nor a price.
SHOWN = {"type": "answer", "text": "Hi", "html": "Hi", "cut": False, "seconds": 1.0, "element_documents": {},
         "document_names": {}}


@pytest.fixture
def fake_answer(monkeypatch):
    seen = {"events": [STEP, ANSWER]}

    async def fake(question, *, model, history, conn, **kw):
        seen.update(question=question, model=model, history=history)
        for event in seen["events"]:
            yield event

    monkeypatch.setattr("classeur.app.answer", fake)
    return seen


def ask(client, **body):
    return client.post("/api/chat", json={"question": "q", "model": "deepseek", "history": [], **body})


def test_a_question_streams_one_json_event_per_line(client, fake_answer):
    r = ask(client, question="Combien ?", model="qwen")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    assert [json.loads(line) for line in r.text.splitlines()] == [STEP, SHOWN]
    assert (fake_answer["question"], fake_answer["model"]) == ("Combien ?", "qwen")


def test_the_model_is_the_default_unless_the_screen_names_one(client, fake_answer):
    # the user's pick after phase 6b (2026-11-24): slightly more right answers than DeepSeek V4.1 Flash, 40% cheaper
    assert client.post("/api/chat", json={"question": "q"}).status_code == 200
    assert fake_answer["model"] == "deepseek-1017" == client.get("/api/session").json()["default_model"]
    assert client.get("/api/session").json()["models"]["deepseek-1017"] == "DeepSeek-V4.1-Flash-1017"


@pytest.mark.parametrize("body", [{"model": "gpt"}, {"question": ""}, {"question": "   "},
                                  {"question": "x" * 20001}])
def test_bad_input_is_refused(client, fake_answer, body):
    assert ask(client, **body).status_code == 422


def test_a_long_pasted_question_is_taken(client, fake_answer):
    assert ask(client, question="x" * 20000).status_code == 200


def test_history_is_reduced_to_question_answer_pairs(client, fake_answer):
    history = [{"question": f"q{i}", "answer": f"a{i}"} for i in range(9)]
    history += [{"question": "q9", "answer": "a9", "role": "system"}, {"question": "bad", "answer": 7},
                "not a turn", {"question": "q10", "answer": "y" * 9000}, {"question": "q11", "answer": "a11"}]
    ask(client, history=history)
    got = fake_answer["history"]
    assert [t["question"] for t in got] == [f"q{i}" for i in range(2, 12)]
    assert all(set(t) == {"question", "answer"} for t in got) and len(got[-2]["answer"]) == 8000


def test_an_agent_error_reaches_a_guest_as_one_plain_sentence_and_the_owner_in_full(client, owner_client, fake_answer,
                                                                                    capsys):
    raw = {"type": "error", "text": "OperationalError: too many connections for role agent_classeur_t1",
           "ending": "error"}
    fake_answer["events"] = [raw]
    r = ask(client)
    assert r.status_code == 200
    assert json.loads(r.text) == raw | {"text": "Something went wrong while answering. Please try again."}
    assert "too many connections" not in capsys.readouterr().out  # the log keeps the ending, not the text
    assert json.loads(ask(owner_client).text) == raw


def test_a_blank_answer_reaches_a_guest_as_plain_failure_and_the_owner_in_full(client, owner_client, fake_answer, capsys):
    raw = ANSWER | {
        "text": "(No answer: the model hit its reply token limit while reasoning.)",
        "html": "(No answer: the model hit its reply token limit while reasoning.)",
        "cut": True, "blank": True, "ending": "truncated",
    }
    fake_answer["events"] = [raw]
    guest = json.loads(ask(client).text)
    assert guest["blank"] is True
    assert guest["text"] == "Something went wrong while answering. Please try again."
    assert guest["html"] == guest["text"]
    assert "reply token limit" not in capsys.readouterr().out
    owner = json.loads(ask(owner_client).text)
    assert owner["text"] == raw["text"] and owner["blank"] is True


def test_a_guest_gets_no_raw_tool_output_and_no_price_and_the_owner_gets_both(client, owner_client, fake_answer):
    step = STEP | {"result": "error: column \"secret\" does not exist", "failed": True, "seconds": 0.1}
    fake_answer["events"] = [step, ANSWER]
    first, last = (json.loads(line) for line in ask(client).text.splitlines())
    assert first == {k: v for k, v in step.items() if k != "result"}
    assert last == SHOWN and "cost" not in last and "tokens" not in last
    assert [json.loads(line) for line in ask(owner_client).text.splitlines()] == [step, ANSWER | {"element_documents": {}, "document_names": {}}]


def test_citations_and_opened_elements_come_with_their_documents(client, conn, doc, fake_answer):
    conn.execute("update documents set filename = 'Quote.pdf' where id = %s", [doc])
    e1, e2 = (conn.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', 'x') returning id",
                           [doc]).fetchone()["id"] for _ in range(2))
    fake_answer["events"] = [
        {"type": "step", "tool": "open", "args": {"element_id": e1}, "summary": "1 element around e1"},
        ANSWER | {"text": f"See [e{e1}] and [e{e2}].", "cited_elements": [e1, e2], "cited_documents": [doc]}]
    opened, answered = (json.loads(line) for line in ask(client).text.splitlines())
    assert opened["document"] == {"id": doc, "filename": "Quote.pdf"}  # "Reading Quote.pdf"
    assert answered["element_documents"] == {str(e1): doc, str(e2): doc} and answered["cited_documents"] == [doc]
    assert answered["document_names"] == {str(doc): "Quote.pdf"}


def test_an_answer_names_the_documents_it_cites_and_never_another_teams(client, conn, conn2, fake_answer):
    mine, by_element = doc_with(conn, filename="Statement.csv"), doc_with(conn, "a line", filename="Quote.pdf")
    theirs = doc_with(conn2, "their line", filename="Secret.pdf")
    element = conn.execute("select id from elements where document_id = %s", [by_element]).fetchone()["id"]
    their_element = conn2.execute("select id from elements where document_id = %s", [theirs]).fetchone()["id"]
    fake_answer["events"] = [ANSWER | {"text": f"[d{mine}] [e{element}] [d{theirs}] [e{their_element}]",
                                       "cited_elements": [element, their_element], "cited_documents": [mine, theirs]}]
    answered = json.loads(ask(client).text)
    assert answered["document_names"] == {str(mine): "Statement.csv", str(by_element): "Quote.pdf"}
    assert answered["element_documents"] == {str(element): by_element}


def test_cross_site_posts_are_refused(client, fake_answer):
    r = client.post("/api/chat", json={"question": "q", "model": "deepseek", "history": []},
                    headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_stream_refuses_non_finite_json(client, fake_answer):
    fake_answer["events"] = [{"type": "step", "tool": "open", "args": {"k": float("nan")}, "summary": "ok"}]
    with pytest.raises(ValueError):
        ask(client)


def test_chat_streams_proposal_events_alongside_steps_and_answer(client, fake_answer):
    proposal = {"type": "proposal", "proposal": {
        "id": 7, "kind": "correct_record", "status": "pending", "title": "Correct invoice on doc.pdf",
        "links": [{"label": "doc.pdf", "href": "/documents/1"}],
        "rows": [{"field": "direction", "before": "-", "after": "received"}],
        "note": None, "counts": None,
    }}
    fake_answer["events"] = [STEP, proposal, ANSWER]
    r = ask(client, question="Fix direction")
    assert r.status_code == 200
    assert [json.loads(line) for line in r.text.splitlines()] == [STEP, proposal, SHOWN]
