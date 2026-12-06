"""Charts and headline tiles the chat makes (classeur/charts.py): wide and long forms, tiles, refusals,
month/Decimal formatting, per-team isolation, agent events, and the 3-chart cap per question."""
import secrets

import pytest
from psycopg.types.json import Jsonb

from classeur import charts
from classeur.app import _for_the_screen
from tests.test_agent import StubLLM, ask, reply


def _entity(conn, name: str) -> int:
    return conn.execute("insert into entities (kind, name) values ('company', %s) returning id", [name]).fetchone()["id"]


def _doc(conn, name: str = "inv.pdf") -> int:
    return conn.execute("insert into documents (sha256, filename, status) values (%s, %s, 'done') returning id",
                        [secrets.token_hex(8), name]).fetchone()["id"]


def _bill(conn, who: int, gross: float, when: str, *, direction: str = "received", currency: str = "EUR",
          net: float | None = None) -> int:
    doc = _doc(conn)
    return conn.execute(
        """insert into records (document_id, type, occurred_at, counterparty, direction, amount_net, amount_gross,
                                currency, fields)
           values (%s, 'invoice', %s, %s, %s, %s, %s, %s, %s) returning id""",
        [doc, when, who, direction, net, gross, currency, Jsonb({})],
    ).fetchone()["id"]


@pytest.fixture
def invoices(conn):
    """Invoices across three months and two suppliers for team 1."""
    lumen = _entity(conn, "Lumen Studio")
    atlas = _entity(conn, "Atlas Hosting")
    client = _entity(conn, "Client Corp")
    _bill(conn, lumen, 1200.50, "2026-01-10", net=1000.00)
    _bill(conn, atlas, 300.00, "2026-01-20", net=250.00)
    _bill(conn, lumen, 800.00, "2026-02-15", net=666.67)
    _bill(conn, atlas, 450.25, "2026-03-05", net=375.21)
    _bill(conn, client, 5000.00, "2026-01-25", direction="sent", net=4166.67)
    return {"lumen": lumen, "atlas": atlas, "client": client}


def test_wide_bar_chart_from_records(conn, invoices):
    res = charts.run_tool({
        "kind": "bar",
        "title": "Monthly spending (EUR)",
        "unit": "money",
        "currency": "EUR",
        "x": "month",
        "y": ["gross", "net"],
        "query": """
            select to_char(date_trunc('month', occurred_at), 'YYYY-MM') as month,
                   sum(amount_gross) as gross,
                   sum(amount_net) as net
            from records
            where type = 'invoice' and direction = 'received' and currency = 'EUR'
            group by 1 order by 1
        """,
    }, team_id=1)

    assert res.chart is not None
    assert res.summary == "Monthly spending (EUR)"
    assert res.chart == {
        "kind": "bar",
        "title": "Monthly spending (EUR)",
        "unit": "money",
        "currency": "EUR",
        "stacked": False,
        "x": ["2026-01", "2026-02", "2026-03"],
        "series": [
            {"name": "gross", "values": [1500.5, 800.0, 450.25]},
            {"name": "net", "values": [1250.0, 666.67, 375.21]},
        ],
    }
    assert "Chart shown under your answer: Monthly spending (EUR)." in res.text
    assert "month | gross | net" in res.text
    assert "2026-01 | 1500.5 | 1250" in res.text
    assert "Do not draw the chart in text." in res.text


def test_long_form_pivots_series_with_missing_cells_as_null(conn, invoices):
    res = charts.run_tool({
        "kind": "bar",
        "title": "Spending by supplier",
        "unit": "money",
        "currency": "EUR",
        "stacked": True,
        "x": "month",
        "series": "supplier",
        "query": """
            select to_char(date_trunc('month', r.occurred_at), 'YYYY-MM') as month,
                   e.name as supplier,
                   sum(r.amount_gross) as total
            from records r
            join entities e on e.id = r.counterparty
            where r.type = 'invoice' and r.direction = 'received'
            group by 1, 2
            order by 1, 2
        """,
    }, team_id=1)

    assert res.chart is not None
    assert res.chart["stacked"] is True
    assert res.chart["x"] == ["2026-01", "2026-02", "2026-03"]
    assert res.chart["series"] == [
        {"name": "Atlas Hosting", "values": [300.0, None, 450.25]},
        {"name": "Lumen Studio", "values": [1200.5, 800.0, None]},
    ]


