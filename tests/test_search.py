import time

import httpx

from classeur import search


def _capture(monkeypatch):
    sent = []
    monkeypatch.setattr(search, "embed_server",
                        lambda url, texts, batch_size=None, **kw: sent.extend(texts) or [[0.1] * 1024 for _ in texts])
    return sent


def test_queries_carry_the_instruction_and_stored_text_does_not(monkeypatch):
    sent = _capture(monkeypatch)
    search.embed(["facture"])
    search.embed(["facture"], query=True)
    assert sent == ["facture", search.QUERY_INSTRUCTION + "facture"]


def test_query_embeddings_use_a_short_timeout(monkeypatch):
    timeouts = []
    monkeypatch.setattr(search, "embed_server",
                        lambda url, texts, batch_size=None, timeout=300: timeouts.append(timeout) or [[0.1] * 1024 for _ in texts])
    search.embed(["stored"])
    search.embed(["question"], query=True)
    assert timeouts == [300, search.QUERY_EMBED_TIMEOUT_S]
    assert search.QUERY_EMBED_TIMEOUT_S <= 30


def test_long_text_is_cut_before_embedding(monkeypatch):
    sent = _capture(monkeypatch)
    search.embed(["x" * 20_000])
    assert len(sent[0]) == search.EMBED_CHARS


def test_backfill_embeds_only_missing_non_blank_elements_once(conn, doc, monkeypatch):
    sent = _capture(monkeypatch)
    vec = "[" + ",".join(["0"] * 1023 + ["1"]) + "]"
    conn.execute("insert into elements (document_id, kind, text, embedding) values (%s, 'text', 'done', %s::vector)",
                 [doc, vec])
    for text in ("  ", "Airbnb", "Hôtel"):
        conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', %s)", [doc, text])
    assert search.backfill(conn) == 2
    assert sorted(sent) == ["Airbnb", "Hôtel"]
    assert search.backfill(conn) == 0


def test_a_spreadsheet_row_is_embedded_by_its_words_only():
    budget = ('EBITDA | -64813.43 (=B103-B114) | -29773.38 (=C103-C114) | '
              '-9.2% (=IF($C$17=1,IF(N$55=0,0%,TEXT(N116/N$55,"0.0%")),1))')
    assert search.embed_text("row", budget, {"sheet": "Summary", "row": 116}) == "Summary | EBITDA"
    headed = ("Time:: 54232.41 - Group Insurance (=+X108) | 2023-01-01 (=Summary!B5): 0 | "
              "2023-02-01 (=EOMONTH(B5,0)+1): 0")
    assert search.embed_text("row", headed, {"sheet": "FixedExp", "row": 9}) == "FixedExp | Time:: 54232.41 - Group Insurance"
    bank = "Date: 2026-03-02 | Description: AMAZON EU SARL | Amount: -42,10 €"
    assert search.embed_text("row", bank, {"row": 4}) == "Description: AMAZON EU SARL"
    assert search.embed_text("row", "0 | 1 (=IF(SUM(M98,N98,)=0,0,1))", {"sheet": "Summary", "row": 98}) == ""
    assert search.embed_text("text", "Schulte  overview 2024", None) == "Schulte  overview 2024"


def test_backfill_embeds_text_first_and_marks_rows_without_words(conn, doc, monkeypatch):
    sent = _capture(monkeypatch)
    conn.execute("""insert into elements (document_id, kind, text, locator) values
                    (%(d)s, 'row', 'EBITDA | -64813.43 (=B103-B114)', '{"sheet": "Summary", "row": 116}'),
                    (%(d)s, 'row', '0 | 1 (=IF(SUM(M98,N98,)=0,0,1))', '{"sheet": "Summary", "row": 98}'),
                    (%(d)s, 'paragraph', 'Schulte Hospitality Group', null)""", {"d": doc})
    assert search.backfill(conn) == 2
    assert sent == ["Schulte Hospitality Group", "Summary | EBITDA"]
    skipped = conn.execute("select embedding, embed_skip from elements where text like '0 |%'").fetchone()
    assert skipped["embedding"] is None and skipped["embed_skip"]
    assert search.backfill(conn) == 0 and len(sent) == 2  # the skipped row is not tried again


