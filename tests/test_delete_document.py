"""Deleting a document: it goes with its attachments, and so does everything memory built from it (text, vectors,
records, facts, links, the companies and people only it brought, the names it added, the chat corrections made on
it, the stored file). What other documents brought stays, and so does a file another team also holds."""
import json
import threading
from functools import partial
from pathlib import Path

from psycopg.types.json import Jsonb

from classeur.corrections import apply_proposal, conflict_count, propose_correct_record
from classeur.db import connect
from classeur.extract_worker import process_extract_job
from classeur.identity import save_me
from classeur.queue import enqueue
from classeur.resolve import resolve_all
from classeur.store import add_file, delete_document, get_document
from classeur.worker import handle_next
from tests.helpers import ME, doc_with, invoice_answer, make_eml, process_all
from tests.test_extraction import INVOICE

FIXTURES = Path(__file__).parent / "fixtures"
LUMEN = {"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}}
NORDHOST = {"name": "Nordhost GmbH"}
US = {"name": "Atelier Exemple SARL"}


def read_file(conn, data: bytes, filename: str, output: dict) -> int:
    """A stored file, read, with `output` as the model's stored answer."""
    doc, _ = add_file(conn, data, filename)
    conn.execute("update documents set status = 'done', extraction = %s where id = %s",
                 [Jsonb({"model": "qwen3.8-27b", "reasoning": "off", "truncated": False, "usage": None,
                         "output": output}), doc])
    for n in range(1, 6):
        conn.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', %s)", [doc, f"line {n}"])
    conn.execute("delete from jobs where document_id = %s", [doc])
    return doc


def names(conn) -> list[str]:
    return [r["name"] for r in conn.execute("select name from entities where not is_me order by name")]


def sha_of(conn, doc: int) -> str:
    return conn.execute("select sha256 from documents where id = %s", [doc]).fetchone()["sha256"]


def test_deleting_a_document_leaves_nothing_it_brought(conn, data_dir):
    save_me(conn, ME)
    lumen = read_file(conn, b"lumen invoice", "lumen.pdf", invoice_answer(LUMEN, US, number="F-1"))
    nordhost = read_file(conn, b"nordhost invoice", "nordhost.pdf", invoice_answer(NORDHOST, US, number="N-1"))
    lumen_sha, nordhost_sha = sha_of(conn, lumen), sha_of(conn, nordhost)
    resolve_all(conn)
    for doc in (lumen, nordhost):  # a chat correction on each: flips both
        record = conn.execute("select id from records where document_id = %s and type <> 'bank_line'",
                              [doc]).fetchone()["id"]
        apply_proposal(conn, propose_correct_record(conn, record_id=record, evidence="I sent it", direction="sent")["id"])

    result = delete_document(conn, lumen)

    assert result == {"id": lumen, "filename": "lumen.pdf", "documents": 1}
    for table in ("documents", "elements", "records", "jobs"):
        col = "id" if table == "documents" else "document_id"
        assert conn.execute(f"select count(*) as n from {table} where {col} = %s", [lumen]).fetchone()["n"] == 0
    assert names(conn) == ["Nordhost GmbH"]  # Lumen came only from the deleted document
    assert all(f["document_id"] == nordhost for f in conn.execute(
        "select r.document_id from facts f join records r on r.id = f.record_id"))
    assert [c["target_key"] for c in conn.execute("select target_key from corrections")] == [f"doc:{nordhost_sha}:main"]
    assert conn.execute("select count(*) as n from correction_proposals").fetchone()["n"] == 1
    assert conflict_count(conn) == 0
    assert conn.execute("select direction from records where document_id = %s and type <> 'bank_line'",
                        [nordhost]).fetchone()["direction"] == "sent"  # the other correction still holds
    assert not (data_dir / "files" / lumen_sha).exists() and (data_dir / "files" / nordhost_sha).exists()


def test_an_alias_learned_only_from_the_deleted_document_goes(conn, data_dir):
    save_me(conn, ME)
    read_file(conn, b"first", "first.pdf", invoice_answer(LUMEN, US, number="F-1"))
    second = read_file(conn, b"second", "second.pdf",
                       invoice_answer({"name": "LUMEN STUDIO", "identifiers": {"siren": ["123456789"]}}, US,
                                      number="F-2"))
    resolve_all(conn)
    assert conn.execute("select aliases from entities where name = 'Lumen Studio SAS'").fetchone()["aliases"] == \
        ["LUMEN STUDIO"]
    delete_document(conn, second)
    assert conn.execute("select aliases from entities where name = 'Lumen Studio SAS'").fetchone()["aliases"] == []


def test_an_email_goes_with_its_attachments_and_their_files(conn, data_dir):
    email, _ = add_file(conn, make_eml(), "devis.eml")
    process_all(conn)
    held = conn.execute("select count(*) as n from documents").fetchone()["n"]
    assert held >= 2  # the email and at least its attachment
    assert delete_document(conn, email)["documents"] == held
    assert conn.execute("select count(*) as n from documents").fetchone()["n"] == 0
    assert [p for p in (data_dir / "files").iterdir() if not p.name.startswith("tmp")] == []


def test_a_file_another_team_holds_stays(conn, conn2, data_dir):
    ours, _ = add_file(conn, b"a file both teams hold", "shared.txt")
    add_file(conn2, b"a file both teams hold", "shared.txt")
    sha = sha_of(conn, ours)
    delete_document(conn, ours)
    assert (data_dir / "files" / sha).exists()
    assert conn2.execute("select count(*) as n from documents").fetchone()["n"] == 1


def test_another_teams_document_is_not_found(conn, conn2, data_dir):
    theirs, _ = add_file(conn2, b"only team two holds this", "theirs.txt")
    assert delete_document(conn, theirs) is None
    assert conn2.execute("select id from documents").fetchone()["id"] == theirs
    assert (data_dir / "files" / sha_of(conn2, theirs)).exists()


def test_a_deletion_during_extraction_leaves_no_rows(conn, data_dir):
    doc = doc_with(conn, *INVOICE)
    enqueue(conn, doc, "extract")
    reply = json.loads((FIXTURES / "qwen_extraction_reply.json").read_text())

    def deleted_meanwhile(body: dict) -> dict:
        with connect(team=1) as other:
            delete_document(other, doc)
        return reply

    assert handle_next(conn, "extract", partial(process_extract_job, complete=deleted_meanwhile), "t")
    assert get_document(conn, doc) is None
    assert conn.execute("select count(*) as n from records").fetchone()["n"] == 0
    assert names(conn) == []


def test_the_route_deletes_and_a_second_call_is_404(client, conn):
    doc_id, _ = add_file(conn, b"a note", "note.txt")
    r = client.delete(f"/api/documents/{doc_id}")
    assert r.status_code == 200 and r.json() == {"status": "deleted", "id": doc_id, "filename": "note.txt",
                                                 "documents": 1}
    assert client.delete(f"/api/documents/{doc_id}").status_code == 404
    assert client.get(f"/api/documents/{doc_id}").status_code == 404


def test_another_team_gets_404_and_nothing_goes(client2, conn):
    doc_id, _ = add_file(conn, b"a note", "note.txt")
    assert client2.delete(f"/api/documents/{doc_id}").status_code == 404
    assert get_document(conn, doc_id) is not None


def test_a_cross_site_delete_is_refused(client, conn):
    doc_id, _ = add_file(conn, b"a note", "note.txt")
    assert client.delete(f"/api/documents/{doc_id}", headers={"origin": "https://evil.example"}).status_code == 403
    assert get_document(conn, doc_id) is not None


def test_a_document_that_listed_the_deleted_one_still_opens(client, conn):
    # An email whose attachment was already known: it lists that document in parsed.children instead of owning it.
    known, _ = add_file(conn, b"%PDF-1.4 devis", "devis.pdf")
    email = doc_with(conn, "Bonjour", filename="mail.eml", kind="email",
                     parsed={"children": [{"document_id": known, "filename": "devis.pdf"}]})
    assert [c["document_id"] for c in client.get(f"/api/documents/{email}").json()["linked"]] == [known]
    client.delete(f"/api/documents/{known}")
    assert client.get(f"/api/documents/{email}").json()["linked"] == []


def test_an_attachment_another_email_also_holds_stays_with_that_email(conn, data_dir):
    terms = ("cgv.pdf", b"%PDF-1.4 conditions generales", "application/pdf")
    first, _ = add_file(conn, make_eml(subject="Facture 1", attachments=(terms,), inline_logo=False), "first.eml")
    process_all(conn)
    second, _ = add_file(conn, make_eml(subject="Facture 2", attachments=(terms,), inline_logo=False), "second.eml")
    process_all(conn)
    attachment = conn.execute("select id, sha256 from documents where filename = 'cgv.pdf'").fetchone()
    assert delete_document(conn, first)["documents"] == 1  # the email alone: the second one still holds the attachment
    assert conn.execute("select parent_id from documents where id = %s", [attachment["id"]]).fetchone()["parent_id"] \
        == second
    assert (data_dir / "files" / attachment["sha256"]).exists()


def test_a_delete_never_takes_the_file_an_upload_is_saving(conn, conn2, data_dir):
    ours, _ = add_file(conn, b"terms of sale", "terms.pdf")
    sha = sha_of(conn, ours)

    def delete_ours():
        with connect(team=1) as other:
            delete_document(other, ours)

    with conn2.transaction():  # another team saves the same bytes, as a parse does inside its transaction
        add_file(conn2, b"terms of sale", "terms.pdf")
        deleting = threading.Thread(target=delete_ours)
        deleting.start()
        deleting.join(timeout=2)  # with the file lock it waits here until this upload commits
    deleting.join()
    assert get_document(conn, ours) is None
    assert (data_dir / "files" / sha).read_bytes() == b"terms of sale"