def test_month_labels_become_yyyy_mm_and_decimal_becomes_float(conn, invoices):
    res = charts.run_tool({
        "kind": "line",
        "title": "Monthly trend",
        "unit": "money",
        "currency": "EUR",
        "x": "month",
        "y": ["total"],
        "query": """
            select date_trunc('month', occurred_at) as month,
                   sum(amount_gross) as total
            from records
            where type = 'invoice' and direction = 'received'
            group by 1 order by 1
        """,
    }, team_id=1)

    assert res.chart is not None
    assert res.chart["x"] == ["2026-01", "2026-02", "2026-03"]
    vals = res.chart["series"][0]["values"]
    assert vals == [1500.5, 800.0, 450.25]
    assert all(type(v) is float for v in vals)

    # Non-first-of-month dates stay YYYY-MM-DD.
    daily = charts.run_tool({
        "kind": "line",
        "title": "Daily bills",
        "unit": "money",
        "currency": "EUR",
        "x": "day",
        "y": ["total"],
        "query": """
            select occurred_at::date as day, sum(amount_gross) as total
            from records
            where type = 'invoice' and direction = 'received'
            group by 1 order by 1
        """,
    }, team_id=1)
    assert daily.chart is not None
    assert daily.chart["x"] == ["2026-01-10", "2026-01-20", "2026-02-15", "2026-03-05"]


def test_tiles_payload_with_note_and_currency(conn, invoices):
    res = charts.run_tool({
        "kind": "tiles",
        "title": "Q1 snapshot",
        "unit": "money",
        "query": """
            select 'Spent' as label, sum(amount_gross) as value, '4 invoices' as note, 'EUR' as currency
            from records where type = 'invoice' and direction = 'received'
            union all
            select 'Invoiced' as label, sum(amount_gross) as value, '1 invoice' as note, 'EUR' as currency
            from records where type = 'invoice' and direction = 'sent'
        """,
    }, team_id=1)

    assert res.chart == {
        "kind": "tiles",
        "title": "Q1 snapshot",
        "unit": "money",
        "tiles": [
            {"label": "Spent", "value": 2750.75, "note": "4 invoices", "currency": "EUR"},
            {"label": "Invoiced", "value": 5000.0, "note": "1 invoice", "currency": "EUR"},
        ],
    }
    assert "label | value | currency | note" in res.text


def test_refusals(conn, invoices):
    # Non-select statement.
    r = charts.run_tool({
        "kind": "bar", "title": "Bad", "x": "a", "y": ["b"],
        "query": "delete from records",
    }, team_id=1)
    assert r.chart is None and r.summary == "error" and r.text.startswith("error:")

    # Chained statement.
    r = charts.run_tool({
        "kind": "bar", "title": "Chained", "x": "a", "y": ["b"],
        "query": "select 'a' as a, 1 as b; select 'c' as a, 2 as b",
    }, team_id=1)
    assert r.chart is None and r.summary == "error"

    # 61 x points in wide form.
    r = charts.run_tool({
        "kind": "bar", "title": "Too many points", "x": "n", "y": ["v"],
        "query": "select g::text as n, g as v from generate_series(1, 61) g",
    }, team_id=1)
    assert r.chart is None and "60" in r.text

    # 7 series in long form.
    r = charts.run_tool({
        "kind": "bar", "title": "Too many series", "x": "m", "series": "s",
        "query": "select '2026-01' as m, 'S' || g as s, g as v from generate_series(1, 7) g",
    }, team_id=1)
    assert r.chart is None and "6 series" in r.text

    # 7 series in wide form.
    r = charts.run_tool({
        "kind": "bar", "title": "Too many y", "x": "m",
        "y": ["y1", "y2", "y3", "y4", "y5", "y6", "y7"],
        "query": "select 'a' as m, 1 y1, 2 y2, 3 y3, 4 y4, 5 y5, 6 y6, 7 y7",
    }, team_id=1)
    assert r.chart is None and "6" in r.text

    # Non-numeric y column.
    r = charts.run_tool({
        "kind": "bar", "title": "Text y", "x": "m", "y": ["v"],
        "query": "select 'a' as m, 'hello' as v",
    }, team_id=1)
    assert r.chart is None and "numeric" in r.text

    # Money chart without currency.
    r = charts.run_tool({
        "kind": "bar", "title": "No currency", "unit": "money", "x": "m", "y": ["v"],
        "query": "select 'a' as m, 10 as v",
    }, team_id=1)
    assert r.chart is None and "currency" in r.text

    # Duplicate x labels in wide form.
    r = charts.run_tool({
        "kind": "bar", "title": "Dup x", "x": "m", "y": ["v"],
        "query": "select '2026-01' as m, 10 as v union all select '2026-01' as m, 20 as v",
    }, team_id=1)
    assert r.chart is None and "duplicate" in r.text

    # Tiles with 5 rows.
    r = charts.run_tool({
        "kind": "tiles", "title": "Too many tiles",
        "query": "select 'T' || g as label, g as value from generate_series(1, 5) g",
    }, team_id=1)
    assert r.chart is None and "4" in r.text


