import time

import pytest

from classeur import agent_tools, search
from classeur.agent_tools import MAX_CHARS, open_agent_connection, open_tool, run_sql, search_tool, sql_tool, tools_for


@pytest.fixture
def agent_conn(conn):
    c = open_agent_connection(1)
    yield c
    c.close()


def test_rows_come_back_as_a_compact_table(conn, agent_conn):
    for name in ("Beta", "Acme"):
        conn.execute("insert into entities (kind, name) values ('company', %s)", [name])
    assert run_sql(agent_conn, "select name from entities order by name") == "name\nAcme\nBeta\n(2 rows)"


def test_columns_are_joined_and_nulls_are_empty(conn, agent_conn):
    conn.execute("insert into entities (kind, name) values ('company', 'Acme')")
    out = run_sql(agent_conn, "select name, null as siren from entities")
    assert out == "name | siren\nAcme | \n(1 row)"


def test_two_statements_in_one_call_are_refused(agent_conn):
    out = run_sql(agent_conn, "select 1; select 2")
    assert out.startswith("error: one statement per sql call.")


def test_a_slow_query_is_cancelled_at_the_deadline(agent_conn, monkeypatch):
    monkeypatch.setattr(agent_tools, "SQL_DEADLINE_S", 0.5)
    t0 = time.monotonic()
    # Cross-join streams without spilling a temp file, so the 0.5 s deadline cancels it rather than temp_file_limit.
    out = run_sql(agent_conn, "select count(*) from generate_series(1, 100000) a, generate_series(1, 100000) b")
    assert out == "error: the query took longer than 0.5 s and was cancelled"
    assert time.monotonic() - t0 < 3


def test_temp_file_limit_stops_a_spilling_query(agent_conn):
    out = run_sql(agent_conn, "select count(*) from generate_series(1, 2000000000)")
    assert out.startswith("error:") and "temp_file_limit" in out


def test_rows_and_characters_are_capped(agent_conn):
    rows = run_sql(agent_conn, "select g from generate_series(1, 500) g").splitlines()
    assert len(rows) == 1 + 200 + 1 and rows[-1] == "(cut at 200 rows)"
    wide = run_sql(agent_conn, "select repeat('x', 20000) as w")
    assert len(wide) <= MAX_CHARS + 40 and wide.endswith("(cut at 12,000 characters)")


def test_a_refused_write_is_an_error_and_the_connection_still_works(agent_conn):
    assert run_sql(agent_conn, "delete from entities").startswith("error:")
    assert run_sql(agent_conn, "select 1 as one") == "one\n1\n(1 row)"


def test_percent_signs_need_no_escaping(agent_conn):
    assert "100%" in run_sql(agent_conn, "select '100%' as p")


def _hot(i=0):
    v = [0.0] * 1024
    v[i] = 1.0
    return v


def _element(conn, doc, text, page=None, vec=None):
    return conn.execute(
        "insert into elements (document_id, kind, text, page, embedding) values (%s, 'text', %s, %s, %s::vector) "
        "returning id", [doc, text, page, str(vec) if vec else None]).fetchone()["id"]


@pytest.fixture
def query_vector(monkeypatch):
    monkeypatch.setattr(search, "embed", lambda texts, query=False: [_hot(0) for _ in texts])


def test_search_tool_lists_citable_hits_with_short_snippets(conn, doc, query_vector):
    e = _element(conn, doc, "Airbnb " + "x" * 1000, page=2, vec=_hot(0))
    result = search_tool(conn, "airbnb")
    line = result.text.splitlines()[0]
    assert line.startswith(f"[e{e}] d{doc} x.txt p2 text: Airbnb")
    assert len(line.split(": ", 1)[1]) == 300
    assert result.elements == {e: doc} and result.summary == "1 hit"


def test_search_tool_passes_the_document_filter_and_clamps_k(conn, query_vector, monkeypatch):
    calls = []
    monkeypatch.setattr(search, "search", lambda conn, q, v, k=10, document_ids=None: calls.append((k, document_ids)) or [])
    search_tool(conn, "x", document_ids=[3], k=99)
    search_tool(conn, "x", k=0)
    assert calls == [(25, [3]), (1, None)]
    assert search_tool(conn, "x").summary == "0 hits"


