"""Charts and headline tiles the chat draws from a team's own data.

The model never writes HTML, SVG or JavaScript: it calls show_chart with a small spec and one read-only SQL query.
This module runs that query under the team's restricted agent login (same safety guards as agent_tools.sql_tool),
shapes and validates the numbers, and returns a JSON payload for the React chart component plus a small pipe table
so the model can describe the same numbers in words.
"""
from __future__ import annotations

import math
import re
import threading
from collections.abc import Callable
from datetime import date, datetime, timezone
from decimal import Decimal

import psycopg

from classeur import agent_tools
from classeur.agent_tools import SQL_DEADLINE_S, ToolResult

TOOL_NAME = "show_chart"
MAX_CHARTS_PER_TURN = 3
MAX_TITLE_LEN = 80
MAX_LABEL_LEN = 40
MAX_NOTE_LEN = 80
MAX_X_POINTS = 60
MAX_SERIES = 6
MAX_TILES = 4

KINDS = ("bar", "line", "tiles")
UNITS = ("money", "count", "number", "percent")
ALLOWED_ARGS = frozenset({"kind", "title", "query", "x", "y", "series", "stacked", "unit", "currency"})
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
# Postgres OIDs for int8, int2, int4, float4, float8, numeric.
_NUMERIC_TYPE_CODES = frozenset({20, 21, 23, 700, 701, 1700})
_UNKNOWN_TYPE_CODE = 705


class ChartError(Exception):
    """A clear error returned to the model so it can fix its call."""


def tool_spec() -> dict:
    return agent_tools._tool(
        TOOL_NAME,
        "Show a bar chart, line chart, or 2 to 4 headline tiles under your answer, drawn from a read-only SQL query "
        "on the same tables as the sql tool. Use show_chart when the answer is a trend over time or a comparison of "
        "a few items, or when the user asks for a chart, graph or visual. Use kind 'tiles' for 2 to 4 headline "
        "figures (query columns: label, value, optional note, optional currency). Still give the key numbers in words "
        "in your answer, and do not draw charts in text. One currency per chart: filter by currency in SQL or make "
        "one chart per currency; never mix or convert currencies. Format months as "
        "to_char(date_trunc('month', occurred_at), 'YYYY-MM'). Keep at most 12 to 15 bars and group the rest as "
        "'Other' in SQL if needed. For unit 'percent', return ratios (e.g. 0.25 for 25%). "
        "Worked example for monthly spending in EUR: kind='bar', title='Monthly spending (EUR)', unit='money', "
        "currency='EUR', x='month', y=['total'], query=\"select to_char(date_trunc('month', occurred_at), 'YYYY-MM') "
        "as month, sum(amount_gross) as total from records where type in ('invoice', 'receipt') and direction = "
        "'received' and currency = 'EUR' and occurred_at >= date_trunc('year', current_date) group by 1 order by 1\".",
        {
            "kind": {"type": "string", "enum": list(KINDS),
                     "description": "bar, line, or tiles (2 to 4 headline figures)"},
            "title": {"type": "string", "description": "short chart title, 1 to 80 characters"},
            "query": {"type": "string", "description": "one read-only SQL statement over the sql tool's tables"},
            "x": {"type": "string", "description": "bar/line: column holding x-axis labels (not for tiles)"},
            "y": {"type": "array", "items": {"type": "string"},
                  "description": "bar/line wide form: 1 to 6 numeric columns, one series each"},
            "series": {"type": "string",
                       "description": "bar/line long form instead of y: column naming each series; one other numeric column holds the values"},
            "stacked": {"type": "boolean", "description": "bar only: stack series (default false)"},
            "unit": {"type": "string", "enum": list(UNITS),
                     "description": "value formatting: money, count, number (default), or percent (ratios like 0.25)"},
            "currency": {"type": "string",
                         "description": "3-letter ISO currency code (e.g. EUR, USD), required when unit is money"},
        },
        ["kind", "title", "query"],
    )


def _clean_text(value, limit: int) -> str:
    return " ".join(str(value).split())[:limit]


def _parse_currency(value, field_name: str = "currency") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ChartError(f"{field_name} must be a 3-letter ISO code like EUR or USD")
    code = value.strip().upper()
    if not code:
        return None
    if not CURRENCY_RE.fullmatch(code):
        raise ChartError(f"{field_name} must be a 3-letter ISO code like EUR or USD (got {value!r})")
    return code


def _as_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    return None


def _format_labels(values: list) -> list[str]:
    dates = [_as_date(v) for v in values]
    month_only = bool(values) and all(d is not None and d.day == 1 for d in dates)
    labels: list[str] = []
    for raw, d in zip(values, dates, strict=True):
        if d is not None:
            labels.append(d.strftime("%Y-%m") if month_only else d.isoformat())
        elif raw is None:
            labels.append("-")
        else:
            text = _clean_text(raw, MAX_LABEL_LEN)
            labels.append(text or "-")
    return labels


