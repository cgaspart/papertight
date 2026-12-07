"""The answer key asked of the chat agent, model after model and pass after pass, on classeur_eval (the 2026-11-24
dump restored) or a classeur_eval_* copy. Every answer goes into eval_runs; marking and the report come after. Phase 6
also scored memory B (Graphiti), removed after it; its rows keep memory 'b'.

    python -m classeur.eval_run run --run NAME --passes 3 --commit SHA
"""
import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from datetime import date

from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur.agent import DEFAULT_MODEL, MODELS, REASONING, provider_for
from classeur.eval_key import committed_fingerprint, fingerprint, load_key, rules_for

TODAY = date(2026, 11, 24)  # the key's date: every answer is asked as of that day
MEMORY = "a"  # every new row's eval_runs.memory
PER_MODEL = 2  # questions at once per model; they share the 5 connections of team 1's model login
RETRIES = 2
RETRY_PAUSE_S = 10.0
CAP_USD = 4.50
# OpenRouter refusing the account or the route (bad key, no credit, no ZDR/fp8 endpoint left): every later question
# would fail the same way, so the run stops instead of filling the grid with wrong answers.
ABORT_STATUSES = {401, 402, 403, 404}
# $ per million prompt / completion tokens on DeepInfra through OpenRouter (2026-11-24), for turns whose cost
# OpenRouter left out.
PRICES = {"deepseek": (0.11, 0.34), "qwen": (0.15, 1.875), "deepseek-1017": (0.08, 0.24), "kimi": (1.80, 9.00)}

Ask = Callable[[dict, str], Awaitable[list[dict]]]


def check_key(path: str, doc: str | None = None) -> tuple[list[dict], str]:
    doc = doc or rules_for(path)["doc"]
    sha = fingerprint(path)
    committed = committed_fingerprint(doc)
    if committed is None:  # e.g. a fresh clone: the benchmark key docs hold private data and are not published
        print(f"No fingerprint committed in {doc}: the key's date is not checked.", file=sys.stderr)
    elif sha != committed:
        raise SystemExit(f"{path} doesn't match the fingerprint committed in {doc}: the key changed after its commit.")
    return load_key(path), sha


def require_database(conn: Connection, name: str) -> None:
    current = conn.execute("select current_database() as d").fetchone()["d"]
    if current != name:
        raise SystemExit(f"This runs on {name}, not {current}: point DATABASE_URL at {name}.")


def preflight(conn: Connection) -> None:
    """Refuses to start unless every element has its vector: otherwise search would miss them and the answers would
    look normal and be wrong."""
    missing = conn.execute("select count(*) as n from elements where embedding is null and not embed_skip "
                           "and btrim(text) <> ''").fetchone()["n"]
    if missing:
        raise SystemExit(f"{missing} elements have no vector: run `python -m classeur.search backfill` on this "
                         "database first.")


def require_eval_database(conn: Connection) -> None:
    """classeur_eval, the restored dump, or a classeur_eval_* copy rebuilt from it (phase 6c)."""
    current = conn.execute("select current_database() as d").fetchone()["d"]
    if current != "classeur_eval" and not current.startswith("classeur_eval_"):
        raise SystemExit(f"This runs on classeur_eval or a classeur_eval_* copy, not {current}: point DATABASE_URL at one.")


def retryable(event: dict) -> bool:
    status = event.get("status")
    return event.get("ending") == "transport" and (status is None or status == 429 or status >= 500)


def estimate_cost(model: str, tokens: dict) -> float:
    prompt, completion = PRICES[model]
    return (tokens.get("prompt", 0) * prompt + tokens.get("completion", 0) * completion) / 1_000_000


def row_from_events(events: list[dict], model: str) -> dict:
    last = events[-1]
    answered = last["type"] == "answer"
    tokens = last.get("tokens") or {"prompt": 0, "completion": 0}
    cost = last.get("cost")
    return {
        "answer": last["text"] if answered and not last.get("blank") else None,
        "ending": last.get("ending", "error"),
        "error": None if answered else last.get("text"),
        "steps": [{k: e[k] for k in ("tool", "args", "result", "seconds", "failed")}
                  for e in events if e["type"] == "step"],
        "cited_elements": last.get("cited_elements", []) if answered else [],
        "cited_documents": last.get("cited_documents", []) if answered else [],
        "tokens_prompt": tokens.get("prompt", 0),
        "tokens_completion": tokens.get("completion", 0),
        "cost": estimate_cost(model, tokens) if cost is None else cost,
        "cost_estimated": cost is None,
        "seconds": last.get("seconds"),
    }


