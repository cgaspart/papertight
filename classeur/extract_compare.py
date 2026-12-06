"""Phase 6's extraction comparison: Qwen3.8-27B and DeepSeek-V4.1-Flash re-read the documents through OpenRouter
(zero retention, DeepInfra only) with today's extraction code, each into its own scratch database restored from the
2026-11-24 dump. Each database is then scored with the phase 3 extraction key, next to Qwen's stored 4-bit answers.

    python -m classeur.extract_compare probe --model deepseek --document 6
    python -m classeur.extract_compare run --model deepseek
    python -m classeur.extract_compare resolve            # the stored column: resolve only
    python -m classeur.extract_compare score --out data/bench/phase6/extract-deepseek.json

Every command refuses any database but classeur_extract_*.
"""
import argparse
import json
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from psycopg import Connection

from classeur.agent import MODELS, OPENROUTER_URL, PROVIDER
from classeur.extraction import (PROVIDER_STRICT, extract_document, needs_extraction,
                                 openrouter_complete as _openrouter_complete)
from classeur.http import request_json

TODAY = date(2026, 11, 24)
CAP_USD = 0.50
EXTRACT_MODELS = {**MODELS, "mimo-flash": "xiaomi/mimo-v2.6-flash"}
# Historical Qwen3.8-27B model-card sampling for phase 6's Qwen comparison.
QWEN_SAMPLING = {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0, "presence_penalty": 1.5}
# DeepSeek's recommended sampling from its model card (used in phase 6c); override with --temperature 0.0 for extraction.
DEEPSEEK_SAMPLING = {"temperature": 1.0, "top_p": 0.95}
APART = {39, 41}  # reported apart: the stored column has no #39 answer and an older #41
_STRIP = ("chat_template_kwargs", "reasoning_effort", *QWEN_SAMPLING)


def openrouter_body(body: dict, model: str, *, temperature: float | None = None, reasoning: str = "off") -> dict:
    """Rewrites `extraction.request_body` for a chosen comparison model and sampling on OpenRouter."""
    out = {k: v for k, v in body.items() if k not in _STRIP}
    sampling = {"temperature": temperature} if temperature is not None else (
        QWEN_SAMPLING if model == "qwen" else DEEPSEEK_SAMPLING)
    reason = {"enabled": False} if reasoning == "off" else {"effort": reasoning}
    return out | sampling | {
        "model": EXTRACT_MODELS[model], "provider": PROVIDER_STRICT, "reasoning": reason,
        "usage": {"include": True}}


def openrouter_complete(model: str, log: list[dict], *, http=request_json, retries: int = 2,
                        pause: float = 10.0, temperature: float | None = None,
                        reasoning: str = "off") -> Callable[[dict], dict]:
    """`complete(body) -> reply` for extract_document with model/sampling overrides, recording each call in `log`."""
    send = _openrouter_complete(http=http, retries=retries, pause=pause, log=log)

    def complete(body: dict) -> dict:
        return send(openrouter_body(body, model, temperature=temperature, reasoning=reasoning))

    return complete


def require_scratch(conn: Connection) -> None:
    name = conn.execute("select current_database() as d").fetchone()["d"]
    if not name.startswith(("classeur_extract_", "classeur_eval_")):
        raise SystemExit(f"This runs on a classeur_extract_* or classeur_eval_* scratch database, not {name}: point "
                         "DATABASE_URL at one.")


def documents_to_read(conn: Connection) -> list[int]:
    """The documents the extract worker would read: some elements, and not bulk mail."""
    rows = conn.execute("""select d.id, d.parsed, count(e.id) as elements from documents d
                           left join elements e on e.document_id = d.id group by d.id order by d.id""")
    return [r["id"] for r in rows if needs_extraction(r, r["elements"])]


