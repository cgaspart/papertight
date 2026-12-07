"""Speed of the chat models through OpenRouter, measured the same way for each: a streamed request with the agent's own
memory A system prompt (from classeur_eval) and one fixed question, no tools, the same provider settings as chat,
repeated one at a time. Time to first token counts reasoning tokens; tokens per second is over the time after it.

    python -m classeur.speed_check --models deepseek,qwen,deepseek-1017,kimi --runs 5
"""
import argparse
import json
import statistics
import sys
import time

from classeur import llm as llm_cfg
from classeur.agent import MODELS, request_kwargs, system_prompt
from classeur.eval_run import TODAY, require_database

# Answerable from the prompt alone: with no tools offered, a question that needs data makes the model plan a tool call
# and stop without an answer (seen on DeepSeek, 2026-11-24), which would time reasoning only.
QUESTION = ("Without calling any tool, using only the table descriptions above, explain in about 250 words which "
            "questions about the user's documents these tables can answer and which they cannot.")


def measure(events: list[tuple[float, dict]], t0: float) -> dict:
    """events: (arrival time, streamed chunk) in order. ttft is the first token of any kind, ttfa the first answer
    token; tps counts every completion token (reasoning included) over the time after the first one."""
    first = first_answer = None
    usage = {}
    for t, chunk in events:
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if first is None and (delta.get("content") or delta.get("reasoning")):
                first = t
            if first_answer is None and delta.get("content"):
                first_answer = t
        usage = chunk.get("usage") or usage
    end = events[-1][0] if events else t0
    completion = usage.get("completion_tokens", 0)
    return {"ttft": None if first is None else first - t0,
            "ttfa": None if first_answer is None else first_answer - t0,
            "seconds": end - t0, "completion": completion, "prompt": usage.get("prompt_tokens", 0),
            "tps": completion / (end - first) if first is not None and end > first and completion else None,
            "cost": usage.get("cost")}


def _once(client, model: str, messages: list[dict]) -> dict:
    t0 = time.monotonic()
    stream = client.chat.completions.create(**request_kwargs(model, messages, None), stream=True)
    return measure([(time.monotonic(), chunk.model_dump()) for chunk in stream], t0)


def _median(rows: list[dict], key: str) -> float | None:
    values = [r[key] for r in rows if r.get(key) is not None]
    return round(statistics.median(values), 2) if values else None


def main(argv: list[str] | None = None) -> int:
    from openai import OpenAI

    from classeur.db import connect_admin
    from classeur.store import data_dir

    p = argparse.ArgumentParser(prog="python -m classeur.speed_check", description=__doc__.splitlines()[0])
    p.add_argument("--models", type=lambda v: v.split(","), default=list(MODELS))
    p.add_argument("--runs", type=int, default=5)
    a = p.parse_args(argv)
    if not llm_cfg.ready():
        raise SystemExit(llm_cfg.not_ready_reason())
    client = OpenAI(base_url=llm_cfg.base_url(), api_key=llm_cfg.auth_header_key(), max_retries=0)
    with connect_admin(team=1) as conn:
        require_database(conn, "classeur_eval")
        messages = [{"role": "system", "content": system_prompt(conn, TODAY)}, {"role": "user", "content": QUESTION}]
    out = {}
    for model in a.models:
        rows = []
        for _ in range(a.runs):
            try:
                rows.append(_once(client, model, messages))
            except Exception as e:  # recorded, the other runs go on
                rows.append({"error": f"{type(e).__name__}: {e}"})
        ok = [r for r in rows if "error" not in r]
        out[model] = {"model_id": MODELS[model], "runs": rows, "failed": len(rows) - len(ok),
                      **{f"median_{k}": _median(ok, k) for k in ("ttft", "ttfa", "tps", "seconds", "completion", "prompt")}}
        print(model, {k: v for k, v in out[model].items() if k.startswith("median_") or k == "failed"}, flush=True)
    path = data_dir() / "bench" / "phase6" / "speed.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1))
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
