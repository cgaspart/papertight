"""Phase 6's numbers from the marked eval_runs: per combination, per pass, and as a question × combination grid. The
report holds numbers and question ids only, so it can be committed; the failure list holds text and stays local."""
import json
import statistics
from collections import defaultdict

from psycopg import Connection

from classeur.eval_key import LONG_DOCS

NAMES = {"deepseek": "DeepSeek", "qwen": "Qwen", "deepseek-1017": "DeepSeek 1017", "kimi": "Kimi K3.1 Pro"}
ENDINGS = ("answered", "forced", "truncated", "timeout", "transport", "error")


def _label(memory: str, model: str) -> str:
    return f"{memory.upper()} · {NAMES.get(model, model)}"


def long_doc(entry: dict) -> bool:
    return entry["source"]["document_id"] in LONG_DOCS or any(d in LONG_DOCS for d in entry.get("also", []))


def long_doc_flags(key: list[dict]) -> list[int]:
    return [e["id"] for e in key if long_doc(e) != e["long_doc"]]


def _rows(conn: Connection, run_name: str) -> list[dict]:
    return conn.execute("select * from eval_runs where run = %s order by memory, model, question_id, pass",
                        [run_name]).fetchall()


def summarize(conn: Connection, run_name: str, key: list[dict]) -> dict[str, dict]:
    rows = _rows(conn, run_name)
    entries = {e["id"]: e for e in key}
    passes = sorted({r["pass"] for r in rows})
    known = {e["id"] for e in key if e["tag"] == "report-known"}
    longs = {e["id"] for e in key if long_doc(e)}
    by_combination = defaultdict(list)
    for r in rows:
        by_combination[_label(r["memory"], r["model"])].append(r)
    out = {}
    for label, rs in by_combination.items():
        def per_pass(keep) -> list[int]:
            return [sum(1 for r in rs if r["pass"] == n and keep(r)) for n in passes]

        def mean(counts: list[int]) -> float:
            return statistics.fmean(counts) if counts else 0.0

        right = per_pass(lambda r: r["correct"] is True)
        lenient = per_pass(lambda r: r["correct"] is True or r["contradicts"] is True)
        without_known = per_pass(lambda r: r["correct"] is True and r["question_id"] not in known)
        on_long = per_pass(lambda r: r["correct"] is True and r["question_id"] in longs)
        marks = defaultdict(set)
        for r in rs:
            marks[r["question_id"]].add(r["correct"])
        seconds = sorted(r["seconds"] for r in rs if r["seconds"] is not None)
        out[label] = {
            "right": right,
            "mean": mean(right),
            "lenient": lenient,
            "lenient_mean": mean(lenient),
            "without_known": without_known,
            "without_known_mean": mean(without_known),
            "long_doc": on_long,
            "long_doc_mean": mean(on_long),
            "long_doc_n": len(longs),
            "questions": len(entries),
            "citations": {c: sum(1 for r in rs if r["citation"] == c) for c in ("exact", "document", "none")},
            "endings": {e: sum(1 for r in rs if r["ending"] == e) for e in ENDINGS},
            "ungrounded_total": sum(r["ungrounded"] or 0 for r in rs),
            "ungrounded_answers": sum(1 for r in rs if (r["ungrounded"] or 0) > 0),
            "seconds_median": statistics.median(seconds) if seconds else None,
            "seconds_p90": (statistics.quantiles(seconds, n=10)[-1] if len(seconds) > 1 else seconds[0]) if seconds
            else None,
            "cost_per_answer": statistics.fmean(float(r["cost"] or 0) for r in rs),
            "cost_total": sum(float(r["cost"] or 0) for r in rs),
            "tool_calls_per_answer": statistics.fmean(len(r["steps"]) for r in rs),
            "spread": sum(1 for v in marks.values() if len(v) > 1),
            "unmarked": sum(1 for r in rs if r["correct"] is None),
        }
    return dict(sorted(out.items()))