def test_open_tool_returns_the_neighbours_in_order(conn, doc):
    ids = [_element(conn, doc, f"line {i}") for i in range(15)]
    result = open_tool(conn, ids[7], around=2)
    assert [int(line.split("]")[0].lstrip("[>e ")) for line in result.text.splitlines()] == ids[5:10]
    assert result.text.splitlines()[2].startswith(">")
    assert result.elements == {i: doc for i in ids[5:10]} and result.summary == "5 elements around e%d" % ids[7]
    assert len(open_tool(conn, ids[7], around=50).elements) == 15


def test_open_tool_clamps_around_to_twenty(conn, doc):
    ids = [_element(conn, doc, f"line {i}") for i in range(45)]
    assert len(open_tool(conn, ids[22], around=50).elements) == 41


def test_open_tool_on_an_unknown_element_says_so(conn):
    assert open_tool(conn, 999_999).text == "error: there is no element 999999"


def test_open_tool_caps_long_text(conn, doc):
    ids = [_element(conn, doc, "y" * 9000) for _ in range(3)]
    assert len(open_tool(conn, ids[1]).text) <= MAX_CHARS + 40


def test_a_huge_result_stops_at_the_cap_without_loading_it_all(agent_conn):
    t0 = time.monotonic()
    out = run_sql(agent_conn, "select a, repeat('x', 1000) as pad from generate_series(1, 10000) a, generate_series(1, 1000) b")
    assert not out.startswith("error:") and out.endswith("characters)") and time.monotonic() - t0 < 2


def test_an_empty_result_is_just_its_count(agent_conn):
    # stream() gives no column names for an empty result; the model wrote them itself
    assert run_sql(agent_conn, "select 1 as one where false") == "(0 rows)"


def test_documents_shown_by_search_and_open_are_citable(conn, doc, query_vector):
    e = _element(conn, doc, "Airbnb", vec=_hot(0))
    assert search_tool(conn, "airbnb").documents == {doc}
    assert open_tool(conn, e).documents == {doc}


def test_run_sql_refuses_alter_role_even_after_read_write_attempts(agent_conn):
    assert run_sql(agent_conn, "alter role current_user set statement_timeout = 0").startswith("error:")
    assert run_sql(agent_conn, "alter role current_user password 'other'").startswith("error:")
    assert run_sql(agent_conn, "set transaction read write").startswith("error:")
    assert run_sql(agent_conn, "set default_transaction_read_only = off").startswith("error:")
    assert run_sql(agent_conn, "alter role current_user set statement_timeout = 0").startswith("error:")
    assert "5s" in run_sql(agent_conn, "select current_setting('statement_timeout')")


@pytest.mark.parametrize("query", [
    "explain select * from records", "EXPLAIN (analyze) select 1", "  \n explain select 1",
    "-- a comment\nexplain select 1", "/* a comment */ explain select 1", "(explain select 1)",
    "/* /* comments nest */ select 1 */ explain select 1",  # to Postgres the first `select` is still inside the comment
    "show statement_timeout", "set statement_timeout = 0", "analyze", "prepare p as select 1", "listen x", "notify x, 'y'",
    "do $$ begin end $$", "copy (select 1) to stdout", "declare c cursor for select 1", "", "selectx 1",
])
def test_only_statements_that_start_with_select_with_values_or_table_run(agent_conn, monkeypatch, query):
    # EXPLAIN's row estimates come from statistics over the whole table: they would count other teams' rows.
    monkeypatch.setattr(agent_conn, "cursor", lambda *a, **kw: pytest.fail("the statement reached the database"))
    out = run_sql(agent_conn, query)
    assert out == "error: only a statement that starts with select, with, values or table runs here"


@pytest.mark.parametrize("query, shown", [
    ("select 1 as n", "n\n1\n(1 row)"), ("SELECT 1 as n", "n\n1\n(1 row)"), ("values (1)", "column1\n1\n(1 row)"),
    ("with x as (select 1 as n) select n from x", "n\n1\n(1 row)"), ("table entities", "(0 rows)"),
    ("  (select 1 as n)", "n\n1\n(1 row)"), ("-- why\n/* a /* nested */ note */ select 1 as n", "n\n1\n(1 row)"),
])
def test_reading_statements_still_run_behind_comments_and_brackets(agent_conn, query, shown):
    assert run_sql(agent_conn, query) == shown


def test_open_tool_excludes_cut_off_elements_from_citable_ids(conn, doc):
    ids = [_element(conn, doc, "y" * 9000) for _ in range(3)]
    result = open_tool(conn, ids[1])
    assert ids[0] in result.elements and ids[1] in result.elements
    assert ids[2] not in result.elements
    # Element whose header starts right at the character cap gets no visible text and is not citable either.
    other = conn.execute("insert into documents (sha256, filename) values ('cut2', 'c.txt') returning id").fetchone()["id"]
    first = _element(conn, other, "a" * (MAX_CHARS - 20))
    second = _element(conn, other, "tail")
    res = open_tool(conn, first)
    assert first in res.elements and second not in res.elements


