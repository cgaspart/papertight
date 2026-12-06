import time

from classeur.extract_check import score, time_extraction
from classeur.identity import save_me
from classeur.resolve import resolve_all
from tests.helpers import ME, extracted, invoice_answer

LUMEN = {"name": "Lumen Studio SAS"}
US = {"name": "Atelier Exemple SARL"}


def test_score_counts_right_fields_and_names_the_misses(conn):
    save_me(conn, ME)
    first = extracted(conn, invoice_answer(LUMEN, US))
    second = extracted(conn, invoice_answer(LUMEN, US, number="F-2"))
    resolve_all(conn)
    result = score(conn, [{"document_id": first, "direction": "received", "counterparty": "LUMEN STUDIO",
                           "gross": 1234.56, "currency": "EUR", "date": "2026-11-20"},
                          {"document_id": second, "direction": "sent"}])
    assert result["direction"] == {"right": 1, "checked": 2, "missed": [second]}
    assert result["counterparty"] == {"right": 1, "checked": 1, "missed": []}  # compared without case or legal form
    assert set(result) == {"direction", "counterparty", "gross", "currency", "date"}  # keys left out aren't checked


def test_timing_sends_every_request_and_reports_the_rate():
    def complete(body):
        time.sleep(0.01)
        return {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
    result = time_extraction(complete, [{"n": i} for i in range(3)], concurrency=2)
    assert (result["documents"], result["prompt_tokens"], result["completion_tokens"]) == (3, 300, 150)
    assert result["per_minute"] > 0
