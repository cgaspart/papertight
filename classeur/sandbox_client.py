"""run_sql: the team's read-only SQL, answered by the sql-sandbox service over a DuckDB copy of the team's data. The
copy is sent again whenever teams.data_version moved; the database itself never runs the caller's SQL."""
from __future__ import annotations

import json
import os

import httpx
from psycopg import Connection

from classeur import accounts, telemetry
from classeur.agent import TABLE_NOTES


def _select(source: str, /, **types: str) -> tuple[str, dict[str, str]]:  # /: facts and links have a source column
    return f"select {', '.join(types)} from {source}", types


_FACT = dict(id="BIGINT", subject="BIGINT", predicate="VARCHAR", object="BIGINT", value="VARCHAR",
             happens_at="TIMESTAMPTZ", stated_at="TIMESTAMPTZ", record_id="BIGINT", source="BIGINT",
             confidence="DOUBLE", title="VARCHAR")
_MONEY = "DECIMAL(14,2)"

# Table name -> (the rows, read as classeur_app inside the team, so its row rules apply; each column's DuckDB type).
# The columns the chat model's agent_a views show.
SNAPSHOT: dict[str, tuple[str, dict[str, str]]] = {
    "documents": _select("documents", id="BIGINT", parent_id="BIGINT", filename="VARCHAR", mime="VARCHAR",
                         kind="VARCHAR", method="VARCHAR", status="VARCHAR", created_at="TIMESTAMPTZ"),
    "entities": _select("entities", id="BIGINT", kind="VARCHAR", name="VARCHAR", is_me="BOOLEAN", identifiers="JSON",
                        aliases="VARCHAR[]", attributes="JSON"),
    "records": _select("records", id="BIGINT", document_id="BIGINT", type="VARCHAR", occurred_at="TIMESTAMPTZ",
                       counterparty="BIGINT", direction="VARCHAR", amount_net=_MONEY, amount_tax=_MONEY,
                       amount_gross=_MONEY, currency="VARCHAR", fields="JSON", sources="BIGINT[]", confidence="DOUBLE",
                       own_entity="BIGINT"),
    "facts": _select("facts", **_FACT),
    "links": _select("links", id="BIGINT", type="VARCHAR", from_entity="BIGINT", from_record="BIGINT",
                     to_entity="BIGINT", to_record="BIGINT", record_id="BIGINT", source="BIGINT", confidence="DOUBLE"),
    "current_facts": _select("current_facts", **_FACT),
    "invoice_payments": _select("invoice_payments", invoice_id="BIGINT", document_id="BIGINT", currency="VARCHAR",
                                paid_amount=_MONEY, remaining_amount=_MONEY, payment_status="VARCHAR",
                                paid_on="TIMESTAMPTZ"),
    "payment_evidence": _select("(select *, confirmation_id is not null as confirmed from payment_evidence "
                                "where applies) e", invoice_id="BIGINT", bank_line_id="BIGINT", document_id="BIGINT",
                                label="VARCHAR", occurred_at="TIMESTAMPTZ", bank_amount=_MONEY, bank_currency="VARCHAR",
                                bank_allocated=_MONEY, invoice_amount=_MONEY, invoice_currency="VARCHAR",
                                confirmed="BOOLEAN"),
}

# What each table holds: the chat model's notes, less its advice to read elements (not in this copy, see JOINS).
NOTES = TABLE_NOTES | {"records": TABLE_NOTES["records"].removesuffix(". Query elements directly for full coverage")}
# The copy has no foreign keys, so the description says how the tables connect.
JOINS = (
    "records.document_id = documents.id; documents.parent_id = documents.id (the email or archive a file came in)",
    "records.counterparty = entities.id (the other side); records.own_entity = entities.id (which of your companies)",
    "facts.subject and facts.object = entities.id; facts.record_id = records.id (current_facts likewise)",
    "links go from from_entity or from_record to to_entity or to_record (one of each is set; = entities.id or "
    "records.id); links.record_id = the record that stated it",
    "invoice_payments.invoice_id = records.id; payment_evidence.invoice_id and payment_evidence.bank_line_id = "
    "records.id; payment_evidence.document_id = documents.id (the bank statement)",
    "records.sources, facts.source and links.source are element ids, not in this copy: read them with open_passage",
)
# The JSON columns keep what each document said, so their keys vary: these are the usual ones.
JSON_KEYS = (
    "records.fields: summary (text) and parties (array of names) always; often number, due_date (text, "
    "'YYYY-MM-DD'), subject, payment_terms, payment_method, line_items (array of objects: description, quantity, "
    "unit_price, amount, net, tax, gross); bank_line rows: label and transaction_id",
    "entities.identifiers: emails, phones, domains, iban (arrays of text); vat, siren (text)",
    "links.type and facts.predicate are free text, mostly works_at, client_of, supplier_of, paid_by, owner_of and "
    "payment_due, payment_made, contract_ends, notice_deadline, renewal",
)
# Each one runs in tests/test_sql_sandbox.py, so the description never teaches a query DuckDB refuses.
EXAMPLES = (
    "select k, count(*) as n from (select unnest(json_keys(fields)) as k from records where type = 'invoice') "
    "group by k order by n desc",
    "select r.id, p.name from records r, unnest(from_json(r.fields->'parties', '[\"VARCHAR\"]')) as p(name)",
    "select li->>'description' as item, li->>'amount' as amount "
    "from records, unnest(from_json(fields->'line_items', '[\"JSON\"]')) as t(li)",
    "select e.name, try_cast(r.fields->>'due_date' as date) as due, i.payment_status, i.remaining_amount, i.currency "
    "from records r join entities e on e.id = r.counterparty join invoice_payments i on i.invoice_id = r.id "
    "where r.type = 'invoice' and r.direction = 'sent'",
)
_LIST = "\n".join

