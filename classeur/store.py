import hashlib
import mimetypes
import os
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import BinaryIO

from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur import telemetry, usage
from classeur.exports import purge_for_documents, unlink_exports
from classeur.queue import enqueue
from classeur.readers import Element

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class UploadTooLargeError(ValueError):
    """Raised when an uploaded file exceeds MAX_UPLOAD_MB."""


def max_upload_bytes() -> int:
    raw = os.environ.get("MAX_UPLOAD_MB", "100").strip()
    try:
        mb = max(1, int(raw))
    except ValueError:
        mb = 100
    return mb << 20


def sanitize_filename(name: str) -> str:
    cleaned = _CONTROL_CHARS.sub("", name or "").strip()
    return cleaned[:255] if cleaned else "file"


def data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "data"))


def file_path(sha256: str) -> Path:
    return data_dir() / "files" / sha256


FILE_LOCK = 4244  # with a file's hash: an upload saving those bytes and a delete removing them never interleave


def _lock_file(conn: Connection, sha256: str) -> None:
    """Held until the transaction ends. Its own first key, so it never meets resolve.py's (LOCK, team)."""
    conn.execute("select pg_advisory_xact_lock(%s, %s)", [FILE_LOCK, int(sha256[:8], 16) - 2**31])


def unlink_unused_files(conn: Connection, files: Iterable[str]) -> int:
    """Removes stored files no team still holds, taking each file's upload lock so an upload saving those bytes
    commits its row first. Works as classeur_app or superuser."""
    deleted = 0
    for sha in set(files):
        with conn.transaction():
            _lock_file(conn, sha)  # an upload saving these bytes right now commits its row first, then we see it
            if conn.execute("select 1 from files_in_use(%s)", [[sha]]).fetchone() is None:
                file_path(sha).unlink(missing_ok=True)
                deleted += 1
    return deleted


def _stage(src: bytes | BinaryIO, *, max_bytes: int | None = None) -> tuple[str, str]:
    """Hash while copying to a temp file; returns (temp path, sha256). Never holds a file object in memory."""
    limit = max_upload_bytes() if max_bytes is None else max_bytes
    files = data_dir() / "files"
    files.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=files, delete=False) as tmp:
            tmp_name = tmp.name
            total = 0
            chunks = [src] if isinstance(src, bytes) else iter(lambda: src.read(1 << 20), b"")
            for chunk in chunks:
                total += len(chunk)
                if limit and total > limit:
                    raise UploadTooLargeError(f"file exceeds the {limit >> 20} MB upload limit")
                digest.update(chunk)
                tmp.write(chunk)
    except BaseException:
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)
        raise
    return tmp_name, digest.hexdigest()


def add_file(conn: Connection, src: bytes | BinaryIO, filename: str, parent_id: int | None = None,
             *, max_bytes: int | None = None) -> tuple[int, bool]:
    """Returns (document id, created). A file already known by its bytes returns the existing document. A file sent
    over the month's cap is kept as `held` and read later (classeur.usage)."""
    filename = sanitize_filename(filename)
    tmp, sha = _stage(src, max_bytes=max_bytes)
    moved = False
    try:
        with conn.transaction():
            # Held until the row commits (inside a parse, until the parse does): a delete of the same bytes waits for it.
            _lock_file(conn, sha)
            os.replace(tmp, file_path(sha))  # same bytes as any existing copy, so replacing it is harmless
            moved = True
            held = False
            if parent_id is None:
                team = conn.execute("select current_team() as id").fetchone()["id"]
                known = conn.execute("select 1 from documents where sha256 = %s", [sha]).fetchone()
                held = not known and not usage.document_room(conn, team)
            row = conn.execute(
                """insert into documents (sha256, filename, mime, parent_id, status, counted_at)
                   values (%s, %s, %s, %s, %s, case when %s then now() end)
                   on conflict (team_id, sha256) do nothing returning id""",
                [sha, filename, mimetypes.guess_type(filename)[0], parent_id, "held" if held else "queued",
                 parent_id is None and not held],
            ).fetchone()
            if held and row is not None:
                telemetry.record("limit.reached", kind="documents", document_id=row["id"])
                return row["id"], True
            if row is None:
                existing = conn.execute("select id, status from documents where sha256 = %s", [sha]).fetchone()
                if existing["status"] == "failed":  # dropping the same file again is how you retry it
                    conn.execute("update documents set status = 'queued', error = null where id = %s", [existing["id"]])
                    enqueue(conn, existing["id"], "parse")
                return existing["id"], False
            enqueue(conn, row["id"], "parse")
            return row["id"], True
    except BaseException:
        if not moved:
            Path(tmp).unlink(missing_ok=True)
        raise


