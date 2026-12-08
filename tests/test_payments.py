import secrets
from decimal import Decimal

from psycopg.types.json import Jsonb

from classeur.agent_tools import open_agent_connection
from classeur.db import apply_schema
from classeur.identity import save_me
from classeur.payments import match_payments
from classeur.resolve import resolve_all
from tests.helpers import ME
from tests.helpers import extracted as _extracted
from tests.helpers import invoice_answer as _answer


def _entity(conn, name: str) -> int:
    return conn.execute("insert into entities (kind, name) values ('company', %s) returning id", [name]).fetchone()["id"]


def _doc(conn) -> int:
    return conn.execute("insert into documents (sha256, filename) values (%s, 'x.pdf') returning id",
                        [secrets.token_hex(8)]).fetchone()["id"]


def _invoice(conn, entity, direction, gross, when="2026-11-20", number="F-2026-117", currency="EUR",
             parties=None) -> int:
    fields = {"number": number, **({"parties": parties} if parties else {})}
    return conn.execute(
        """insert into records (document_id, type, occurred_at, counterparty, direction, amount_gross, currency, fields)
           values (%s, 'invoice', %s, %s, %s, %s, %s, %s) returning id""",
        [_doc(conn), when, entity, direction, gross, currency, Jsonb(fields)]).fetchone()["id"]


def _line(conn, amount, when, label, currency="EUR") -> int:
    return conn.execute(
        """insert into records (document_id, type, occurred_at, direction, amount_gross, currency, fields)
           values (%s, 'bank_line', %s, %s, %s, %s, %s) returning id""",
        [_doc(conn), when, "received" if amount > 0 else "sent", amount, currency, Jsonb({"label": label})]
    ).fetchone()["id"]


def _paid(conn) -> list[tuple]:
    return [(r["from_record"], r["to_record"]) for r in
            conn.execute("select from_record, to_record from links where type = 'paid_by' order by id")]


def test_a_received_invoice_is_paid_by_the_matching_debit(conn):
    inv = _invoice(conn, _entity(conn, "Lumen Studio SAS"), "received", 1234.56)
    line = _line(conn, -1234.56, "2026-11-25", "VIR SEPA LUMEN STUDIO")
    assert match_payments(conn) == 1 and _paid(conn) == [(inv, line)]


def test_a_sent_invoice_is_paid_by_money_in_not_money_out(conn):
    inv = _invoice(conn, _entity(conn, "Client Exemple"), "sent", 500)
    _line(conn, -500, "2026-11-25", "VIR CLIENT EXEMPLE")
    line_in = _line(conn, 500, "2026-11-26", "VIR CLIENT EXEMPLE")
    match_payments(conn)
    assert _paid(conn) == [(inv, line_in)]


def test_the_invoice_number_in_the_label_settles_a_tie(conn):
    lumen = _entity(conn, "Lumen Studio SAS")
    _invoice(conn, lumen, "received", 300, number="F-1")
    second = _invoice(conn, lumen, "received", 300, number="F-2")
    line = _line(conn, -300, "2026-11-25", "PRLV LUMEN STUDIO F2")
    match_payments(conn)
    assert _paid(conn) == [(second, line)]


def test_two_invoices_with_the_same_amount_leave_the_line_unmatched(conn):  # Review Focus 5
    _invoice(conn, _entity(conn, "Lumen Studio SAS"), "received", 300)
    _invoice(conn, _entity(conn, "Acme"), "received", 300)
    _line(conn, -300, "2026-11-25", "PRLV SEPA 0042")
    assert match_payments(conn) == 0


def test_another_currency_or_outside_the_window_never_matches(conn):
    lumen = _entity(conn, "Lumen Studio SAS")
    _invoice(conn, lumen, "received", 300)
    _line(conn, -300, "2026-11-25", "LUMEN STUDIO", currency="USD")
    _line(conn, -300, "2027-03-21", "LUMEN STUDIO")  # 121 days later
    assert match_payments(conn) == 0


