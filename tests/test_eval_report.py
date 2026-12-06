from datetime import UTC, datetime

import pytest
from psycopg.types.json import Jsonb

from classeur.eval_report import failures_markdown, grid, long_doc, long_doc_flags, render, summarize
from tests.helpers import eval_row


@pytest.fixture
def conn(admin):
    """The owner's tools run as the superuser: ocr_runs and eval_runs are not the app's to read."""
    return admin


KEY = [{"id": 1, "tag": "records", "long_doc": False, "source": {"document_id": 6}, "also": [39], "question": "q1",
        "expected": "e1"},
       {"id": 2, "tag": "report-known", "long_doc": False, "source": {"document_id": 7}, "question": "q2",
        "expected": "e2"}]


def _four_rows(conn):  # A · DeepSeek: q1 ✓✓, q2 ✗ (contradicts) then ✓, over passes 1 and 2
    step = Jsonb([{"tool": "sql", "args": {}, "result": "", "seconds": 0.1, "failed": False}])
    for p, q, ok, contra, s in [(1, 1, True, False, 1), (2, 1, True, False, 2), (1, 2, False, True, 3),
                                (2, 2, True, False, 4)]:
        eval_row(conn, **{"pass": p}, question_id=q, correct=ok, contradicts=contra, seconds=s, cost=0.002, steps=step,
                 mark_reason="states a second amount" if not ok else "exact", marked_at=datetime.now(UTC),
                 citation="exact", ungrounded=0)


def test_long_doc_counts_also():
    assert long_doc(KEY[0]) and not long_doc(KEY[1]) and long_doc_flags(KEY) == [1]


def test_summary_counts_passes_leniency_known_and_spread(conn):
    _four_rows(conn)
    s = summarize(conn, "r", KEY)["A · DeepSeek"]
    assert s["right"] == [1, 2] and s["mean"] == 1.5 and s["lenient_mean"] == 2.0
    assert s["without_known_mean"] == 1.0 and s["long_doc_mean"] == 1.0 and s["long_doc_n"] == 1
    assert s["spread"] == 1 and s["unmarked"] == 0 and s["cost_per_answer"] == pytest.approx(0.002)
    assert s["citations"] == {"exact": 4, "document": 0, "none": 0} and s["endings"]["answered"] == 4
    assert s["tool_calls_per_answer"] == 1.0 and s["seconds_median"] == 2.5


def test_grid_shows_marks_in_pass_order(conn):
    _four_rows(conn)
    assert grid(conn, "r")[2]["A · DeepSeek"] == "✗✓"


def test_the_rendered_report_holds_numbers_and_ids_only(conn):
    _four_rows(conn)
    md = render(summarize(conn, "r", KEY), grid(conn, "r"), long_doc_flags(KEY))
    assert "A · DeepSeek" in md and "q1" not in md and "e1" not in md and "1.5" in md


def test_failures_list_only_wrong_answers_with_reasons(conn):
    _four_rows(conn)
    md = failures_markdown(conn, "r", KEY)
    assert "e2" in md and "states a second amount" in md and "q1" not in md


def test_summary_gives_every_count_per_pass_and_the_spend(conn):
    _four_rows(conn)
    s = summarize(conn, "r", KEY)["A · DeepSeek"]
    assert (s["lenient"], s["without_known"], s["long_doc"]) == ([2, 2], [1, 1], [1, 1])
    assert s["cost_total"] == pytest.approx(0.008)


def test_the_report_shows_per_pass_counts_and_the_total_spend(conn):
    _four_rows(conn)
    md = render(summarize(conn, "r", KEY), grid(conn, "r"), long_doc_flags(KEY))
    assert "2 / 2 (mean 2.00)" in md and "Total spend: $0.0080" in md