_INSERT = """insert into eval_runs (run, pass, question_id, memory, model, commit, key_sha256, settings, answer, ending,
               error, attempts, steps, cited_elements, cited_documents, tokens_prompt, tokens_completion, cost,
               cost_estimated, seconds)
             values (%(run)s, %(pass)s, %(question_id)s, %(memory)s, %(model)s, %(commit)s, %(key_sha256)s, %(settings)s,
               %(answer)s, %(ending)s, %(error)s, %(attempts)s, %(steps)s, %(cited_elements)s, %(cited_documents)s,
               %(tokens_prompt)s, %(tokens_completion)s, %(cost)s, %(cost_estimated)s, %(seconds)s)
             on conflict do nothing"""


async def run(conn: Connection, *, key: list[dict], run_name: str, passes: int, commit: str, key_sha: str, cap: float,
              ask: Ask, models: list[str] | None = None) -> int:
    """Asks every question not yet stored for this run; returns how many rows it wrote."""
    models = models or [DEFAULT_MODEL]
    for r in conn.execute("select distinct commit, key_sha256 from eval_runs where run = %s", [run_name]):
        if (r["commit"], r["key_sha256"]) != (commit, key_sha):
            raise SystemExit(f"Run {run_name!r} was started on commit {r['commit']} and key {r['key_sha256'][:8]}: "
                             "all its answers must come from one commit and one key. Use a new run name.")
    done = {(r["pass"], r["question_id"], r["model"]) for r in conn.execute(
        "select pass, question_id, model from eval_runs where run = %s and memory = %s", [run_name, MEMORY])}
    state = {"spent": float(conn.execute("select coalesce(sum(cost), 0) as s from eval_runs where run = %s",
                                         [run_name]).fetchone()["s"]), "written": 0, "capped": False,
             "abort": None, "ours": 0}
    gates = {m: asyncio.Semaphore(PER_MODEL) for m in models}

    async def one(n: int, entry: dict, model: str) -> None:
        async with gates[model]:
            if state["abort"]:
                return
            if state["spent"] >= cap:  # checked once a slot is free, so the cap holds however many wait
                state["capped"] = True
                return
            cost, estimated, prompt, completion = 0.0, False, 0, 0
            for attempt in range(1, RETRIES + 2):
                events = await ask(entry, model)
                row = row_from_events(events, model)
                cost += float(row["cost"])
                estimated |= row["cost_estimated"]
                prompt += row["tokens_prompt"]
                completion += row["tokens_completion"]
                state["spent"] += float(row["cost"])
                if not retryable(events[-1]) or attempt > RETRIES:
                    break
                await asyncio.sleep(RETRY_PAUSE_S)
            last = events[-1]
            if last.get("ending") == "transport" and last.get("status") in ABORT_STATUSES:
                state["abort"] = f"OpenRouter refused {model} with {last['status']}: {last.get('text')}"
                return
            if last.get("ending") == "error":  # our side (a database or login limit): not the model's answer
                state["ours"] += 1
                print(f"pass {n} q{entry['id']} {model}: not stored, it failed on our side: "
                      f"{last.get('text')}", flush=True)
                return
            row |= {"cost": cost, "cost_estimated": estimated, "tokens_prompt": prompt, "tokens_completion": completion}
            conn.execute(_INSERT, row | {
                "run": run_name, "pass": n, "question_id": entry["id"], "memory": MEMORY, "model": model,
                "commit": commit, "key_sha256": key_sha, "attempts": attempt, "steps": Jsonb(row["steps"]),
                "settings": Jsonb({"model_id": MODELS[model], "provider": provider_for(model), "reasoning": REASONING,
                                   "today": TODAY.isoformat()})})
            state["written"] += 1
            print(f"pass {n} q{entry['id']} {model}: {row['ending']}, {row['seconds']} s, ${cost:.4f}"
                  f"{f', {attempt} attempts' if attempt > 1 else ''}", flush=True)

    await asyncio.gather(*(one(n, entry, model) for n in range(1, passes + 1) for entry in key for model in models
                           if (n, entry["id"], model) not in done))
    if state["ours"]:
        print(f"{state['ours']} questions failed on our side and weren't stored: rerun to ask them again.",
              file=sys.stderr)
    if state["capped"]:
        print(f"Stopped at the ${cap:.2f} spend cap: rerun with a higher --cap to finish.", file=sys.stderr)
    if state["abort"]:
        raise SystemExit(f"{state['abort']}. The {state['written']} answers stored stay; fix it and rerun to go on.")
    return state["written"]