def test_matching_again_replaces_the_old_links(conn):
    _invoice(conn, _entity(conn, "Lumen Studio SAS"), "received", 300)
    _line(conn, -300, "2026-11-25", "LUMEN STUDIO")
    match_payments(conn)
    assert match_payments(conn) == 1 and len(_paid(conn)) == 1


def test_resolve_all_matches_payments(conn):
    save_me(conn, ME)
    _extracted(conn, _answer({"name": "Lumen Studio SAS"}, {"name": "Atelier Exemple SARL"}))
    _extracted(conn, {"type": "bank_statement", "occurred_at": "2026-11-30", "summary": "November.", "parties": [],
                      "amounts": None, "fields": {}, "facts": [], "links": [],
                      "bank_lines": [{"date": "2026-11-25", "amount": -1234.56, "currency": "EUR",
                                      "label": "VIR SEPA LUMEN STUDIO", "ref": None}]})
    resolve_all(conn)
    assert len(_paid(conn)) == 1


def test_a_card_label_that_runs_words_together_still_names_the_seller(conn):
    # Made-up labels shaped like real card labels (2026-11-23): split, joined or cut words.
    trip = _invoice(conn, _entity(conn, "Voyago Travel Singapore Pte. Ltd."), "received", 1520.40, number="T-1")
    sub = _invoice(conn, _entity(conn, "Brainwave Ireland Limited"), "received", 42.00, number="O-1")
    trip_line = _line(conn, -1520.40, "2026-11-25", "POS 1520.40 EUR 777001 AN TVoyago AMSTERDAM")
    sub_line = _line(conn, -42.00, "2026-11-25", "POS 42.00 EUR XQZ17 BRAIN WAVE *SUBSCR DUBLIN")
    assert match_payments(conn) == 2 and sorted(_paid(conn)) == sorted([(trip, trip_line), (sub, sub_line)])


def test_another_party_on_the_receipt_can_name_the_payee(conn):
    # A booking receipt names the host as seller; the card label names the platform the money went to.
    stay = _invoice(conn, _entity(conn, "Mira"), "received", 980.00, number="HM-1",
                    parties=["Mira", "Staybnb Payments Luxembourg S.A."])
    line = _line(conn, -980.00, "2026-11-25", "POS 980.00 EUR STAYBNB * H ABC123XYZ")
    assert match_payments(conn) == 1 and _paid(conn) == [(stay, line)]



def test_a_name_inside_a_longer_word_is_not_the_payee(conn):  # review M4
    _invoice(conn, _entity(conn, "Free Mobile"), "received", 19.99, number="FM-1")
    _line(conn, -19.99, "2026-11-25", "CB FREELANCE HUB COWORKING")
    assert match_payments(conn) == 0


def test_score_matches_domain_card_descriptors_and_cyrillic_lookalikes():
    from classeur.payments import _score

    def inv(name, number="", parties=(), identifiers=None):
        return {"name": name, "aliases": [], "fields": {"number": number, "parties": list(parties)},
                "identifiers": identifiers or {}}

    assert _score(inv("Twilio Ireland Limited"),
                  "Транзакция с Карли. ПОС плащане 19.95 USD GH78JKLM WWW.TWILIO.COM DUBLIN") >= 1.0
    assert _score(inv("NAME-CHEAP.COM"),
                  "Транзакции с Карти.ПОС плащане 7.68 USD MVKGR4AB NAME-CHEAP.COM* ET4CZP WWW.NAMECHEAP") >= 1.0
    assert _score(inv("Vast.ai Inc."),
                  "Транзакции с Карти.ПОС плащане 25.00 USD AB12CDEF VAST.AI* QR56ST7 VAST.AI") >= 1.0
    assert _score(inv("HIGGSFIELD INC."),
                  "Транзакции с Карти.ПОС плащане 75.00 USD YK34BRNQ HIGGSFIELD INC. WWW.HIGGSFIELD") >= 1.0
    assert _score(inv("Trip.com Travel Singapore Pte. Ltd."),
                  "Транзакция с Карли. ПОС плащане 243.46 EUR 125236 ANTTripcom AMSTERDAM") >= 1.0
    assert _score(inv("Free Mobile"), "CB FREELANCE HUB COWORKING") == 0.0
    assert _score(inv("Voyago Travel Singapore Pte. Ltd."), "POS 1520.40 EUR 777001 AN TVoyago AMSTERDAM") >= 1.0
    assert _score(inv("Brainwave Ireland Limited"), "POS 42.00 EUR XQZ17 BRAIN WAVE *SUBSCR DUBLIN") >= 1.0


