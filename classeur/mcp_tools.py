"""The MCP tools' bodies: plain functions of a team-scoped connection that answer JSON-ready dicts, each document,
element and company carrying its link into the app. They never pass a language, so no tool can call a model, and
they never show what only the owner reads (raw errors, parser output, progress)."""
from dataclasses import dataclass
from decimal import Decimal

from mcp.server.mcpserver.exceptions import ToolError

from classeur import accounts, archive, queries
from classeur.agent_tools import MAX_ROWS, ToolResult, _clamp, _cut, open_tool, search_tool
from classeur.identity import load_me
from classeur.payments import payment_detail

HIDDEN = ("error", "parsed", "progress", "stage_since", "steps")


@dataclass
class Caller:
    user_id: int
    team_id: int
    grant_id: int
    client_host: str
    plan: str
    scopes: list[str]


def link(document_id: int, element_id: int | None = None) -> str:
    return accounts.public_url(f"/documents/{document_id}" + ("" if element_id is None else f"#e{element_id}"))


def entity_link(entity_id: int) -> str:
    return accounts.public_url(f"/entities/{entity_id}")


def _shown(doc: dict) -> dict:
    """A document as MCP shows it: its link, no owner-only fields."""
    for key in HIDDEN:
        doc.pop(key, None)
    doc["url"] = link(doc["id"])
    return doc


def _with_urls(value):
    """Adds `url` to every dict below that names a document_id (at its element when it names one)."""
    if isinstance(value, list):
        for item in value:
            _with_urls(item)
    elif isinstance(value, dict):
        for item in value.values():
            _with_urls(item)
        if isinstance(value.get("document_id"), int):
            value.setdefault("url", link(value["document_id"], value.get("element_id")))
    return value


def _capped(answer: dict, *keys: str) -> dict:
    """Cuts these lists at MAX_ROWS; "truncated" gives each cut list's full length."""
    cut = {key: len(answer[key]) for key in keys if len(answer[key]) > MAX_ROWS}
    for key in cut:
        answer[key] = answer[key][:MAX_ROWS]
    if cut:
        answer["truncated"] = cut
    return answer


def _passages(result: ToolResult) -> dict:
    return {"text": result.text, "links": {f"e{e}": link(d, e) for e, d in result.elements.items()}}


def workspace_overview(conn) -> dict:
    counts = conn.execute("""select count(*) as total, count(*) filter (where status = 'done') as read,
                                    count(*) filter (where status in ('queued', 'parsing', 'ocr', 'extracting'))
                                      as processing
                             from documents where parent_id is null""").fetchone()
    me = load_me(conn)
    for e in me:
        e["url"] = entity_link(e["id"])
    return _with_urls(_capped({"who_i_am": me, **queries.overview(conn), "documents": counts}, "waiting"))


def browse_documents(conn, q: str = "", folder: str | None = None, year: int | None = None, month: int | None = None,
                     cursor: str | None = None, limit: int = 50) -> dict:
    try:
        found = archive.page(conn, q, folder, year, month, cursor, _clamp(limit, 1, MAX_ROWS))
    except ValueError as e:
        raise ToolError(str(e)) from None
    queries.list_stages(found["documents"], is_admin=False)
    for doc in found["documents"]:
        _shown(doc)
        if doc["amount_gross"] is not None:  # a float out of jsonb; numeric(14,2) fits a float's exact digits
            doc["amount_gross"] = f"{Decimal(str(doc['amount_gross'])):.2f}"
    return _with_urls(found)


def get_document(conn, document_id: int, elements_offset: int = 0, elements_limit: int = 50) -> dict:
    found = queries.document(conn, document_id, is_admin=False, elements_offset=max(0, elements_offset),
                             elements_limit=_clamp(elements_limit, 1, 100))
    if found is None:
        raise ToolError(f"There is no document {document_id} in this workspace.")
    _capped(found, "children", "linked", "records", "lines")
    for doc in (found["document"], found["parent"], *found["children"]):
        if doc:
            _shown(doc)
    for e in found["elements"]:
        e["text"], e["url"] = _cut(e["text"]), link(document_id, e["id"])
    for record in found["records"]:
        if record["payment_status"] is not None:  # an invoice, credit note or receipt
            record["payment_detail"] = payment_detail(conn, record["id"])
    return _with_urls(found)


def search_passages(conn, query: str, vector: list[float], document_ids: list[int] | None = None, k: int = 10) -> dict:
    return _passages(search_tool(conn, query, document_ids, k, vector=vector))


def open_passage(conn, element_id: int, around: int = 5) -> dict:
    found = open_tool(conn, element_id, around)
    if not found.elements:
        raise ToolError(f"There is no element {element_id} in this workspace.")
    return _passages(found)


def list_entities(conn, q: str = "", kind: str | None = None, offset: int = 0, limit: int = 50) -> dict:
    found = queries.entities(conn, kind)
    rows = [e for e in found["entities"] if q.casefold() in e["name"].casefold()]
    offset = max(0, offset)
    shown = rows[offset:offset + _clamp(limit, 1, MAX_ROWS)]
    for e in shown:
        e["url"] = entity_link(e["id"])
    end = offset + len(shown)
    return {"entities": shown, "kinds": found["kinds"], "total": len(rows),
            "next_offset": end if end < len(rows) else None}


def get_entity(conn, entity_id: int) -> dict:
    found = queries.entity(conn, entity_id)
    if found is None:
        raise ToolError(f"There is no company or person {entity_id} in this workspace.")
    for e in (found["entity"], *found["linked"]):
        e["url"] = entity_link(e["id"])
    return _with_urls(_capped(found, "upcoming", "timeline", "invoices", "payments", "others", "linked"))
