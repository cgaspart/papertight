"""Phase 6 marking: what code can score (citations, amounts no tool returned, turns without an answer), and the blind
export and import of the right-or-wrong marks, which are made by hand against the committed scoring rules."""
import json
import random
import re
import secrets
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from psycopg import Connection

from classeur.retrieval_check import hits

# Figures with exactly two decimals. A space-like thousands separator only goes with a decimal comma (3 208,45), so
# "in 12 512.34" isn't read as one figure; a digit run inside a date (2026.10.12, 2026-10-12) isn't an amount.
_AMOUNT = re.compile(
    r"(?<![\d.,])(?:(?P<en>\d{1,3}(?:,\d{3})+|\d+)\.(?P<en_c>\d{2})"
    r"|(?P<fr>\d{1,3}(?:[ .  ]\d{3})+|\d+),(?P<fr_c>\d{2}))(?!\d)(?![.,]\d)")
_DECIMAL = re.compile(r"(?<![\d.])\d+\.\d+")  # how SQL prints numeric values (512.3400)


def amounts(text: str) -> set[Decimal]:
    found = set()
    for m in _AMOUNT.finditer(text):
        whole, cents = (m["en"], m["en_c"]) if m["en"] is not None else (m["fr"], m["fr_c"])
        found.add(Decimal(f"{re.sub(r'\D', '', whole)}.{cents}"))
    return found


def ungrounded(answer: str, results: list[str]) -> int:
    """How many amounts in the answer appear in none of the turn's tool results (approximate: a total the model added
    up itself counts, which is the point, since totals must come from sql)."""
    seen = set()
    for r in results:
        seen |= amounts(r) | {Decimal(m) for m in _DECIMAL.findall(r)}
    return sum(1 for a in amounts(answer) if a not in seen)


def citation_level(conn: Connection, cited_elements: list[int], cited_documents: list[int], entry: dict) -> str:
    source = entry["source"]
    rows = conn.execute("select id, document_id, page, locator from elements where id = any(%s)",
                        [list(cited_elements)]).fetchall() if cited_elements else []
    if hits(rows, source)[1]:
        return "exact"
    wanted = {source["document_id"], *entry.get("also", [])}
    if wanted & ({r["document_id"] for r in rows} | set(cited_documents)):
        return "document"
    return "none"


def score_code(conn: Connection, run_name: str, key: list[dict]) -> int:
    entries = {e["id"]: e for e in key}
    rows = conn.execute("""select id, question_id, answer, steps, cited_elements, cited_documents from eval_runs
                           where run = %s and citation is null""", [run_name]).fetchall()
    for r in rows:
        level = citation_level(conn, r["cited_elements"], r["cited_documents"], entries[r["question_id"]])
        count = ungrounded(r["answer"] or "", [s["result"] for s in r["steps"]])
        conn.execute("update eval_runs set citation = %s, ungrounded = %s where id = %s", [level, count, r["id"]])
    unanswered = conn.execute("""update eval_runs set correct = false, mark_reason = 'no answer (' || ending || ')',
                                   marked_at = now()
                                 where run = %s and answer is null and correct is null returning id""",
                              [run_name]).fetchall()
    return len({r["id"] for r in rows} | {r["id"] for r in unanswered})


def export_for_marking(conn: Connection, run_name: str, key: list[dict], path: Path, seed: int | None = None) -> int:
    """Every answer still unmarked, grouped by question and shuffled within it, with nothing that says which memory,
    model or pass wrote it. Each line's token is the only way back to its row."""
    entries = {e["id"]: e for e in key}
    groups = defaultdict(list)
    for r in conn.execute("""select id, question_id, answer from eval_runs
                             where run = %s and correct is null and answer is not null order by id""", [run_name]):
        groups[r["question_id"]].append(r)
    rng, lines = random.Random(seed), []
    with conn.transaction():
        for q in sorted(groups):
            rng.shuffle(groups[q])
            for r in groups[q]:
                token = secrets.token_hex(8)
                conn.execute("update eval_runs set mark_token = %s where id = %s", [token, r["id"]])
                lines.append(json.dumps({"token": token, "question_id": q, "question": entries[q]["question"],
                                         "expected": entries[q]["expected"], "answer": r["answer"]},
                                        ensure_ascii=False))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines))
    return len(lines)


def import_marks(conn: Connection, path: Path) -> int:
    marks = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    with conn.transaction():  # all or nothing
        for m in marks:
            if not (isinstance(m.get("correct"), bool) and isinstance(m.get("contradicts"), bool)
                    and str(m.get("reason") or "").strip()):
                raise ValueError(f"mark {m.get('token')!r}: needs correct and contradicts as true or false, and a reason")
            updated = conn.execute("""update eval_runs set correct = %s, contradicts = %s, mark_reason = %s,
                                        marked_at = now() where mark_token = %s""",
                                   [m["correct"], m["contradicts"], m["reason"].strip(), m.get("token")]).rowcount
            if updated != 1:
                raise ValueError(f"no answer has the token {m.get('token')!r}")
    return len(marks)