def test_score_general_layers_iban_domains_truncation_ocr_and_learned_aliases():
    from classeur.payments import _descriptor_tokens, _score

    def inv(name, identifiers=None, parties=()):
        return {"name": name, "aliases": [], "fields": {"parties": list(parties)}, "identifiers": identifiers or {}}

    # Layer 1: IBAN matches even when the bank label carries no supplier name at all.
    assert _score(inv("SAS CloudHost", identifiers={"iban": ["FR76 1168 9007 0007 0011 7813 041"]}),
                  "NORTHSTAR TECH DEPOSIT СМЕТКА: FR7611689007000700117813041") >= 2.0
    # Layer 1: Company domain and non-free email domain match even when legal entity name differs.
    assert _score(inv("Orbit Labs Inc.", identifiers={"domains": ["linear.app"]}),
                  "POS 16.00 USD STRIPE *LINEAR.APP SAN FRANCISCO") >= 1.0
    assert _score(inv("Software Holding Ltd", identifiers={"emails": ["billing@raycast.com"]}),
                  "POS 10.00 USD RAYCAST PRO") >= 1.0
    # Free mail never causes a match.
    assert _score(inv("Jean Dupont", identifiers={"emails": ["jean@gmail.com"]}),
                  "POS 10.00 EUR GMAIL STORAGE") == 0.0
    # Layer 2: Truncated card names and 1-char OCR typos on 6+ letter brands.
    assert _score(inv("HIGGSFIELD INC."), "POS 75.00 USD YK34BRNQ HIGGSFIEL") >= 1.0
    assert _score(inv("Host", parties=["Airbnb Payments Luxembourg S.A."]),
                  "POS 124.41 EUR AIRENB * HM54J5EDJ") >= 1.0
    # Short similar names ("Martin" vs "Martine") never false-match via insert/delete.
    assert _score(inv("Martin"), "VIR SEPA MARTINE") == 0.0
    # Layer 3: Learned recurring descriptor tokens match DBA labels while boilerplate/cities are stripped.
    learned = _descriptor_tokens("POS 49.00 EUR 8X9K2L FACEBK *ADS DUBLIN 12.10.2026")
    assert "facebk" in learned and "dublin" not in learned
    assert _score(inv("Meta Platforms Ireland Limited"),
                  "POS 55.00 EUR 3P7M1Q FACEBK *ADS DUBLIN", learned=learned) >= 1.0


def test_past_confirmation_teaches_recurring_dba_descriptor_for_next_month(client, conn):
    meta = _entity(conn, "Meta Platforms Ireland Limited")
    oct_inv = _invoice(conn, meta, "received", 49.00, when="2026-10-10", number="M-1")
    oct_line = _line(conn, -49.00, "2026-10-12", "POS 49.00 EUR 8X9K2L FACEBK *ADS DUBLIN")
    nov_inv = _invoice(conn, meta, "received", 55.00, when="2026-11-10", number="M-2")
    nov_line = _line(conn, -55.00, "2026-11-12", "POS 55.00 EUR 3P7M1Q FACEBK *ADS DUBLIN")
    assert match_payments(conn) == 0
    # Confirm October once: November auto-matches via learned descriptor memory.
    assert client.post(f"/api/records/{oct_inv}/payments",
                       json={"bank_line_id": oct_line, "settle_balance": True}).status_code == 200
    assert (nov_inv, nov_line) in _paid(conn)