def reread(url: str, model: str, ids: list[int], *, concurrency: int = 8, cap: float = CAP_USD,
           factory=openrouter_complete) -> dict:
    """Clears the documents' stored answers, then reads each again. A document that fails stays empty, so the score
    counts it as missed instead of crediting the old answer to the new model."""
    from classeur.db import connect

    with connect(url, team=1) as conn:
        conn.execute("update documents set extraction = null where id = any(%s)", [ids])
    spent, lock = [0.0], threading.Lock()

    def one(document_id: int) -> dict:
        result = {"id": document_id, "seconds": 0.0, "prompt": 0, "completion": 0, "cost": 0.0, "retries": 0,
                  "calls": 0, "cut": None, "error": None}
        if spent[0] >= cap:
            return result | {"error": f"skipped: the ${cap:.2f} spend cap was reached"}
        log, t0 = [], time.monotonic()
        try:
            with connect(url, team=1) as conn:
                extract_document(conn, document_id, factory(model, log), today=TODAY)
                result["cut"] = conn.execute("select (extraction->>'truncated')::boolean as t from documents "
                                             "where id = %s", [document_id]).fetchone()["t"]
        except Exception as e:  # recorded per document; the others go on
            result["error"] = f"{type(e).__name__}: {e}"
        cost = sum(c["cost"] or 0 for c in log)
        with lock:
            spent[0] += cost
        return result | {"seconds": round(time.monotonic() - t0, 2), "prompt": sum(c["prompt"] for c in log),
                         "completion": sum(c["completion"] for c in log), "cost": cost,
                         "retries": sum(c["retries"] for c in log), "calls": len(log)}

    start = time.monotonic()
    with ThreadPoolExecutor(concurrency) as pool:
        documents = list(pool.map(one, ids))
    seconds = time.monotonic() - start
    read = [d for d in documents if d["error"] is None]
    cost = sum(d["cost"] for d in documents)
    return {"documents": documents, "summary": {
        "model": EXTRACT_MODELS[model], "documents": len(documents), "failed": len(documents) - len(read),
        "seconds": round(seconds, 1), "per_minute": round(len(read) / seconds * 60, 2) if seconds else 0.0,
        "prompt": sum(d["prompt"] for d in documents), "completion": sum(d["completion"] for d in documents),
        "cost": round(cost, 6), "per_1000_documents": round(cost / len(read) * 1000, 4) if read else None}}


def score_split(conn: Connection, key: list[dict]) -> dict:
    from classeur.extract_check import score

    return {"all": score(conn, key),
            "without_39_41": score(conn, [a for a in key if a["document_id"] not in APART]),
            "only_39_41": score(conn, [a for a in key if a["document_id"] in APART])}


def main(argv: list[str] | None = None) -> int:
    from functools import partial

    from classeur.db import admin_url, apply_schema, connect_admin
    from classeur.resolve import resolve_all
    from classeur.store import data_dir

    p = argparse.ArgumentParser(prog="python -m classeur.extract_compare", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    pr = sub.add_parser("probe", help="read one document, to check DeepInfra takes the schema and the sampling")
    pr.add_argument("--model", choices=list(EXTRACT_MODELS), required=True)
    pr.add_argument("--document", type=int, required=True)
    pr.add_argument("--temperature", type=float, default=None)
    pr.add_argument("--reasoning", choices=("off", "low", "medium", "high"), default="off")
    rn = sub.add_parser("run", help="re-read every document, then resolve")
    rn.add_argument("--model", choices=list(EXTRACT_MODELS), required=True)
    rn.add_argument("--concurrency", type=int, default=8)
    rn.add_argument("--cap", type=float, default=CAP_USD)
    rn.add_argument("--temperature", type=float, default=None)
    rn.add_argument("--reasoning", choices=("off", "low", "medium", "high"), default="off")
    rn.add_argument("--tag", default=None, help="suffix for the output JSON filename")
    sub.add_parser("resolve", help="rebuild memory A from the stored answers with today's code")
    sc = sub.add_parser("score", help="score against data/bench/extraction_answers.json")
    sc.add_argument("--out", required=True)
    a = p.parse_args(argv)
    with connect_admin(team=1) as conn:
        require_scratch(conn)
        apply_schema(conn)  # a copy restored from before teams becomes team 1
        if a.command == "probe":
            log = []
            try:
                out = extract_document(conn, a.document,
                                       openrouter_complete(a.model, log, temperature=a.temperature, reasoning=a.reasoning),
                                       today=TODAY)
            except Exception as e:
                print(json.dumps({"parsed": False, "error": f"{type(e).__name__}: {e}", "calls": log}, indent=1))
                return 1
            print(json.dumps({"parsed": True, "type": out.get("type"), "calls": log}, indent=1))
        elif a.command == "run":
            factory = partial(openrouter_complete, temperature=a.temperature, reasoning=a.reasoning)
            result = reread(admin_url(), a.model, documents_to_read(conn),
                            concurrency=a.concurrency, cap=a.cap, factory=factory)
            print(f"{resolve_all(conn)} documents resolved")
            name = f"{a.model}-{a.tag}" if a.tag else a.model
            path = data_dir() / "bench" / "phase6" / f"extraction-{name}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(result, indent=1))
            print(json.dumps(result["summary"], indent=1))
        elif a.command == "resolve":
            print(f"{resolve_all(conn)} documents resolved")
        elif a.command == "score":
            key = json.loads((data_dir() / "bench" / "extraction_answers.json").read_text())
            result = score_split(conn, key)
            Path(a.out).parent.mkdir(parents=True, exist_ok=True)
            Path(a.out).write_text(json.dumps(result, indent=1))
            print(json.dumps({part: {f: f"{r['right']}/{r['checked']}" for f, r in fields.items()}
                              for part, fields in result.items()}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
