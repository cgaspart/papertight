import json
from decimal import Decimal

import pytest
from psycopg.types.json import Jsonb

from classeur.eval_marks import amounts, citation_level, export_for_marking, import_marks, score_code, ungrounded
from tests.helpers import eval_row


@pytest.fixture
def conn(admin):
    """The owner's tools run as the superuser: ocr_runs and eval_runs are not the app's to read."""
    return admin


KEY = [{"id": 1, "question": "q1", "expected": "e1", "source": {"document_id": 1, "page": 1}},
       {"id": 2, "question": "q2", "expected": "e2", "source": {"document_id": 1, "page": 1}}]


def test_amounts_read_english_french_and_narrow_space_figures():
    assert amounts("3,208.45 EUR plus 2,450.00 CNY") == {Decimal("3208.45"), Decimal("2450.00")}
    assert amounts("3 208,45 €") == amounts("3 208,45 €") == {Decimal("3208.45")}


def test_dates_and_whole_numbers_are_not_amounts():
    assert amounts("on 2026-10-12, invoice 0000000018, 7 invoices, 2026.10.12") == set()


def test_an_amount_missing_from_every_tool_result_is_ungrounded():
    assert ungrounded("512.34 EUR, last one 48.10", ["sum 512.3400", "48.10"]) == 0
    assert ungrounded("512.34 EUR, last one 48.10", ["48.10"]) == 1


def _element(conn, doc, page=None, row=None):
    return conn.execute("insert into elements (document_id, kind, text, page, locator) values (%s, 'text', 't', %s, %s) "
                        "returning id", [doc, page, Jsonb({"row": row}) if row else None]).fetchone()["id"]


def test_citation_levels(conn, doc):
    other = conn.execute("insert into documents (sha256, filename) values ('y', 'y') returning id").fetchone()["id"]
    entry = {"source": {"document_id": doc, "page": 2}, "also": [other]}
    assert citation_level(conn, [_element(conn, doc, page=2)], [], entry) == "exact"
    assert citation_level(conn, [_element(conn, doc, page=3)], [], entry) == "document"
    assert citation_level(conn, [], [other], entry) == "document"
    assert citation_level(conn, [], [], entry) == "none"
    csv = {"source": {"document_id": doc, "row": 12}}
    assert citation_level(conn, [_element(conn, doc, row=12)], [], csv) == "exact"


def test_export_is_blind_and_grouped_by_question(conn, tmp_path):
    for q in (2, 1):
        for m in ("a", "b"):
            eval_row(conn, question_id=q, memory=m)
    n = export_for_marking(conn, "r", KEY, tmp_path / "m.jsonl", seed=1)
    lines = [json.loads(line) for line in (tmp_path / "m.jsonl").read_text().splitlines()]
    assert n == 4 and [line["question_id"] for line in lines] == [1, 1, 2, 2]
    assert all(set(line) == {"token", "question_id", "question", "expected", "answer"} for line in lines)
    assert "deepseek" not in (tmp_path / "m.jsonl").read_text()


def test_import_writes_marks_and_refuses_unknown_tokens(conn, tmp_path):
    eval_row(conn, question_id=1, memory="a")
    eval_row(conn, question_id=1, memory="b")
    export_for_marking(conn, "r", KEY, tmp_path / "m.jsonl", seed=1)
    tokens = [json.loads(line)["token"] for line in (tmp_path / "m.jsonl").read_text().splitlines()]
    marks = tmp_path / "marks.jsonl"
    marks.write_text(json.dumps({"token": tokens[0], "correct": True, "contradicts": False, "reason": "exact"}) + "\n"
                     + json.dumps({"token": tokens[1], "correct": False, "contradicts": True, "reason": "two amounts"})
                     + "\n")
    assert import_marks(conn, marks) == 2
    rows = conn.execute("select correct, contradicts, mark_reason, marked_at from eval_runs order by correct").fetchall()
    assert [(r["correct"], r["contradicts"], r["mark_reason"]) for r in rows] == [
        (False, True, "two amounts"), (True, False, "exact")]
    assert all(r["marked_at"] for r in rows)
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"token": "nope", "correct": true, "contradicts": false, "reason": "r"}\n')
    with pytest.raises(ValueError):
        import_marks(conn, bad)


def test_score_code_marks_turns_without_an_answer_wrong(conn):
    eval_row(conn, question_id=1, answer=None, ending="timeout")
    score_code(conn, "r", KEY)
    row = conn.execute("select correct, mark_reason, citation from eval_runs").fetchone()
    assert row == {"correct": False, "mark_reason": "no answer (timeout)", "citation": "none"}