def test_unambiguous_fx_card_payments_auto_match_when_label_quotes_exact_foreign_amount(conn):
    twilio = _entity(conn, "Twilio Ireland Limited")
    vast = _entity(conn, "Vast.ai Inc.")
    inv_twilio = _invoice(conn, twilio, "received", 19.95, when="2026-11-01", number="", currency="USD")
    inv_vast1 = _invoice(conn, vast, "received", 25.00, when="2026-11-22", number="V-1", currency="USD")
    inv_vast2 = _invoice(conn, vast, "received", 25.00, when="2026-11-25", number="V-2", currency="USD")
    l_twilio = _line(conn, -17.85, "2026-11-04", "ПОС плащане 19.95 USD GH78JKLM WWW.TWILIO.COM DUBLIN", currency="EUR")
    l_vast1 = _line(conn, -22.82, "2026-11-21", "ПОС плащане 25.00 USD AB12CDEF VAST.AI* XY34ZW9 VAST.AI", currency="EUR")
    l_vast2 = _line(conn, -22.95, "2026-11-25", "ПОС плащане 25.00 USD AB12CDEF VAST.AI* QR56ST7 VAST.AI", currency="EUR")
    assert match_payments(conn) == 3
    assert set(_paid(conn)) == {(inv_twilio, l_twilio), (inv_vast1, l_vast1), (inv_vast2, l_vast2)}
    statuses = {r["invoice_id"]: r["payment_status"]
                for r in conn.execute("select invoice_id, payment_status from invoice_payments")}
    assert statuses[inv_twilio] == statuses[inv_vast1] == statuses[inv_vast2] == "paid"
    ev = conn.execute(
        "select bank_allocated, bank_currency, invoice_amount, invoice_currency from payment_evidence where invoice_id = %s",
        [inv_twilio]).fetchone()
    assert (ev["bank_allocated"], ev["bank_currency"], ev["invoice_amount"], ev["invoice_currency"]) == (
        Decimal("17.85"), "EUR", Decimal("19.95"), "USD")


def test_confirm_fx_and_instalment_preserves_both_sources_through_rebuild(client, conn):
    save_me(conn, ME)
    bill = _extracted(conn, _answer({"name": "Lumen Studio"}, {"name": "Atelier Exemple SARL"},
                                    gross=100, currency="USD"))
    statement = {"type": "bank_statement", "occurred_at": "2026-11-30", "parties": [], "facts": [], "links": [],
                 "bank_lines": [{"date": "2026-11-25", "amount": -40, "currency": "EUR", "label": "First debit"},
                                {"date": "2026-11-26", "amount": -55, "currency": "USD", "label": "Second debit"}]}
    source = _extracted(conn, statement)
    def invoice_url():
        return "/api/records/%s/payments" % conn.execute(
            "select id from records where document_id=%s", [bill]).fetchone()["id"]
    resolve_all(conn)
    url = invoice_url()
    assert client.get(url).json()["status"] == "unmatched"
    first, second = [r["id"] for r in conn.execute("select id from records where type='bank_line' order by id")]
    assert client.post(url, json={"bank_line_id": first}).status_code == 422
    partial = client.post(url, json={"bank_line_id": first, "amount": "45.00"}).json()
    assert (partial["status"], partial["paid_amount"], partial["remaining_amount"]) == ("partial", 45, 55)
    [confirmed] = partial["payments"]
    assert (confirmed["document_id"], confirmed["bank_line_id"], confirmed["bank_amount"], confirmed["bank_currency"],
            confirmed["invoice_amount"], confirmed["invoice_currency"], confirmed["applies"]) == (
                source, first, -40, "EUR", 45, "USD", True)
    assert client.post(url, json={"bank_line_id": first, "amount": "45.00"}).status_code == 409
    paid = client.post(url, json={"bank_line_id": second, "settle_balance": True}).json()
    assert (paid["status"], paid["paid_amount"], paid["remaining_amount"]) == ("paid", 100, 0)
    resolve_all(conn)
    url = invoice_url()
    after = client.get(url).json()
    assert after["status"] == "paid" and after["payments"][0]["bank_line_id"] != first
    assert [p["confirmation_id"] for p in after["payments"]] == [p["confirmation_id"] for p in paid["payments"]]
    [record] = client.get(f"/api/documents/{bill}").json()["records"]
    assert record["payment_status"] == "paid"
    [row] = client.get(f"/api/entities/{record['counterparty']}").json()["invoices"]
    assert row["paid_on"].startswith("2026-11-26")
    for line in client.get(f"/api/documents/{source}").json()["lines"]:
        assert line["invoice_doc"] == bill and line["invoices"][0]["document_id"] == bill
    with open_agent_connection(1) as agent:
        assert agent.execute("select payment_status, paid_amount from invoice_payments").fetchone() == ("paid", 100)
        assert agent.execute("select count(*) from payment_evidence where confirmed").fetchone()[0] == 2
    undone = client.delete(f"{url}/{confirmed['confirmation_id']}").json()
    assert (undone["status"], undone["remaining_amount"]) == ("partial", 45)