DESCRIPTION = f"""One read-only DuckDB SQL statement (select, with, values, table or from) over a copy of this \
workspace's data. Up to 200 rows come back as text: a header line, one line per row, then how many rows.
Tables:
{_LIST(f"- {name}({', '.join(types)}): {NOTES[name]}" for name, (_, types) in SNAPSHOT.items())}
records.type is invoice, receipt, credit_note, bank_line, contract, email, ...; direction is sent (from you) or \
received (by you). invoice_payments.payment_status is paid, partial or unmatched.
How they join:
{_LIST(f"- {line}" for line in JOINS)}
JSON keys:
{_LIST(f"- {line}" for line in JSON_KEYS)}
DuckDB, not Postgres: fields->>'key' reads a JSON field as text and fields->'parties'->>0 an array's first item; put \
(fields->'key') in brackets before IS NULL; strftime(occurred_at, '%Y-%m') formats a date; lists start at 1 \
(sources[1]). Amounts are exact decimals. Examples:
{_LIST(f"- {q}" for q in EXAMPLES)}
Never add up or compare amounts across currencies: group by currency.
Cite each document you use as {accounts.public_url("/documents/")}{{id}} (documents.id, records.document_id)."""

UNAVAILABLE = "error: SQL is not available right now"
BUSY = "error: SQL is busy right now. Try again in a moment."
TOO_LARGE = "error: this workspace is too large for run_sql"


def _client() -> httpx.Client:
    secret = os.environ.get("SQL_SANDBOX_SECRET")
    return httpx.Client(base_url=os.environ["SQL_SANDBOX_URL"], timeout=30,
                        headers={"authorization": f"Bearer {secret}"} if secret else {})


def _failed(reason: str, text: str) -> str:
    telemetry.record("mcp.sql_sandbox_error", reason=reason)  # never the query or its rows
    return text


def _version(conn: Connection, team_id: int) -> int:
    return conn.execute("select data_version from teams where id = %s", [team_id]).fetchone()["data_version"]


def _export(conn: Connection, team_id: int, cap: int) -> tuple[int, dict] | None:
    """The team's version and its tables, read in one snapshot so they agree; None when a table has over `cap` rows."""
    with conn.transaction():
        conn.execute("set transaction isolation level repeatable read")
        version = _version(conn, team_id)
        tables = {}
        for name, (sql, types) in SNAPSHOT.items():
            rows = conn.execute(f"{sql} limit {cap + 1}").fetchall()
            if len(rows) > cap:
                return None
            tables[name] = {"columns": types, "rows": rows}
    return version, tables


def run(conn: Connection, team_id: int, query: str, limits: dict) -> str:
    """The sandbox's answer as text; any failure is a sentence starting with "error:"."""
    if not os.environ.get("SQL_SANDBOX_URL"):
        return _failed("unavailable", UNAVAILABLE)
    job = {"team_id": team_id, "version": _version(conn, team_id), "query": query,
           "timeout_ms": limits["sql_timeout_ms"], "memory_mb": limits["sql_memory_mb"]}
    try:
        with _client() as client:
            r = client.post("/query", json=job)
            if r.status_code == 409:
                if (exported := _export(conn, team_id, limits["snapshot_rows"])) is None:
                    return _failed("snapshot_too_large", TOO_LARGE)
                job["version"], tables = exported
                body = json.dumps({"team_id": team_id, "version": job["version"], "tables": tables}, default=str)
                client.post("/snapshot", content=body, headers={"content-type": "application/json"}).raise_for_status()
                r = client.post("/query", json=job)
            if r.status_code == 429:
                return BUSY
            r.raise_for_status()
            answer = r.json()
    except httpx.HTTPError:
        return _failed("unavailable", UNAVAILABLE)
    return _failed(answer["reason"], answer["text"]) if answer.get("reason") else answer["text"]