def test_sql_tool_extracts_only_document_and_element_id_columns(conn, doc, agent_conn):
    other = conn.execute("insert into documents (sha256, filename) values ('s2', 's2.txt') returning id").fetchone()["id"]
    e = _element(conn, other, "Line 1", page=7)
    ent = conn.execute("insert into entities (kind, name) values ('company', 'Acme') returning id").fetchone()["id"]
    conn.execute(
        "insert into records (document_id, type, occurred_at, counterparty, amount_gross, currency, sources) "
        "values (%s, 'invoice', '2026-03-14 00:00+00', %s, 125.08, 'EUR', %s)", [other, ent, [e]])
    conn.execute("insert into facts (subject, predicate, value, source) values (%s, 'note', 'x', %s)", [ent, e])

    for q in ("select occurred_at, amount_gross, currency from records",
              "select count(*) as n from documents",
              "select id, name from entities",
              "select page from elements",
              "select extract(year from occurred_at)::int as year, 1 as one from records"):
        r = sql_tool(agent_conn, q)
        assert r.documents == set() and r.element_ids == set(), q

    r_doc = sql_tool(agent_conn, f"select id as d from documents where id = {other}")
    assert r_doc.documents == {other} and r_doc.element_ids == set()

    r_rec = sql_tool(agent_conn, "select document_id, sources, amount_gross from records")
    assert r_rec.documents == {other} and r_rec.element_ids == {e}

    r_fact = sql_tool(agent_conn, "select subject, source from facts")
    assert r_fact.documents == set() and r_fact.element_ids == {e}

    r_agg = sql_tool(agent_conn, "select array_agg(document_id) from records")
    assert r_agg.documents == {other}

    r_unnest = sql_tool(agent_conn, "select unnest(sources) from records")
    assert r_unnest.element_ids == {e}

    # A row cut off past MAX_CHARS does not contribute its id.
    r_cut = sql_tool(agent_conn,
                     f"select id, repeat('x', 12000) as pad from documents where id in ({doc}, {other}) order by id")
    assert r_cut.documents == {doc}


def test_correction_tools_are_hidden_by_default():
    assert [t["function"]["name"] for t in tools_for()] == ["sql", "search", "open"]
    assert "facts" in tools_for()[0]["function"]["description"]
    assert [t["function"]["name"] for t in tools_for(allow_corrections=True)] == [
        "sql", "search", "open", "correct_record", "state_fact", "retract_fact", "merge_entities", "confirm_payment",
    ]


def test_open_tool_keeps_target_element_when_preceding_elements_exceed_max_chars(conn, doc):
    # Six ~4,500-char PDF pages: opening page 5 with around=4 must include page 5 itself (not chop it after pages 1-3).
    ids = [_element(conn, doc, f"PAGE_{i} " + ("x" * 4400), page=i) for i in range(1, 7)]
    result = open_tool(conn, ids[4], around=4)
    assert ids[4] in result.elements
    assert f"> [e{ids[4]}]" in result.text and "PAGE_5" in result.text
    assert ids[3] in result.elements  # immediate neighbor fits too


def test_search_tool_centers_snippet_on_late_match(conn, doc, query_vector):
    body = ("Table of Contents introductory text " * 60) + "Adjusted EBITDA $3,725 million" + (" trailing notes " * 40)
    e = _element(conn, doc, body, page=47, vec=_hot(0))
    result = search_tool(conn, "Adjusted EBITDA")
    line = result.text.splitlines()[0]
    snippet = line.split(": ", 1)[1]
    assert f"[e{e}]" in line and "3,725" in snippet and len(snippet) <= 300


def test_search_and_open_include_sheet_and_row_locator_in_header(conn, doc, query_vector):
    from psycopg.types.json import Jsonb

    e = conn.execute(
        "insert into elements (document_id, kind, text, locator, embedding) values (%s, 'row', %s, %s, %s::vector) "
        "returning id",
        [doc, "Line Item: NOI | Oct: 889419.52", Jsonb({"sheet": "Summary_PnL", "row": 31}), str(_hot(0))],
    ).fetchone()["id"]
    assert "Summary_PnL!r31" in search_tool(conn, "NOI").text
    assert "Summary_PnL!r31" in open_tool(conn, e, around=0).text