def test_an_account_in_dollars_only_lists_the_line_of_the_exact_balance_first(client, conn):
    bill = _invoice(conn, _entity(conn, "Lumen Studio"), "received", 300, currency="USD")
    exact = _line(conn, -300, "2026-11-22", "CARD 4411", currency="USD")  # the label names nobody: not matched alone
    newer = _line(conn, -120, "2026-11-28", "CARD 9920", currency="USD")
    match_payments(conn)
    lines = client.get(f"/api/records/{bill}/payment-candidates").json()["lines"]
    assert [(line["bank_line_id"], line["bank_currency"]) for line in lines] == [(exact, "USD"), (newer, "USD")]
    paid = client.post(f"/api/records/{bill}/payments", json={"bank_line_id": exact, "amount": "300"}).json()
    assert (paid["status"], paid["currency"], paid["remaining_amount"]) == ("paid", "USD", 0)


def test_shared_bank_transfer_has_one_balance_and_rejects_wrong_owner_and_direction(client, conn):
    owner = _entity(conn, "Own company")
    other_owner = _entity(conn, "Other company")
    seller = _entity(conn, "Seller")
    first = _invoice(conn, seller, "received", 40)
    second = _invoice(conn, seller, "received", 70)
    fx = _invoice(conn, seller, "received", 70, currency="USD")
    debit = _line(conn, -100, "2026-11-25", "Combined transfer")
    wrong_sign = _line(conn, 100, "2026-11-25", "Combined transfer")
    wrong_owner = _line(conn, -40, "2026-11-25", "Seller")
    conn.execute("update records set own_entity=%s", [owner])
    conn.execute("update records set own_entity=%s where id=%s", [other_owner, wrong_owner])
    match_payments(conn)
    assert not _paid(conn)
    def candidates(inv):
        return client.get(f"/api/records/{inv}/payment-candidates", params={"q":"transfer"}).json()["lines"]
    assert [r["bank_line_id"] for r in candidates(first)] == [debit]
    url = f"/api/records/{first}/payments"
    for wrong in (wrong_sign, wrong_owner):
        assert client.post(url, json={"bank_line_id": wrong, "settle_balance": True}).status_code == 409
    assert client.post(url, json={"bank_line_id": debit, "settle_balance": True}).json()["status"] == "paid"
    assert candidates(second)[0]["available_amount"] == 60 and not candidates(fx)
    url = f"/api/records/{second}/payments"
    assert client.post(url, json={"bank_line_id": debit, "settle_balance": True}).status_code == 409
    assert client.post(url, json={"bank_line_id": debit, "amount": 60}).json()["remaining_amount"] == 10
    source = conn.execute("select document_id from records where id=%s", [debit]).fetchone()["document_id"]
    [line] = client.get(f"/api/documents/{source}").json()["lines"]
    assert len(line["invoices"]) == 2 and not candidates(second)