def _is_numeric_col(col, rows: list[tuple], idx: int) -> bool:
    if col.type_code in _NUMERIC_TYPE_CODES:
        return True
    if col.type_code == _UNKNOWN_TYPE_CODE and all(r[idx] is None for r in rows):
        return True
    return False


def _to_number(value, col_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ChartError(f"column {col_name!r} must be numeric (got {type(value).__name__})")
    num = float(value)
    if not math.isfinite(num):
        raise ChartError(f"column {col_name!r} contains a non-finite number")
    return num


def _fmt_num(value: float | None) -> str:
    if value is None:
        return ""
    if value.is_integer():
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _pipe_cell(text: str) -> str:
    return text.replace("|", "/")


def _col_index(desc: list, name: str) -> int:
    exact = [i for i, c in enumerate(desc) if c.name == name]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ChartError(f"column {name!r} appears more than once in query results; give each column a unique alias")
    lower = [i for i, c in enumerate(desc) if c.name.lower() == name.lower()]
    if len(lower) == 1:
        return lower[0]
    if len(lower) > 1:
        raise ChartError(f"column {name!r} appears more than once in query results; give each column a unique alias")
    got = ", ".join(c.name for c in desc) or "(none)"
    raise ChartError(f"column {name!r} not found in query results (got: {got})")


def _optional_col(desc: list, name: str) -> int | None:
    matches = [i for i, c in enumerate(desc) if c.name.lower() == name.lower()]
    if len(matches) > 1:
        raise ChartError(f"column {name!r} appears more than once in query results")
    return matches[0] if matches else None


def _validate_args(args: dict) -> dict:
    unknown = set(args) - ALLOWED_ARGS
    if unknown:
        raise ChartError(f"unexpected argument {sorted(unknown)[0]!r}")

    kind = args.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ChartError(f"kind must be one of {', '.join(KINDS)}")

    raw_title = args.get("title")
    if not isinstance(raw_title, str):
        raise ChartError("title must be a string of 1 to 80 characters")
    title = " ".join(raw_title.split())
    if not 1 <= len(title) <= MAX_TITLE_LEN:
        raise ChartError(f"title must be 1 to {MAX_TITLE_LEN} characters")

    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ChartError("query must be a non-empty SQL statement")
    if not agent_tools.reads_only(query):
        raise ChartError("only a statement that starts with select, with, values or table runs here")

    unit = args.get("unit")
    if unit is None:
        unit = "number"
    if not isinstance(unit, str) or unit not in UNITS:
        raise ChartError(f"unit must be one of {', '.join(UNITS)}")

    currency = _parse_currency(args.get("currency"))
    if kind in ("bar", "line") and unit == "money" and not currency:
        raise ChartError("currency is required when unit is 'money' (e.g. 'EUR', 'USD'); one currency per chart")

    stacked = args.get("stacked")
    if stacked is None:
        stacked = False
    if not isinstance(stacked, bool):
        raise ChartError("stacked must be a boolean")
    if stacked and kind != "bar":
        raise ChartError("stacked is only supported for bar charts")

    x = args.get("x")
    y = args.get("y")
    series = args.get("series")

    if kind == "tiles":
        if x is not None or y is not None or series is not None:
            raise ChartError("tiles charts do not take x, y, or series; return columns label, value, and optional note, currency")
        return {"kind": kind, "title": title, "query": query, "unit": unit, "currency": currency,
                "stacked": False, "x": None, "y": None, "series": None}

    if not isinstance(x, str) or not x.strip():
        raise ChartError("bar and line charts require x (the label column name)")
    x = x.strip()

    if y is not None and series is not None:
        raise ChartError("pass either y (wide form) or series (long form), not both")
    if y is None and series is None:
        raise ChartError("bar and line charts require either y (1 to 6 numeric columns) or series (series name column)")

    if y is not None:
        if not isinstance(y, list) or not all(isinstance(col, str) and col.strip() for col in y):
            raise ChartError("y must be a list of 1 to 6 column names")
        y = [col.strip() for col in y]
        if not 1 <= len(y) <= MAX_SERIES:
            raise ChartError(f"y must have 1 to {MAX_SERIES} columns (got {len(y)})")
        y_lower = [col.lower() for col in y]
        if len(set(y_lower)) != len(y):
            raise ChartError("duplicate column name in y")
        if x.lower() in y_lower:
            raise ChartError(f"x column {x!r} cannot also appear in y")
    else:
        if not isinstance(series, str) or not series.strip():
            raise ChartError("series must be a column name")
        series = series.strip()
        if series.lower() == x.lower():
            raise ChartError("series column must be different from x")

    return {"kind": kind, "title": title, "query": query, "unit": unit, "currency": currency,
            "stacked": stacked, "x": x, "y": y, "series": series}


def _run_query(team_id: int, query: str, row_cap: int, *, deadline: float) -> tuple[list, list[tuple]]:
    conn = agent_tools.open_agent_connection(team_id)
    timer = threading.Timer(deadline, conn.cancel_safe)
    timer.start()
    try:
        with conn.transaction():
            cur = conn.cursor()
            rows: list[tuple] = []
            for row in cur.stream(query):
                rows.append(row)
                if len(rows) >= row_cap:
                    break
            desc = list(cur.description or [])
    except psycopg.errors.QueryCanceled as exc:
        raise ChartError(f"the query took longer than {deadline:g} s and was cancelled") from exc
    except psycopg.Error as exc:
        if "multiple commands" in str(exc):
            raise ChartError("one statement per show_chart call") from exc
        raise ChartError(str(exc.diag.message_primary or exc)) from exc
    finally:
        timer.cancel()
        conn.close()
    return desc, rows


def _build_tiles(spec: dict, desc: list, rows: list[tuple]) -> tuple[dict, str]:
    if not rows:
        raise ChartError("the query returned no rows")
    if len(rows) > MAX_TILES:
        raise ChartError(f"tiles support at most {MAX_TILES} rows; narrow your query to 1 to {MAX_TILES} rows")

    label_i = _col_index(desc, "label")
    value_i = _col_index(desc, "value")
    note_i = _optional_col(desc, "note")
    cur_i = _optional_col(desc, "currency")

    if not _is_numeric_col(desc[value_i], rows, value_i):
        raise ChartError("column 'value' must be numeric")

    labels = _format_labels([r[label_i] for r in rows])
    tiles: list[dict] = []
    for row, label in zip(rows, labels, strict=True):
        val = _to_number(row[value_i], "value")
        note = None
        if note_i is not None and row[note_i] is not None:
            cleaned = _clean_text(row[note_i], MAX_NOTE_LEN)
            note = cleaned or None
        row_cur = _parse_currency(row[cur_i], "currency") if cur_i is not None else None
        tile_cur = (row_cur or spec["currency"]) if spec["unit"] == "money" else None
        if spec["unit"] == "money" and not tile_cur:
            raise ChartError("currency is required when unit is 'money' (pass currency or include a currency column)")
        tiles.append({"label": label, "value": val, "note": note, "currency": tile_cur})

    payload = {"kind": "tiles", "title": spec["title"], "unit": spec["unit"], "tiles": tiles}
    has_cur = any(t["currency"] for t in tiles)
    has_note = any(t["note"] for t in tiles)
    headers = ["label", "value", *(["currency"] if has_cur else []), *(["note"] if has_note else [])]
    lines = [" | ".join(headers)]
    for t in tiles:
        cells = [_pipe_cell(t["label"]), _fmt_num(t["value"])]
        if has_cur:
            cells.append(t["currency"] or "")
        if has_note:
            cells.append(_pipe_cell(t["note"] or ""))
        lines.append(" | ".join(cells))
    return payload, "\n".join(lines)


def _build_wide(spec: dict, desc: list, rows: list[tuple]) -> tuple[dict, str]:
    if not rows:
        raise ChartError("the query returned no rows")
    if len(rows) > MAX_X_POINTS:
        raise ChartError(f"at most {MAX_X_POINTS} x points are allowed; group by month or limit rows in SQL")

    x_i = _col_index(desc, spec["x"])
    y_indices = [_col_index(desc, col) for col in spec["y"]]
    for col, idx in zip(spec["y"], y_indices, strict=True):
        if not _is_numeric_col(desc[idx], rows, idx):
            raise ChartError(f"column {col!r} must be numeric")

    x_labels = _format_labels([r[x_i] for r in rows])
    seen: set[str] = set()
    for label in x_labels:
        if label in seen:
            raise ChartError(f"duplicate x label {label!r} in wide form; aggregate with GROUP BY in SQL")
        seen.add(label)

    series = [
        {"name": _clean_text(col, MAX_LABEL_LEN) or col[:MAX_LABEL_LEN], "values": [_to_number(r[idx], col) for r in rows]}
        for col, idx in zip(spec["y"], y_indices, strict=True)
    ]
    return _series_payload_and_table(spec, x_labels, series)


def _build_long(spec: dict, desc: list, rows: list[tuple]) -> tuple[dict, str]:
    if not rows:
        raise ChartError("the query returned no rows")

    x_i = _col_index(desc, spec["x"])
    s_i = _col_index(desc, spec["series"])
    others = [i for i in range(len(desc)) if i not in (x_i, s_i)]
    if not others:
        raise ChartError("long form requires one numeric value column besides x and series")

    numeric_others = [i for i in others if _is_numeric_col(desc[i], rows, i)]
    if not numeric_others:
        other_names = ", ".join(desc[i].name for i in others)
        raise ChartError(f"no numeric value column found besides x and series (found: {other_names})")
    if len(numeric_others) > 1:
        names = ", ".join(desc[i].name for i in numeric_others)
        raise ChartError(f"long form requires exactly one numeric value column besides x and series (found: {names})")
    val_i = numeric_others[0]
    val_name = desc[val_i].name

    formatted_x = _format_labels([r[x_i] for r in rows])
    x_order: list[str] = []
    x_seen: set[str] = set()
    series_order: list[str] = []
    series_seen: set[str] = set()
    grid: dict[tuple[str, str], float | None] = {}

    for row, x_label in zip(rows, formatted_x, strict=True):
        raw_series = row[s_i]
        s_name = "-" if raw_series is None else (_clean_text(raw_series, MAX_LABEL_LEN) or "-")
        if x_label not in x_seen:
            x_seen.add(x_label)
            x_order.append(x_label)
            if len(x_order) > MAX_X_POINTS:
                raise ChartError(f"at most {MAX_X_POINTS} x points are allowed; group by month or limit rows in SQL")
        if s_name not in series_seen:
            series_seen.add(s_name)
            series_order.append(s_name)
            if len(series_order) > MAX_SERIES:
                raise ChartError(
                    f"at most {MAX_SERIES} series are allowed; filter or group the rest as 'Other' in SQL"
                )
        key = (s_name, x_label)
        if key in grid:
            raise ChartError(f"duplicate row for ({x_label!r}, {s_name!r}); aggregate with GROUP BY in SQL")
        grid[key] = _to_number(row[val_i], val_name)

    series = [
        {"name": s_name, "values": [grid.get((s_name, x_label), None) for x_label in x_order]}
        for s_name in series_order
    ]
    return _series_payload_and_table(spec, x_order, series)


def _series_payload_and_table(spec: dict, x_labels: list[str], series: list[dict]) -> tuple[dict, str]:
    payload = {
        "kind": spec["kind"],
        "title": spec["title"],
        "unit": spec["unit"],
        "currency": spec["currency"] if spec["unit"] == "money" else None,
        "stacked": spec["stacked"] if spec["kind"] == "bar" else False,
        "x": x_labels,
        "series": series,
    }
    headers = [_pipe_cell(spec["x"]), *(_pipe_cell(s["name"]) for s in series)]
    lines = [" | ".join(headers)]
    for i, label in enumerate(x_labels):
        cells = [_pipe_cell(label), *(_fmt_num(s["values"][i]) for s in series)]
        lines.append(" | ".join(cells))
    return payload, "\n".join(lines)


def run_tool(args: dict, *, team_id: int, deadline: float = SQL_DEADLINE_S) -> ToolResult:
    """Validates `args`, runs the SQL query as the team's agent login, and returns a chart ToolResult."""
    try:
        spec = _validate_args(args)
        if spec["kind"] == "tiles":
            row_cap = MAX_TILES + 1
        elif spec["y"] is not None:
            row_cap = MAX_X_POINTS + 1
        else:
            row_cap = MAX_SERIES * (MAX_X_POINTS + 1)

        desc, rows = _run_query(team_id, spec["query"], row_cap, deadline=deadline)
        if spec["kind"] == "tiles":
            payload, table = _build_tiles(spec, desc, rows)
        elif spec["y"] is not None:
            payload, table = _build_wide(spec, desc, rows)
        else:
            payload, table = _build_long(spec, desc, rows)
    except ChartError as exc:
        return ToolResult(f"error: {exc}", "error")
    except Exception as exc:
        return ToolResult(f"error: {type(exc).__name__}: {exc}", "error")

    text = f"Chart shown under your answer: {spec['title']}.\n{table}\nDo not draw the chart in text."
    return ToolResult(text, spec["title"], chart=payload)


def make_tool(team_id: int, *, max_charts: int = MAX_CHARTS_PER_TURN) -> tuple[dict, Callable[[dict], ToolResult]]:
    """Returns (spec, handler) for agent.answer's extra_tools, capping charts per question at `max_charts`."""
    shown = 0

    def handler(args: dict) -> ToolResult:
        nonlocal shown
        if shown >= max_charts:
            return ToolResult(f"error: at most {max_charts} charts per question", "error")
        result = run_tool(args, team_id=team_id)
        if result.chart is not None:
            shown += 1
        return result

    return tool_spec(), handler
