"""Extraction checked against your answer key, and timed on the rented model. Prints aggregate numbers only.

    python -m classeur.extract_check score                    # data/bench/extraction_answers.json
    python -m classeur.extract_check time [--documents 20] [--concurrency 8]   # the model of GPU_SESSION
"""
import argparse
import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal

from psycopg import Connection

from classeur.identity import norm_name

FIELDS = ("type", "direction", "own", "counterparty", "gross", "currency", "date", "paid_by")


def _read(conn: Connection, document_id: int) -> tuple[dict | None, dict | None]:
    """The document's main record, and the bank line that paid it."""
    record = conn.execute(
        """select r.id, r.type, r.direction, r.amount_gross, r.currency, r.occurred_at, e.name, e.aliases,
                  o.name as own_name, o.aliases as own_aliases
           from records r left join entities e on e.id = r.counterparty left join entities o on o.id = r.own_entity
           where r.document_id = %s and r.type <> 'bank_line' order by r.id limit 1""", [document_id]).fetchone()
    paid = record and conn.execute(
        """select b.occurred_at, b.amount_gross from links l join records b on b.id = l.to_record
           where l.type = 'paid_by' and l.from_record = %s""", [record["id"]]).fetchone()
    return record, paid


def _same_entity(expected: str | None, name: str | None, aliases: list | None) -> bool:
    """Compared without case, accents or legal form; None expects no entity at all."""
    names = {norm_name(n) for n in [name or "", *(aliases or [])]} - {""}
    return norm_name(expected or "") in names if expected else not names


def _right(field: str, expected, record: dict | None, paid: dict | None) -> bool:
    if record is None:
        return False
    if field == "counterparty":
        return _same_entity(expected, record["name"], record["aliases"])
    if field == "own":
        return _same_entity(expected, record["own_name"], record["own_aliases"])
    if field == "gross":
        return (record["amount_gross"] is None) if expected is None else record["amount_gross"] == Decimal(str(expected))
    if field == "date":
        return (record["occurred_at"].date().isoformat() if record["occurred_at"] else None) == expected
    if field == "paid_by":
        return (f"{paid['occurred_at'].date().isoformat()} {paid['amount_gross']}" if paid else None) == expected
    return record[field] == expected  # type, direction, currency


def score(conn: Connection, answers: list[dict]) -> dict:
    result = {f: {"right": 0, "checked": 0, "missed": []} for f in FIELDS}
    for answer in answers:
        record, paid = _read(conn, answer["document_id"])
        for field in FIELDS:
            if field in answer:
                result[field]["checked"] += 1
                if _right(field, answer[field], record, paid):
                    result[field]["right"] += 1
                else:
                    result[field]["missed"].append(answer["document_id"])
    return {f: r for f, r in result.items() if r["checked"]}


def time_extraction(complete: Callable[[dict], dict], bodies: list[dict], concurrency: int = 8) -> dict:
    """Sends every request `concurrency` at a time. The bodies are built beforehand: no database in the threads."""
    start = time.monotonic()
    with ThreadPoolExecutor(concurrency) as pool:
        replies = list(pool.map(complete, bodies))
    seconds = time.monotonic() - start
    usage = [r.get("usage") or {} for r in replies]
    prompt, completion = sum(u.get("prompt_tokens", 0) for u in usage), sum(u.get("completion_tokens", 0) for u in usage)
    return {"documents": len(bodies), "seconds": round(seconds, 2),
            "per_minute": round(len(bodies) / seconds * 60, 2) if seconds else 0.0,
            "prompt_tokens": prompt, "completion_tokens": completion,
            "output_tokens_per_s": round(completion / seconds, 1) if seconds else 0.0}


def main(argv: list[str] | None = None) -> None:
    from classeur.db import apply_schema, connect_admin
    from classeur.store import data_dir

    parser = argparse.ArgumentParser(prog="extract_check", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("score", help="score the stored extractions against data/bench/extraction_answers.json")
    timing = sub.add_parser("time", help="time the rented model on the first N documents it reads")
    timing.add_argument("--documents", type=int, default=20)
    timing.add_argument("--concurrency", type=int, default=8)
    args = parser.parse_args(argv)
    with connect_admin(team=1) as conn:
        apply_schema(conn)
        if args.command == "score":
            key = data_dir() / "bench" / "extraction_answers.json"
            if not key.exists():
                raise SystemExit(f"No answer key at {key}: plan Task 8 drafts it with you")
            print(json.dumps(score(conn, json.loads(key.read_text())), indent=1))
            return
        from classeur.extract_worker import EXTRACT_MODEL, REASONING, openrouter_ready
        from classeur.extraction import build_messages, openrouter_complete, request_body

        if not openrouter_ready():
            from classeur import llm as llm_cfg
            raise SystemExit(llm_cfg.not_ready_reason())
        complete = openrouter_complete()
        ids = [r["id"] for r in conn.execute(
            """select id from documents d
               where exists (select 1 from elements e where e.document_id = d.id)
                 and not coalesce((d.parsed->>'bulk')::boolean, false)
               order by id limit %s""", [args.documents])]
        bodies = [request_body(build_messages(conn, i, today=date.today())[0], REASONING, model=EXTRACT_MODEL) for i in ids]
        print(json.dumps(time_extraction(complete, bodies, args.concurrency), indent=1))


if __name__ == "__main__":
    main()