def test_backfill_embeds_each_distinct_text_once(conn, doc, monkeypatch):
    sent = []

    def server(url, texts, **kw):  # a different vector for every text it is sent
        sent.extend(texts)
        return [_one_hot(len(sent) - len(texts) + n) for n in range(len(texts))]
    monkeypatch.setattr(search, "embed_server", server)
    # Two hotels' workbooks from one template, and the same disclaimer in two decks.
    for text in ["EBITDA | -64813.43 (=B103-B114)", "EBITDA | 1200 (=B103-B114)", "Rooms Sold | 3110"] * 2:
        conn.execute("""insert into elements (document_id, kind, text, locator)
                        values (%s, 'row', %s, '{"sheet": "Summary", "row": 116}')""", [doc, text])
    for _ in range(2):
        conn.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', 'Source: STR')", [doc])
    assert search.backfill(conn) == 8
    assert sent == ["Source: STR", "Summary | EBITDA", "Summary | Rooms Sold"]
    assert conn.execute("select count(distinct embedding::text) as n from elements").fetchone()["n"] == 3
    # Tomorrow's workbook: its labels are already known, so the server is not called.
    conn.execute("""insert into elements (document_id, kind, text, locator)
                    values (%s, 'row', 'EBITDA | 7 (=B103-B114)', '{"sheet": "Summary", "row": 116}')""", [doc])
    assert search.backfill(conn) == 1 and len(sent) == 3
    assert conn.execute("select count(*) as n from elements where embedding is null").fetchone()["n"] == 0


def test_rows_another_worker_is_embedding_are_left_to_it(conn, doc, monkeypatch):
    from classeur.db import connect
    sent = _capture(monkeypatch)
    taken = conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'Rooms Sold') returning id",
                         [doc]).fetchone()["id"]
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'EBITDA')", [doc])
    with connect(team=1) as gpu, gpu.transaction():  # a rented GPU holds this batch while it embeds it
        gpu.execute("select id from elements where id = %s for update", [taken])
        assert search.backfill(conn) == 1 and sent == ["EBITDA"]
    assert search.backfill(conn) == 1 and sent == ["EBITDA", "Rooms Sold"]


def test_a_round_past_its_deadline_takes_no_more_batches(conn, doc, monkeypatch):
    _capture(monkeypatch)
    for n in range(40):
        conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', %s)", [doc, f"line {n}"])
    assert search.backfill(conn, until=0) == 0  # already past
    assert search.backfill(conn, until=time.monotonic() + 60) == 40


def test_stored_text_can_go_to_a_gpu_embedder(monkeypatch):
    calls = []
    monkeypatch.setattr(search, "embed_server", lambda url, texts, **kw: calls.append((url, kw)) or [[0.1] * 1024 for _ in texts])
    search.embed(["EBITDA"], url="http://127.0.0.1:18082", timeout=60)
    search.embed(["EBITDA"])
    assert calls == [("http://127.0.0.1:18082", {"timeout": 60, "batch_size": 32}), (search.EMBED_URL, {"batch_size": 32})]