def delete_document(conn: Connection, document_id: int) -> dict | None:
    """Deletes the document, its attachments and everything memory built from them: the rows cascade, the chat
    corrections on them go, Memory A is rebuilt from the documents left (so a company only they brought goes), and the
    stored files no team still holds are removed. None when this team has no such document."""
    from classeur.corrections import LOCK  # resolve imports corrections; neither imports this module
    from classeur.resolve import resolve_all

    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(%s, current_team()::int)", [LOCK])
        doc = conn.execute("select id, filename from documents where id = %s", [document_id]).fetchone()
        if doc is None:
            return None
        tree = """with recursive tree as (select id, sha256 from documents where id = %s
                                          union all
                                          select d.id, d.sha256 from documents d join tree t on d.parent_id = t.id)
                  select id, sha256 from tree"""
        inside = [r["id"] for r in conn.execute(tree, [document_id])]
        # An attachment another email also holds (it lists it in parsed.children) stays, filed under that email.
        conn.execute(
            """update documents set parent_id = k.keeper
               from (select c.id, min(o.id) as keeper from documents c join documents o
                       on o.parsed->'children' @> jsonb_build_array(jsonb_build_object('document_id', c.id))
                     where c.id = any(%(inside)s) and c.id <> %(root)s and o.id <> all(%(inside)s)
                     group by c.id) k
               where documents.id = k.id""", {"inside": inside, "root": document_id})
        files = [r["sha256"] for r in conn.execute(tree, [document_id])]
        keys = [f"doc:{sha}:%" for sha in files]  # hex hashes: no LIKE wildcard inside
        ids = [r["id"] for r in conn.execute("select id from corrections where target_key like any(%s)", [keys])]
        conn.execute("delete from correction_proposals where target_key like any(%s) or correction_id = any(%s)",
                     [keys, ids])
        conn.execute("delete from corrections where id = any(%s) or replaces_id = any(%s)", [ids, ids])
        exports = purge_for_documents(conn, [r["id"] for r in conn.execute(tree, [document_id])])
        conn.execute("delete from documents where id = %s", [document_id])  # attachments, text, records, … cascade
        resolve_all(conn)
    # ponytail: an attachment a parse worker saves under the document being deleted leaves its bytes with no row when
    # its insert fails; a sweep of files/ against files_in_use if that ever matters.
    unlink_unused_files(conn, files)
    unlink_exports(exports)
    return {"id": doc["id"], "filename": doc["filename"], "documents": len(files)}


def get_document(conn: Connection, document_id: int) -> dict | None:
    return conn.execute("select * from documents where id = %s", [document_id]).fetchone()


_DOCUMENT_FIELDS = {"status", "kind", "method", "parsed", "error", "progress"}


def set_document(conn: Connection, document_id: int, **fields) -> None:
    unknown = fields.keys() - _DOCUMENT_FIELDS
    if unknown:
        raise ValueError(f"not a document field: {sorted(unknown)}")
    for name in ("parsed", "progress"):
        if fields.get(name) is not None:
            fields[name] = Jsonb(fields[name])
    sets = ", ".join(f"{name} = %({name})s" for name in fields)  # names come from the allow-list above
    conn.execute(f"update documents set {sets} where id = %(id)s", {**fields, "id": document_id})


def insert_elements(conn: Connection, document_id: int, elements: list[Element], default_method: str) -> int:
    with conn.cursor() as cur:
        cur.executemany(
            """insert into elements (document_id, kind, text, page, bbox, locator, confidence, method)
               values (%s, %s, %s, %s, %s, %s, %s, %s)""",
            [(document_id, e.kind, e.text.replace("\x00", ""),  # Postgres text can't hold NUL bytes
              e.page, e.bbox, Jsonb(e.locator) if e.locator is not None else None, e.confidence,
              e.method or default_method) for e in elements],
        )
    return len(elements)


def element_methods(conn: Connection, document_id: int) -> str | None:
    return conn.execute(
        "select string_agg(distinct method, '+' order by method) as methods from elements where document_id = %s",
        [document_id],
    ).fetchone()["methods"]
