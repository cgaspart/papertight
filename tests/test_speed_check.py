import pytest

from classeur.speed_check import measure


def test_time_to_first_token_counts_reasoning_and_speed_counts_after_it():
    events = [(1.0, {"choices": [{"delta": {"reasoning": "Let me"}}]}),
              (1.5, {"choices": [{"delta": {"content": "Invoices"}}]}),
              (3.0, {"choices": [], "usage": {"completion_tokens": 200, "cost": 0.0004}})]
    m = measure(events, t0=0.5)
    assert m["ttft"] == pytest.approx(0.5) and m["ttfa"] == pytest.approx(1.0) and m["seconds"] == pytest.approx(2.5)
    assert m["tps"] == pytest.approx(100.0) and m["completion"] == 200 and m["cost"] == 0.0004


def test_a_reply_without_tokens_has_no_speed():
    m = measure([(2.0, {"choices": [], "usage": {"completion_tokens": 0}})], t0=1.0)
    assert m["ttft"] is None and m["tps"] is None and m["seconds"] == pytest.approx(1.0)