def test_backfill_requests_stay_small(conn, doc, monkeypatch):
    calls = []
    monkeypatch.setattr(search, "embed_server", lambda url, texts, **kw: calls.append(len(texts)) or [[0.1] * 1024 for _ in texts])
    for n in range(5):
        conn.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', %s)",
                     [doc, str(n) * (search.EMBED_REQUEST_CHARS // 2)])
    assert search.backfill(conn) == 5
    assert calls == [2, 2, 1]


def test_a_gpu_takes_big_batches_in_one_request(conn, doc, monkeypatch):
    calls = []
    monkeypatch.setattr(search, "embed_server", lambda url, texts, **kw: calls.append(len(texts)) or [[0.1] * 1024 for _ in texts])
    for n in range(40):
        conn.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', %s)",
                     [doc, str(n) * (search.EMBED_REQUEST_CHARS // 2)])
    gpu = lambda texts: search.embed(texts, url="http://gpu", batch_size=256)  # noqa: E731
    assert search.backfill(conn, 256, embed_fn=gpu, request_chars=256 * search.EMBED_CHARS) == 40
    assert calls == [40]
    assert conn.execute("select count(*) as n from elements where embedding is null").fetchone()["n"] == 0


def test_the_watcher_embeds_new_elements_and_waits_out_a_down_embed_server(conn, doc, monkeypatch):
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'Airbnb')", [doc])

    def down(*args, **kw):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(search, "embed_server", down)
    assert search.embed_new(conn) == search.RETRY_S  # logged and retried, not a crash
    _capture(monkeypatch)
    assert search.embed_new(conn) == 1
    assert conn.execute("select count(*) as n from elements where embedding is null").fetchone()["n"] == 0


def test_embed_error_telemetry_records_http_status_and_body(conn, doc, monkeypatch):
    from classeur import telemetry_store

    monkeypatch.setattr(search, "_last_embed_error", None)
    conn.execute("insert into elements (document_id, kind, text) values (%s, 'text', 'Airbnb')", [doc])
    req = httpx.Request("POST", "http://embed/v1/embeddings")
    resp = httpx.Response(400, text='{"error":{"type":"exceed_context_size_error","message":"too long"}}', request=req)

    def fail(*args, **kw):
        resp.raise_for_status()

    monkeypatch.setattr(search, "embed_server", fail)
    assert search.embed_new(conn) == search.RETRY_S
    ev = telemetry_store.page({}, limit=10)["events"][0]
    assert ev["event"] == "embed.error" and ev["status"] == 400 and "exceed_context_size_error" in ev["detail"]


def _one_hot(i):
    v = [0.0] * 1024
    v[i] = 1.0
    return v


def _element(conn, doc, text, vec=None):
    return conn.execute(
        "insert into elements (document_id, kind, text, embedding) values (%s, 'text', %s, %s::vector) returning id",
        [doc, text, str(vec) if vec else None]).fetchone()["id"]


def test_an_element_found_both_ways_ranks_first(conn, doc):
    both = _element(conn, doc, "Airbnb Lisbonne", _one_hot(0))
    words = _element(conn, doc, "Airbnb", _one_hot(5))
    meaning = _element(conn, doc, "nuit en appartement", _one_hot(0))
    ids = [r["id"] for r in search.search(conn, "airbnb lisbonne", _one_hot(0))]
    assert ids[0] == both and {words, meaning} <= set(ids)


def test_punctuation_and_no_keyword_match_still_find_by_meaning(conn, doc):
    meaning = _element(conn, doc, "nuit en appartement", _one_hot(0))
    rows = search.search(conn, "Combien ai-je payé à l'hôtel ?", _one_hot(0))
    assert [r["id"] for r in rows] == [meaning]


def test_elements_without_a_vector_are_still_found_by_keyword(conn, doc):
    plain = _element(conn, doc, "IBAN FR76 3000")
    rows = search.search(conn, "FR76", _one_hot(3))
    assert rows[0]["id"] == plain
    assert set(rows[0]) == {"id", "document_id", "page", "locator", "kind", "text", "score"}


def test_a_query_without_words_still_finds_by_meaning(conn, doc):
    meaning = _element(conn, doc, "nuit en appartement", _one_hot(0))
    for query in ("?", "", "€ !"):
        assert [r["id"] for r in search.search(conn, query, _one_hot(0))] == [meaning]


def test_search_can_be_limited_to_some_documents(conn, doc):
    other = conn.execute("insert into documents (sha256, filename) values ('y', 'y.txt') returning id").fetchone()["id"]
    inside = _element(conn, doc, "Airbnb", _one_hot(0))
    _element(conn, other, "Airbnb", _one_hot(0))
    assert [r["id"] for r in search.search(conn, "airbnb", _one_hot(0), document_ids=[doc])] == [inside]


def test_docling_table_padding_is_collapsed_before_embedding_cut(monkeypatch):
    sent = _capture(monkeypatch)
    padded_rows = ["| Brand" + " " * 180 + "| Rooms" + " " * 80 + "|" for _ in range(28)]
    padded_rows.append("| Total system | 9,158 | 1,351,351 |")
    raw_table = "\n".join(padded_rows)
    assert len(raw_table) > search.EMBED_CHARS
    search.embed([raw_table])
    assert "1,351,351" in sent[0] and len(sent[0]) <= search.EMBED_CHARS


def test_keyword_search_ranks_all_terms_match_above_repeated_common_word(conn, doc):
    noisy = _element(conn, doc, " ".join(["Grand Harbor Hotel routine repair"] * 25), _one_hot(0))
    exact = _element(conn, doc, "Grand Harbor Hotel Emergency Chiller Repair 47850", _one_hot(0))
    rows = search.search(conn, "Grand Harbor Hotel emergency repair", _one_hot(0))
    assert rows[0]["id"] == exact and noisy in [r["id"] for r in rows]