def grid(conn: Connection, run_name: str) -> dict[int, dict[str, str]]:
    cells = defaultdict(lambda: defaultdict(str))
    for r in _rows(conn, run_name):  # ordered by pass within each question and combination
        cells[r["question_id"]][_label(r["memory"], r["model"])] += \
            "✓" if r["correct"] is True else "✗" if r["correct"] is False else "·"
    return {q: dict(sorted(c.items())) for q, c in sorted(cells.items())}


def _money(x: float) -> str:
    return f"${x:.4f}"


def _passes(counts: list[int], mean: float) -> str:
    return f"{' / '.join(map(str, counts))} (mean {mean:.2f})"


def render(summary: dict[str, dict], cells: dict[int, dict[str, str]], flags: list[int]) -> str:
    labels = list(summary)
    first = summary[labels[0]] if labels else {}

    def line(name: str, show) -> str:
        return f"| {name} | " + " | ".join(show(summary[c]) for c in labels) + " |"

    out = ["## Answers by combination", "", "| | " + " | ".join(labels) + " |", "|---|" + "---:|" * len(labels),
           line(f"Right in each pass (of {first.get('questions', 0)})", lambda s: _passes(s["right"], s["mean"])),
           line("Contradicting answers counted right",
                lambda s: _passes(s["lenient"], s["lenient_mean"])),
           line("Without the report-known questions",
                lambda s: _passes(s["without_known"], s["without_known_mean"])),
           line(f"Long-document questions (of {first.get('long_doc_n', 0)})",
                lambda s: _passes(s["long_doc"], s["long_doc_mean"])),
           line("Questions whose mark changed between passes", lambda s: str(s["spread"])),
           line("Citations: exact / document / none",
                lambda s: " / ".join(str(s["citations"][c]) for c in ("exact", "document", "none"))),
           line("Endings: " + " / ".join(ENDINGS), lambda s: " / ".join(str(s["endings"][e]) for e in ENDINGS)),
           line("Ungrounded amounts (answers with any)",
                lambda s: f"{s['ungrounded_total']} ({s['ungrounded_answers']})"),
           line("Seconds, median / 90th percentile", lambda s: f"{s['seconds_median']:.1f} / {s['seconds_p90']:.1f}"
                if s["seconds_median"] is not None else "–"),
           line("Cost per answer", lambda s: _money(s["cost_per_answer"])),
           line("Tool calls per answer", lambda s: f"{s['tool_calls_per_answer']:.1f}"),
           line("Spend", lambda s: _money(s["cost_total"])),
           "", f"Total spend: {_money(sum(s['cost_total'] for s in summary.values()))}",
           "", "## Marks per question, in pass order", "",
           "| Question | " + " | ".join(labels) + " |", "|---:|" + ":---:|" * len(labels)]
    out += [f"| #{q} | " + " | ".join(c.get(label, "") for label in labels) + " |" for q, c in cells.items()]
    if flags:
        out += ["", "Worked out from `source` plus `also`, `long_doc` differs from the key's flag on: "
                + ", ".join(f"#{q}" for q in flags) + "."]
    return "\n".join(out) + "\n"


def failures_markdown(conn: Connection, run_name: str, key: list[dict]) -> str:
    entries = {e["id"]: e for e in key}
    out = [f"# Phase 6 failures (run {run_name})", "", "Local only: question text, expected answers and answers."]
    for r in conn.execute("""select * from eval_runs where run = %s and correct is false
                             order by question_id, memory, model, pass""", [run_name]):
        e = entries[r["question_id"]]
        out += ["", f"## #{r['question_id']} · {_label(r['memory'], r['model'])} · pass {r['pass']}", "",
                f"- Question: {e['question']}", f"- Expected: {e['expected']}",
                f"- Mark: {r['mark_reason']} (ending {r['ending']}, citation {r['citation']}"
                f"{', contradicts' if r['contradicts'] else ''})", "", "Answer:", "", r["answer"] or r["error"] or "",
                "", "Tool calls:"]
        out += [f"- {s['tool']} {json.dumps(s['args'], ensure_ascii=False)}{' (failed)' if s['failed'] else ''}"
                for s in r["steps"]] or ["- none"]
    return "\n".join(out) + "\n"
