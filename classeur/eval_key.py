"""The answer keys: checked against their rules, and fingerprinted so their date can be proven. Key 1 is phase 6's
(the council's rules); key 2 is phase 8's held-out set, written from the files without seeing the agent's rules."""
import hashlib
import json
import re
import sys
from pathlib import Path

TAGS = ("records", "element-only", "report-known")
LONG_DOCS = {4, 39, 41}
QUESTIONS = 26  # the council's 25, plus one the user added on 2026-11-24
MAX_RECORDS = 4
MIN_ROWS_39 = 3
KEY_DOC = "docs/benchmark/2026-11-phase-6-key.md"
KEY_2_DOC = "docs/benchmark/2026-11-phase-8-key.md"
KEY_1 = {"questions": QUESTIONS, "tags": TAGS, "max_records": MAX_RECORDS, "min_rows_39": MIN_ROWS_39, "doc": KEY_DOC}
KEY_2 = {"questions": 17, "tags": ("total", "lookup", "list", "count", "compare", "cross-doc", "not-in-docs"),
         "max_records": None, "min_rows_39": 0, "doc": KEY_2_DOC}


def rules_for(path: str | Path) -> dict:
    """Key 2 by its file name; any other file is held to key 1's rules."""
    return KEY_2 if Path(path).name == "eval_answers_2.json" else KEY_1


def _rows_39(key: list[dict]) -> int:
    return sum(1 for e in key if e.get("tag") == "element-only"
               and e.get("source", {}).get("document_id") == 39 and "row" in e.get("source", {}))


def load_key(path: str | Path) -> list[dict]:
    key = json.loads(Path(path).read_text())
    rules = rules_for(path)
    problems = []
    if len(key) != rules["questions"]:
        problems.append(f"{len(key)} questions, not {rules['questions']}")
    seen = set()
    for n, e in enumerate(key, 1):
        name = f"entry {n} (id {e.get('id')})"
        missing = [f for f in ("id", "question", "expected", "tag", "long_doc") if f not in e]
        source = e.get("source") or {}
        if "document_id" not in source:
            missing.append("source.document_id")
        if missing:
            problems.append(f"{name}: missing {', '.join(missing)}")
        if e.get("id") in seen:
            problems.append(f"{name}: duplicate id")
        seen.add(e.get("id"))
        if e.get("tag") not in rules["tags"]:
            problems.append(f"{name}: tag {e.get('tag')!r} is not one of {', '.join(rules['tags'])}")
        if "page" not in source and "row" not in source:
            problems.append(f"{name}: the source needs a page or row")
        if source.get("document_id") in LONG_DOCS and e.get("long_doc") is not True:
            problems.append(f"{name}: long_doc must be true for document #{source['document_id']}")
    records = sum(1 for e in key if e.get("tag") == "records")
    if rules["max_records"] is not None and records > rules["max_records"]:
        problems.append(f"{records} records questions, at most {rules['max_records']}")
    if _rows_39(key) < rules["min_rows_39"]:
        problems.append(f"{_rows_39(key)} element-only row lookups on #39, at least {rules['min_rows_39']}")
    if problems:
        raise ValueError("\n".join(problems))
    return key


def summary(key: list[dict]) -> dict:
    counts = {"questions": len(key)} | {t: sum(1 for e in key if e["tag"] == t) for t in dict.fromkeys(
        e["tag"] for e in key)}
    return counts | {"long_doc": sum(1 for e in key if e["long_doc"]), "rows_39": _rows_39(key)}


def fingerprint(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def committed_fingerprint(doc: str | Path = KEY_DOC) -> str | None:
    try:
        match = re.search(r"^sha256: ([0-9a-f]{64})$", Path(doc).read_text(), re.M)
    except FileNotFoundError:
        return None
    return match.group(1) if match else None


def main(argv: list[str]) -> int:
    path = argv[0] if argv else "data/bench/eval_answers.json"
    try:
        key = load_key(path)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    print(json.dumps(summary(key)))
    print(f"sha256: {fingerprint(path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