def test_second_team_sees_none_of_team_ones_rows(conn, conn2, invoices):
    team2 = conn2.execute("select current_team() as id").fetchone()["id"]
    query = """
        select to_char(date_trunc('month', occurred_at), 'YYYY-MM') as month,
               sum(amount_gross) as total
        from records
        where type = 'invoice'
        group by 1 order by 1
    """
    team1_res = charts.run_tool({
        "kind": "bar", "title": "Spending", "unit": "money", "currency": "EUR",
        "x": "month", "y": ["total"], "query": query,
    }, team_id=1)
    assert team1_res.chart is not None and len(team1_res.chart["x"]) == 3

    team2_res = charts.run_tool({
        "kind": "bar", "title": "Spending", "unit": "money", "currency": "EUR",
        "x": "month", "y": ["total"], "query": query,
    }, team_id=team2)
    assert team2_res.chart is None
    assert "no rows" in team2_res.text


def test_agent_yields_step_chart_answer_and_for_the_screen_passes_chart_through(conn, invoices):
    call_args = {
        "kind": "bar",
        "title": "Monthly spending",
        "unit": "money",
        "currency": "EUR",
        "x": "month",
        "y": ["total"],
        "query": """
            select to_char(date_trunc('month', occurred_at), 'YYYY-MM') as month,
                   sum(amount_gross) as total
            from records
            where type = 'invoice' and direction = 'received'
            group by 1 order by 1
        """,
    }
    llm = StubLLM([reply(calls=[("show_chart", call_args)]), reply("Spending peaked in January at 1,500.50 EUR.")])
    events = ask(conn, llm, "How did my spending evolve?", extra_tools={charts.TOOL_NAME: charts.make_tool(1)})

    assert [e["type"] for e in events] == ["step", "chart", "answer"]
    assert events[0]["tool"] == "show_chart" and events[0]["summary"] == "Monthly spending"
    assert events[1]["chart"]["title"] == "Monthly spending"
    assert events[1]["chart"]["x"] == ["2026-01", "2026-02", "2026-03"]
    assert "show_chart" in [t["function"]["name"] for t in llm.calls[0]["tools"]]
    # Non-admin screen receives chart event unchanged.
    assert _for_the_screen(conn, events[1], admin=False) == events[1]


def test_fourth_chart_in_one_question_is_refused(conn, invoices):
    call_args = {
        "kind": "bar",
        "title": "Simple",
        "x": "m",
        "y": ["v"],
        "query": "select '2026-01' as m, 10 as v",
    }
    llm = StubLLM([
        reply(calls=[
            ("show_chart", {**call_args, "title": "Chart 1"}),
            ("show_chart", {**call_args, "title": "Chart 2"}),
            ("show_chart", {**call_args, "title": "Chart 3"}),
            ("show_chart", {**call_args, "title": "Chart 4"}),
        ]),
        reply("Shown three charts."),
    ])
    events = ask(conn, llm, "Show four charts", extra_tools={charts.TOOL_NAME: charts.make_tool(1)})

    chart_events = [e for e in events if e["type"] == "chart"]
    step_events = [e for e in events if e["type"] == "step"]
    assert len(chart_events) == 3
    assert [c["chart"]["title"] for c in chart_events] == ["Chart 1", "Chart 2", "Chart 3"]
    assert len(step_events) == 4
    assert [s["failed"] for s in step_events] == [False, False, False, True]
    assert "at most 3 charts" in step_events[3]["result"]