def test_confirmations_are_team_scoped_and_changed_evidence_needs_review(client, client2, conn, conn2):
    invoice = _invoice(conn, _entity(conn, "Seller"), "received", 100)
    debit = _line(conn, -90, "2026-11-25", "Debit", currency="USD")
    other_invoice = _invoice(conn2, _entity(conn2, "Seller"), "received", 100)
    other_debit = _line(conn2, -90, "2026-11-25", "Debit", currency="USD")
    url = f"/api/records/{invoice}/payments"
    assert client2.get(url).status_code == 404
    assert client2.get(f"/api/records/{invoice}/payment-candidates").status_code == 404
    assert client.post(url, json={"bank_line_id": other_debit, "amount": 100}).status_code == 404
    paid = client.post(url, json={"bank_line_id": debit, "settle_balance": True}).json()
    cid = paid["payments"][0]["confirmation_id"]
    assert client2.delete(f"/api/records/{other_invoice}/payments/{cid}").status_code == 404
    assert conn2.execute("select count(*) as n from payment_confirmations").fetchone()["n"] == 0
    with open_agent_connection(2) as agent:
        assert agent.execute("select count(*) from payment_evidence").fetchone()[0] == 0
        assert agent.execute("select count(*) from invoice_payments where payment_status='paid'").fetchone()[0] == 0
    conn.execute("delete from records where id=%s", [debit])
    stale = client.get(url).json()
    assert stale["status"] == "unmatched" and stale["paid_amount"] == 0
    assert stale["payments"][0]["applies"] is False and stale["payments"][0]["bank_line_id"] is None
    assert client.delete(f"{url}/{cid}").json()["payments"] == []


def test_overlapping_statements_cannot_spend_one_debit_twice(client, conn):
    seller = _entity(conn, "Lumen")
    inv = _invoice(conn, seller, "received", 100)
    first = _line(conn, -50, "2026-11-25", "  CARD LUMEN")
    copy = _line(conn, -50, "2026-11-25", "card   lumen")
    other_invoice = _invoice(conn, seller, "received", 50)
    url = f"/api/records/{inv}/payments"
    assert client.post(url, json={"bank_line_id": first, "amount": 50}).json()["status"] == "partial"
    assert not _paid(conn)  # the overlapping copy cannot settle the other invoice automatically
    assert client.post(url, json={"bank_line_id": copy, "amount": 50}).status_code == 409
    assert client.get(url).json()["paid_amount"] == 50
    assert client.get(f"/api/records/{other_invoice}/payment-candidates").json()["lines"] == []
    # Two equal charges on the same original statement are separate recorded occurrences.
    second = _line(conn, -50, "2026-11-25", "card lumen")
    conn.execute("""update records set document_id=(select document_id from records where id=%s)
                    where id=%s""", [first, second])
    assert client.post(url, json={"bank_line_id": second, "amount": 50}).json()["status"] == "paid"


def test_separate_bank_accounts_or_distinct_transaction_references_are_distinguishable(client, conn):
    invoice = _invoice(conn, _entity(conn, "Seller"), "received", 100)
    ids = [_line(conn, -25, "2026-11-25", "Debit") for _ in range(5)]
    for ident, account, reference in zip(ids, ("A", "B", "B", "B", "B"), ("1234", "1234", "5678", "9012", "9012")):
        conn.execute("update records set fields = fields || %s where id=%s",
                     [Jsonb({"account_id": account, "transaction_id": reference}), ident])
    url = f"/api/records/{invoice}/payments"
    for line in ids[:4]:
        assert client.post(url, json={"bank_line_id": line, "amount": 25}).status_code == 200
    assert client.get(url).json()["status"] == "paid"
    other = _invoice(conn, _entity(conn, "Other"), "received", 25)
    assert client.post(f"/api/records/{other}/payments", json={"bank_line_id": ids[4], "amount":25}).status_code == 409


