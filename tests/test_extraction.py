import json
from datetime import date
from pathlib import Path

import pytest

from classeur.extraction import (SCHEMA, SYSTEM_PROMPT, build_messages, count_tokens, extract_document,
                                 needs_extraction, queue_extraction, request_body)
from classeur.identity import save_me
from classeur.store import get_document, set_document
from tests.helpers import doc_with

FIXTURES = Path(__file__).parent / "fixtures"
TODAY = date(2026, 11, 23)
INVOICE = ("FACTURE N° F-2026-117, 20/11/2026", "Lumen Studio SAS · SIRET 123 456 789 00012",
           "Client : Atelier Exemple", "Total TTC 1 234,56 €", "Échéance : 15/12/2026")


def test_the_prompt_lists_elements_with_ids_who_i_am_and_what_is_in_use(conn):
    save_me(conn, [{"kind": "company", "name": "Atelier Exemple SARL", "aliases": [], "identifiers": {"siren": "987654321"}}])
    doc = doc_with(conn, "FACTURE N° F-2026-117", "Total TTC 1 234,56 €\nÉchéance 15/12/2026")
    conn.execute("insert into records (document_id, type) values (%s, 'invoice')", [doc])
    messages, cut = build_messages(conn, doc, today=TODAY)
    user = messages[1]["content"]
    assert not cut and messages[0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert "Today: 2026-11-23" in user and "- company Atelier Exemple SARL · siren 987654321" in user
    assert "#1 [paragraph p1] FACTURE N° F-2026-117" in user
    assert "#2 [paragraph p1] Total TTC 1 234,56 € / Échéance 15/12/2026" in user
    assert "Record types already in use: invoice" in user and "Fact predicates already in use: none yet" in user


def _prompt_without_elements(conn) -> int:
    """Tokens of the prompt before its first element: a budget has to cover these first."""
    messages, _ = build_messages(conn, doc_with(conn), today=TODAY)
    return sum(count_tokens(m["content"]) for m in messages)


def test_a_long_document_is_cut_at_the_budget_and_says_so(conn):
    doc = doc_with(conn, "1" * 60, "2" * 60)  # Qwen reads each digit as a token: about 68 tokens a line
    messages, cut = build_messages(conn, doc, today=TODAY, budget=_prompt_without_elements(conn) + 100)
    assert cut and "2" * 60 not in messages[1]["content"]
    assert messages[1]["content"].endswith("[cut: the rest of the document was not read]")


def test_table_padding_is_collapsed_so_it_does_not_use_up_the_budget(conn):
    # Docling pads table cells with spaces: the IB statement #41 is 116k characters raw and 48k without the padding,
    # and the padding made memory A stop reading it at 60k.
    table = "| Date" + " " * 200 + "| Montant   |  \n  | 03/09" + " " * 200 + "| -1 440,00 |"
    messages, cut = build_messages(conn, doc_with(conn, table), today=TODAY, budget=_prompt_without_elements(conn) + 100)
    assert not cut
    assert "[paragraph p1] | Date | Montant | / | 03/09 | -1 440,00 |\n" in messages[1]["content"] + "\n"


def test_the_request_asks_openrouter_for_strict_schema_without_thinking():
    from classeur.agent import PROVIDER
    from classeur.extraction import MAX_OUTPUT_TOKENS, MODEL, PROVIDER_STRICT

    body = request_body([{"role": "user", "content": "x"}])
    assert (body["model"], body["max_tokens"]) == (MODEL, MAX_OUTPUT_TOKENS) == ("deepseek/deepseek-v4.1-flash-1017", 8_192)
    assert body["response_format"]["json_schema"]["schema"] is SCHEMA
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["provider"] == PROVIDER_STRICT == {**PROVIDER, "require_parameters": True}
    assert body["reasoning"] == {"enabled": False} and body["temperature"] == 0.0
    assert body["usage"] == {"include": True}
    low = request_body([], "low")
    assert low["reasoning"] == {"effort": "low"} and "temperature" not in low


def test_an_invoice_with_null_amounts_retries_once_with_low_reasoning(conn):
    doc = doc_with(conn, *INVOICE)
    good = json.loads((FIXTURES / "qwen_extraction_reply.json").read_text()) | {"model": "deepseek/deepseek-v4.1-flash-1017"}
    dropped = json.loads(good["choices"][0]["message"]["content"]) | {"amounts": None}
    bad = {"model": "deepseek/deepseek-v4.1-flash-1017",
           "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(dropped)}}],
           "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
    sent = []

    def complete(body):
        sent.append(body)
        return bad if len(sent) == 1 else good

    out = extract_document(conn, doc, complete, today=TODAY)
    assert len(sent) == 2
    assert sent[0]["reasoning"] == {"enabled": False} and sent[1]["reasoning"] == {"effort": "low"}
    assert out["amounts"]["gross"] == 1234.56
    assert get_document(conn, doc)["extraction"]["reasoning"] == "low"


def test_the_answer_is_stored_with_how_it_was_asked(conn):
    doc = doc_with(conn, *INVOICE)
    reply = json.loads((FIXTURES / "qwen_extraction_reply.json").read_text())
    out = extract_document(conn, doc, lambda body: reply, today=TODAY)
    stored = get_document(conn, doc)["extraction"]
    assert out["type"] == "invoice" and stored["output"] == out
    assert (stored["model"], stored["reasoning"], stored["truncated"]) == ("qwen3.8-27b", "off", False)
    assert stored["usage"]["completion_tokens"] == 236


@pytest.mark.parametrize("finish, content, error", [("length", '{"type": "inv', "cut at 8192 tokens"),
                                                    ("stop", "not json", "not JSON"),
                                                    ("stop", '{"type": "invoice"}', "missing")])
def test_a_bad_answer_fails_without_storing_anything(conn, finish, content, error):  # Review Focus 4
    doc = doc_with(conn, "x")
    reply = {"choices": [{"finish_reason": finish, "message": {"content": content}}]}
    with pytest.raises(RuntimeError, match=error):
        extract_document(conn, doc, lambda body: reply, today=TODAY)
    assert get_document(conn, doc)["extraction"] is None


def test_bulk_mail_and_empty_documents_are_not_extracted(conn):
    assert needs_extraction({"parsed": {"bulk": True}}, 3) is False
    assert needs_extraction({"parsed": None}, 0) is False
    assert needs_extraction({"parsed": {}}, 5) is True
    doc = doc_with(conn, "x")
    assert queue_extraction(conn, doc) == "extracting" and get_document(conn, doc)["status"] == "extracting"
    assert conn.execute("select stage from jobs where document_id = %s", [doc]).fetchone() == {"stage": "extract"}


def test_queueing_again_clears_the_last_failure(conn):
    doc = doc_with(conn, "x")
    set_document(conn, doc, status="failed", error="RuntimeError: The answer was cut at 12000 tokens")
    queue_extraction(conn, doc)
    assert get_document(conn, doc)["error"] is None


def test_a_long_run_of_non_breaking_spaces_is_collapsed_in_linear_time():
    # Review finding: `\s*\n\s*` rescanned a whitespace run from every start when no newline followed (quadratic)
    import time

    from classeur.extraction import one_line
    text = "Total" + " " * 60_000 + "1 234,56 €\n  Échéance"
    t0 = time.perf_counter()
    out = one_line(text)
    assert time.perf_counter() - t0 < 0.5
    assert out == "Total" + " " * 60_000 + "1 234,56 € / Échéance"


def test_a_number_dense_document_is_cut_by_tokens_not_characters(conn):
    # Review finding: since the padding fix, 60,000 collapsed characters can be ~32,000 tokens, more than the window
    # leaves next to the 12,000-token answer. Qwen reads each digit as a token.
    from classeur.extraction import PROMPT_BUDGET_TOKENS, count_tokens
    doc = doc_with(conn, *["1234567890" * 100] * 30)  # 30,000 characters, about 30,000 tokens
    messages, cut = build_messages(conn, doc, today=TODAY)
    assert cut
    assert sum(count_tokens(m["content"]) for m in messages) <= PROMPT_BUDGET_TOKENS + 20  # + the cut notice


def test_an_answer_cut_at_the_cap_is_asked_again_with_half_the_document(conn):
    # Review finding: a long statement whose answer outgrows 12,000 tokens failed outright instead of being cut
    from classeur.extraction import CUT
    doc = doc_with(conn, *["1234567890" * 100] * 15)  # about 15,000 tokens: whole at first, cut at half
    good = json.loads((FIXTURES / "qwen_extraction_reply.json").read_text())
    sent = []

    def complete(body):
        sent.append(body)
        return {"choices": [{"finish_reason": "length", "message": {"content": '{"type": "bank_st'}}]} if len(sent) == 1 else good

    extract_document(conn, doc, complete, today=TODAY)
    assert len(sent) == 2
    assert CUT not in sent[0]["messages"][1]["content"] and CUT in sent[1]["messages"][1]["content"]
    assert get_document(conn, doc)["extraction"]["truncated"] is True


def test_the_stored_model_name_comes_from_the_reply(conn):
    # phase 6 re-reads through OpenRouter: the stored name must say which model answered, not the vLLM alias
    doc = doc_with(conn, *INVOICE)
    reply = json.loads((FIXTURES / "qwen_extraction_reply.json").read_text()) | {"model": "deepseek/deepseek-v4.1-flash"}
    extract_document(conn, doc, lambda body: reply, today=TODAY)
    assert get_document(conn, doc)["extraction"]["model"] == "deepseek/deepseek-v4.1-flash"


def test_long_document_extraction_samples_head_key_middle_and_tail_within_budget(conn):
    from classeur.extraction import CUT, count_tokens

    parts = [
        "HOTEL LEASE AGREEMENT between Alpha Lessor LP and Beta Lessee LP",
        *[f"Boilerplate clause {i}: " + ("standard covenant wording " * 14) for i in range(25)],
        "ARTICLE 16 TERMINATION. Performance Test: RevPAR Penetration Index below 85% for two consecutive years.",
        *[f"More filler paragraph {i}: " + ("general property condition wording " * 14) for i in range(25)],
        "SCHEDULE 3.1(a) BASE RENT: $1,033,403.00 per annum",
    ]
    doc = doc_with(conn, *parts)
    budget = _prompt_without_elements(conn) + 900
    messages, cut = build_messages(conn, doc, today=TODAY, budget=budget)
    user = messages[1]["content"]
    assert cut is True
    assert sum(count_tokens(m["content"]) for m in messages) <= budget + 40
    assert "Alpha Lessor LP" in user
    assert "ARTICLE 16 TERMINATION" in user
    assert "$1,033,403.00" in user
    assert CUT in user


def test_multi_sheet_workbook_extraction_covers_every_sheet_and_totals_within_budget(conn):
    from psycopg.types.json import Jsonb
    from classeur.extraction import count_tokens

    doc = conn.execute("insert into documents (sha256, filename, kind) values ('wb1', 'pnl.xlsx', 'xlsx') returning id").fetchone()["id"]
    rows = [
        ("Summary_PnL", 1, "header", "Line Item | YTD Actual | YTD Budget"),
        ("Summary_PnL", 2, "row", "Line Item: NOI | YTD Actual: 8422689.18 | YTD Budget: 7626100"),
        ("GL_Detail", 1, "header", "Posting_ID | Vendor | Amount_USD | Notes"),
        *[("GL_Detail", r, "row", f"Posting_ID: GL-{r:04d} | Vendor: Routine Vendor {r} | Amount_USD: 1500.00 | Notes: Regular monthly accrual line")
          for r in range(2, 65)],
        ("GL_Detail", 65, "row", "Posting_ID: GRAND TOTAL | Amount_USD: 9310249.63 (=SUM(C2:C64))"),
        ("Service_Contracts", 1, "header", "Contract_ID | Vendor | Annual_Fee_USD"),
        ("Service_Contracts", 2, "row", "Contract_ID: SVC-001 | Vendor: KONE Elevators | Annual_Fee_USD: 54000"),
    ]
    for sheet, rno, kind, text in rows:
        conn.execute(
            "insert into elements (document_id, kind, text, locator) values (%s, %s, %s, %s)",
            [doc, kind, text, Jsonb({"sheet": sheet, "row": rno})],
        )

    budget = _prompt_without_elements(conn) + 900
    messages, cut = build_messages(conn, doc, today=TODAY, budget=budget)
    user = messages[1]["content"]
    assert cut is True
    assert sum(count_tokens(m["content"]) for m in messages) <= budget + 40
    assert "8422689.18" in user
    assert "GRAND TOTAL" in user
    assert "KONE Elevators" in user


@pytest.mark.parametrize("text, printed", [
    ("Total CAD 1,200", True), ("Summa 1 200,00 SEK", True), ("合計 ¥120,000", True), ("Total ₹ 4,500", True),
    ("Net à payer 250,00 €", True), ("12 RUE DE LA PAIX, 75002 PARIS", False), ("Merci de votre visite", False)])
def test_an_amount_printed_in_any_currency_asks_for_a_second_reading(text, printed):
    from classeur.extraction import _needs_amount_retry
    assert _needs_amount_retry({"type": "invoice", "amounts": None}, text) is printed


def test_facts_schema_asks_for_title_and_description_in_document_context():
    assert "summary_fr" in SCHEMA["properties"] and "summary_fr" in SCHEMA["required"]
    fact_schema = SCHEMA["properties"]["facts"]["items"]
    assert {"subject", "predicate", "object", "title", "description", "fr", "happens_at", "ref"} == set(fact_schema["properties"])
    assert set(fact_schema["required"]) == set(fact_schema["properties"])
    assert set(fact_schema["properties"]["fr"]["properties"]) == {"title", "description"}
    assert "never a bare date" in SYSTEM_PROMPT and "description:" in SYSTEM_PROMPT and "from parties" in SYSTEM_PROMPT
    assert "summary_fr:" in SYSTEM_PROMPT and "fr:" in SYSTEM_PROMPT


def test_non_statement_bank_lines_are_stripped_during_sanitization():
    from classeur.extraction import _sanitize_output

    receipt = {"type": "receipt", "bank_lines": [{"date": "2026-11-22", "amount": -124.41, "currency": "EUR", "label": "VISA 8094"}]}
    stmt = {"type": "bank_statement", "bank_lines": [{"date": "2026-11-22", "amount": -124.41, "currency": "EUR", "label": "POS AIRBNB"}]}
    assert _sanitize_output(receipt)["bank_lines"] == []
    assert len(_sanitize_output(stmt)["bank_lines"]) == 1


def test_amount_issues_catch_discount_inversion_and_broken_sums():
    from classeur.extraction import _amount_issues

    # Discounted SaaS invoice: pre-discount subtotal (129) put in net, paid (75) in gross.
    assert _amount_issues({"type": "invoice", "amounts": {"net": 129, "tax": None, "gross": 75, "currency": "USD"}}, "Total $75")
    # Travel receipt: base fare (99.54) + tax (107.64) != gross (243.46).
    assert _amount_issues({"type": "receipt", "amounts": {"net": 99.54, "tax": 107.64, "gross": 243.46, "currency": "EUR"}}, "Total 243.46 EUR")
    # Clean invoices pass, including null net when non-tax fees are separate.
    assert _amount_issues({"type": "invoice", "amounts": {"net": 100, "tax": 20, "gross": 120, "currency": "EUR"}}, "Total 120 EUR") == []
    assert _amount_issues({"type": "receipt", "amounts": {"net": None, "tax": 107.64, "gross": 243.46, "currency": "EUR"}}, "Total 243.46 EUR") == []


def test_statement_issues_catch_shifted_and_merged_rows_without_false_positives():
    from classeur.extraction import _statement_issues

    corrupted = {
        "type": "bank_statement",
        "fields": {"opening_balance": 1000.0, "closing_balance": 800.0},
        "bank_lines": [
            {"date": "2026-11-16", "amount": -0.95, "currency": "EUR",
             "label": "КМР РЕФ. 930417949 ТАКСА ЗА ПРЕВОД Транзакция с Карли. ПОС плащане 90.00 EUR EDXBFXTP ANTHROPIC* CLAUDE SUB 16.11.2026"},
            {"date": "2026-11-16", "amount": -90.0, "currency": "EUR",
             "label": "Транзакция с Карли. ПОС плащане 25.00 USD RD29HVLS VAST.AI* MQ5QSI6 VAST.AI 21.11.2026"},
            {"date": "2026-11-21", "amount": -22.82, "currency": "EUR",
             "label": "Транзакция с Карли. ПОС плащане 25.00 USD RD29HVLS VAST.AI* MQ5QSI6 VAST.AI 21.11.2026"},
        ],
    }
    issues = _statement_issues(corrupted)
    assert any("quotes next row's amount" in i for i in issues)
    assert any("share the exact same label" in i for i in issues)
    assert any("prints next row's date" in i for i in issues)
    assert any("bank_lines sum mismatch" in i for i in issues)

    clean = {
        "type": "bank_statement",
        "fields": {"opening_balance": 1000.0, "closing_balance": 1076.06},
        "bank_lines": [
            {"date": "2026-10-30", "amount": 92.99, "currency": "EUR",
             "label": "Original credit 92.99 EUR ANTTripcom Luxembourg"},
            {"date": "2026-10-30", "amount": -0.93, "currency": "EUR",
             "label": "Такса Credit refund 92.99 EUR ANTTripcom Luxembourg"},
            {"date": "2026-11-02", "amount": -16.0, "currency": "EUR",
             "label": "МЕСЕЧНА ТАКСА РС"},
        ],
    }
    assert _statement_issues(clean) == []


def test_a_shifted_statement_retries_with_medium_reasoning_and_feedback(conn):
    doc = doc_with(conn, "16.11.2026 -0.95 TAXA", "16.11.2026 -90.00 ANTHROPIC", "21.11.2026 -22.82 VAST.AI")
    base = {"type": "bank_statement", "occurred_at": "2026-11-30", "summary": "Nov", "summary_fr": "Nov",
            "parties": [], "amounts": None, "fields": {}, "facts": [], "links": []}
    bad = base | {"bank_lines": [
        {"date": "2026-11-16", "amount": -90.0, "currency": "EUR",
         "label": "POS 25.00 USD RD29HVLS VAST.AI* MQ5QSI6 VAST.AI 21.11.2026", "ref": None},
        {"date": "2026-11-21", "amount": -22.82, "currency": "EUR",
         "label": "POS 25.00 USD RD29HVLS VAST.AI* MQ5QSI6 VAST.AI 21.11.2026", "ref": None},
    ]}
    fixed = base | {"bank_lines": [
        {"date": "2026-11-16", "amount": -90.0, "currency": "EUR", "label": "POS 90.00 EUR ANTHROPIC 16.11.2026", "ref": None},
        {"date": "2026-11-21", "amount": -22.82, "currency": "EUR", "label": "POS 25.00 USD VAST.AI 21.11.2026", "ref": None},
    ]}
    sent = []

    def complete(body):
        sent.append(body)
        payload = bad if len(sent) == 1 else fixed
        return {"model": "deepseek/deepseek-v4.1-flash-1017",
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50}}

    out = extract_document(conn, doc, complete, today=TODAY)
    assert len(sent) == 2
    assert sent[1]["reasoning"] == {"effort": "medium"}
    assert "likely shifted row" in sent[1]["messages"][-1]["content"]
    assert out["bank_lines"][0]["label"].startswith("POS 90.00 EUR ANTHROPIC")
    assert "issues" not in get_document(conn, doc)["extraction"]