async def _run_live(conn: Connection, key: list[dict], sha: str, a: argparse.Namespace) -> int:
    from openai import AsyncOpenAI

    from classeur import llm as llm_cfg
    from classeur.agent import answer
    from classeur.db import connect

    preflight(conn)
    # The SDK's own retries are off: the run retries transport failures itself and counts them.
    # The configured endpoint, as the product uses it: request_kwargs decides routing (zero data retention) from it.
    if not llm_cfg.ready():
        raise SystemExit(llm_cfg.not_ready_reason())
    llm = AsyncOpenAI(base_url=llm_cfg.base_url(), api_key=llm_cfg.auth_header_key(), max_retries=0)

    async def ask(entry: dict, model: str) -> list[dict]:
        qconn = await asyncio.to_thread(connect, team=1)  # each question as the product asks it: the app's login
        try:
            return [e async for e in answer(entry["question"], model=model, history=[], conn=qconn,
                                            llm=llm, allow_corrections=False, today=TODAY)]
        finally:
            await asyncio.to_thread(qconn.close)

    try:
        return await run(conn, key=key, run_name=a.run, passes=a.passes, commit=a.commit, key_sha=sha, cap=a.cap,
                         ask=ask, models=a.models)
    finally:
        await llm.close()


def main(argv: list[str] | None = None) -> int:
    from classeur.db import apply_schema, connect_admin

    p = argparse.ArgumentParser(prog="python -m classeur.eval_run")
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="ask every question not yet stored for this run")
    r.add_argument("--run", required=True)
    r.add_argument("--passes", type=int, default=3)
    r.add_argument("--commit", required=True, help="the git commit the run is made from (git rev-parse HEAD)")
    r.add_argument("--key", default="data/bench/eval_answers.json")
    r.add_argument("--cap", type=float, default=CAP_USD, help="stop once the run's OpenRouter spend reaches this, $")
    r.add_argument("--models", type=lambda v: v.split(","), default=[DEFAULT_MODEL],
                   help=f"comma-separated, from {', '.join(MODELS)}")
    sc = sub.add_parser("score", help="score citations and ungrounded amounts, and mark turns without an answer wrong")
    sc.add_argument("--run", required=True)
    sc.add_argument("--key", default="data/bench/eval_answers.json")
    ex = sub.add_parser("export", help="write the unmarked answers for blind marking")
    ex.add_argument("--run", required=True)
    ex.add_argument("--out", default="data/bench/phase6/to_mark.jsonl")
    ex.add_argument("--key", default="data/bench/eval_answers.json")
    im = sub.add_parser("import", help="read the marks back into eval_runs")
    im.add_argument("--marks", default="data/bench/phase6/marks.jsonl")
    rp = sub.add_parser("report", help="print the aggregate tables (numbers and question ids only)")
    rp.add_argument("--run", required=True)
    rp.add_argument("--key", default="data/bench/eval_answers.json")
    fl = sub.add_parser("failures", help="write every wrong answer with its text, for local reading")
    fl.add_argument("--run", required=True)
    fl.add_argument("--out", default="data/bench/phase6/failures.md")
    fl.add_argument("--key", default="data/bench/eval_answers.json")
    a = p.parse_args(argv)
    if a.command == "run" and (unknown := set(a.models) - set(MODELS)):
        p.error(f"unknown model {', '.join(sorted(unknown))}; known: {', '.join(MODELS)}")
    from classeur.eval_marks import export_for_marking, import_marks, score_code

    with connect_admin(team=1) as conn:
        require_eval_database(conn)
        apply_schema(conn)  # a copy restored from before teams becomes team 1, with its own model login
        if a.command == "run":
            key, sha = check_key(a.key)
            written = asyncio.run(_run_live(conn, key, sha, a))
            total = conn.execute("select count(*) as n, coalesce(sum(cost), 0) as s from eval_runs where run = %s",
                                 [a.run]).fetchone()
            print(f"{written} answers written; run {a.run} has {total['n']} rows and spent ${float(total['s']):.4f}")
        elif a.command == "score":
            print(f"{score_code(conn, a.run, check_key(a.key)[0])} rows scored by code")
        elif a.command == "export":
            print(f"{export_for_marking(conn, a.run, check_key(a.key)[0], a.out)} answers to mark in {a.out}")
        elif a.command == "import":
            print(f"{import_marks(conn, a.marks)} marks imported")
        elif a.command == "report":
            from classeur.eval_report import grid, long_doc_flags, render, summarize

            key = check_key(a.key)[0]
            summary = summarize(conn, a.run, key)
            if unmarked := sum(s["unmarked"] for s in summary.values()):
                raise SystemExit(f"{unmarked} answers are still unmarked: export, mark and import them first.")
            print(render(summary, grid(conn, a.run), long_doc_flags(key)), end="")
        elif a.command == "failures":
            from pathlib import Path

            from classeur.eval_report import failures_markdown

            out = Path(a.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(failures_markdown(conn, a.run, check_key(a.key)[0]))
            print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
