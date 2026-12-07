"""Retrieval check: for chosen answer-key questions, does search find the cited source? CPU only.

Prints ranks, scores, document ids and pages, never element or fact text.
"""
import argparse
import sys

from classeur.eval_key import KEY_DOC, committed_fingerprint, fingerprint, load_key


def hits(rows: list[dict], source: dict) -> tuple[bool, bool]:
    """(the cited document is among the rows, the cited page or CSV row is too)."""
    same_doc = [r for r in rows if r["document_id"] == source["document_id"]]
    if "row" in source:
        spot = any((r["locator"] or {}).get("row") == source["row"] for r in same_doc)
    else:
        spot = any(r["page"] is not None and r["page"] == source.get("page") for r in same_doc)
    return bool(same_doc), spot


def _first(rows: list[dict], source: dict, spot: bool) -> int | None:
    for i, r in enumerate(rows, 1):
        if hits([r], source)[spot]:
            return i
    return None


def _where(r: dict) -> str:
    row = (r.get("locator") or {}).get("row")
    return f"row {row}" if row else f"p{r['page']}"


def _check(conn, entry: dict) -> None:
    from classeur.search import embed, search

    source = entry["source"]
    vector = embed([entry["question"]], query=True)[0]
    rows = search(conn, entry["question"], vector)
    print(f"Q{entry['id']} {entry['tag']} long_doc={entry['long_doc']} source #{source['document_id']} {_where({'locator': source, 'page': source.get('page')})}")
    print(f"  search: document at rank {_first(rows, source, False)}, exact spot at rank {_first(rows, source, True)}")
    for i, r in enumerate(rows, 1):
        print(f"    {i:2} {r['score']:.4f} #{r['document_id']} {_where(r)} {r['kind']}")


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m classeur.retrieval_check")
    p.add_argument("--key", default="data/bench/eval_answers.json")
    p.add_argument("--doc", default=KEY_DOC)
    p.add_argument("ids", nargs="+", type=int)
    a = p.parse_args(argv)
    committed = committed_fingerprint(a.doc)
    if committed is None:  # e.g. a fresh clone: the benchmark key docs hold private data and are not published
        print(f"No fingerprint committed in {a.doc}: the key's date is not checked.", file=sys.stderr)
    elif fingerprint(a.key) != committed:
        print(f"{a.key} doesn't match the fingerprint committed in {a.doc}: the key changed after its commit.",
              file=sys.stderr)
        return 1
    key = {e["id"]: e for e in load_key(a.key)}
    missing = [i for i in a.ids if i not in key]
    if missing:
        print(f"no question with id {missing}", file=sys.stderr)
        return 1
    from classeur.db import connect_admin

    with connect_admin(team=1) as conn:
        for i in a.ids:
            _check(conn, key[i])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