def test_reclassified_invoice_confirmation_can_be_reviewed_and_undone(client, conn):
    inv = _invoice(conn, _entity(conn, "Seller"), "received", 100)
    debit = _line(conn, -30, "2026-11-25", "Debit")
    url = f"/api/records/{inv}/payments"
    cid = client.post(url, json={"bank_line_id": debit, "amount":30}).json()["payments"][0]["confirmation_id"]
    conn.execute("update records set type='quote' where id=%s", [inv])
    stale = client.get(url).json()
    assert stale["payments"][0]["applies"] is False and stale["remaining_amount"] is None
    assert client.delete(f"{url}/{cid}").json()["payments"] == []
    assert client.get(url).status_code == 404


def test_schema_upgrade_cleans_legacy_duplicate_payment_evidence(admin, conn):
    seller = _entity(conn, "Seller")
    first = _invoice(conn, seller, "received", 50)
    second = _invoice(conn, seller, "received", 50)
    line = _line(conn, -50, "2026-11-25", "Seller")
    copy = _line(conn, -50, "2026-11-25", "Seller")
    single = _invoice(conn, seller, "received", 25)
    valid = _line(conn, -25, "2026-11-25", "Seller")
    with admin.transaction():
        admin.execute("drop index links_one_paid_invoice, links_one_paid_line")
        for pair in [(first, line), (second, copy), (single, valid), (single, valid)]:
            admin.execute("insert into links(type,from_record,to_record) values ('paid_by',%s,%s)", pair)
        admin.execute("delete from schema_applied")
        apply_schema(admin)
    assert _paid(conn) == [(single, valid)]


def test_grounded_bank_reference_keeps_confirmation_when_identical_rows_reorder(client, conn):
    save_me(conn, ME)
    bill = _extracted(conn, _answer({"name": "Seller"}, {"name": "Atelier Exemple SARL"}, gross=100))
    statement = {"type": "bank_statement", "parties": [], "bank_lines": []}
    source = _extracted(conn, statement)
    ids = [r["id"] for r in conn.execute("select id from elements where document_id=%s order by id", [source])]
    statement["parties"] = [{"name": "Atelier Exemple SARL", "kind": "company", "role": "account_holder",
                             "identifiers": {"iban": ["FR7630006000011234567890189"]}, "ref": ids[0]}]
    conn.execute("update elements set text='Statement for Atelier Exemple SARL, FR7630006000011234567890189' where id=%s", [ids[0]])
    for element, reference in zip(ids[1:3], ("TX1234", "TX5678")):
        conn.execute("update elements set text=%s where id=%s", [f"Debit 50 EUR, {reference}", element])
        statement["bank_lines"].append({"date": "2026-11-25", "amount": -50, "currency":"EUR", "label":"Debit",
                                        "transaction_id": reference, "account_id":"made-up", "ref": element})
    def rebuild():
        conn.execute("update documents set extraction=%s where id=%s", [Jsonb({"output": statement}), source])
        resolve_all(conn)
        record = conn.execute("select id from records where document_id=%s", [bill]).fetchone()["id"]
        return f"/api/records/{record}/payments"
    url = rebuild()
    selected = conn.execute("select id,fields,own_entity from records where fields->>'transaction_id'='TX1234'").fetchone()
    assert selected["fields"]["account_id"] == "FR7630006000011234567890189" and selected["own_entity"] is not None
    assert client.post(url, json={"bank_line_id": selected["id"], "amount":50}).json()["status"] == "partial"
    statement["bank_lines"].reverse()
    detail = client.get(rebuild()).json()
    [item] = detail["payments"]
    assert detail["paid_amount"] == 50 and item["applies"]
    assert conn.execute("select fields->>'transaction_id' as ref from records where id=%s",
                        [item["bank_line_id"]]).fetchone()["ref"] == "TX1234"
