"""Removing a company or person on the Companies & people screen: it goes, it stays gone when documents are read
again, and Undo brings it back. A ledger kind of the screen's own: the chat model has no tool for it."""
import pytest

from classeur.agent_tools import CORRECTION_TOOLS, tools_for
from classeur.corrections import (CorrectionError, NotFoundError, apply_proposal, conflict_count, list_corrections,
                                  propose_correct_record, propose_merge_entities, remove_entity, undo_correction)
from classeur.identity import save_me
from classeur.resolve import resolve_all, resolve_document
from tests.helpers import ME, extracted, invoice_answer

LUMEN = {"name": "Lumen Studio SAS", "identifiers": {"siren": ["123456789"]}}
NORDHOST = {"name": "Nordhost GmbH"}
US = {"name": "Atelier Exemple SARL"}


def names(conn) -> list[str]:
    return [r["name"] for r in conn.execute("select name from entities where not is_me order by name")]


def entity(conn, name: str) -> int:
    return conn.execute("select id from entities where name = %s", [name]).fetchone()["id"]


@pytest.fixture
def docs(conn):
    """An invoice from Lumen Studio and one from Nordhost, read and resolved."""
    save_me(conn, ME)
    lumen = extracted(conn, invoice_answer(LUMEN, US, number="F-1"))
    nordhost = extracted(conn, invoice_answer(NORDHOST, US, number="N-1", gross=41.65))
    resolve_all(conn)
    return {"lumen": lumen, "nordhost": nordhost}


def test_a_removed_company_is_gone_and_its_documents_and_records_stay(docs, conn, client):
    lumen = entity(conn, "Lumen Studio SAS")
    r = client.delete(f"/api/entities/{lumen}")
    correction = conn.execute("select id, kind, evidence from corrections").fetchone()
    assert r.status_code == 200 and r.json() == {
        "status": "removed", "correction_id": correction["id"],
        "entity": {"id": lumen, "name": "Lumen Studio SAS", "kind": "company"}}
    assert (correction["kind"], correction["evidence"]) == ("remove_entity", "Removed on Companies & people")
    assert names(conn) == ["Nordhost GmbH"] and client.get(f"/api/entities/{lumen}").status_code == 404
    assert [e["name"] for e in client.get("/api/entities").json()["entities"]] == ["Nordhost GmbH"]
    # Nothing but the entity and what was said about it: both documents and both invoices are still there.
    assert conn.execute("select count(*) as n from documents").fetchone()["n"] == 2
    kept = conn.execute("select document_id, counterparty, amount_gross from records order by id").fetchall()
    assert [(k["document_id"], k["counterparty"]) for k in kept] == [
        (docs["lumen"], None), (docs["nordhost"], entity(conn, "Nordhost GmbH"))]
    assert conn.execute("select count(*) as n from facts").fetchone()["n"] == 1  # Nordhost's; Lumen's went with it


def test_it_is_still_gone_after_every_re_read(docs, conn):
    remove_entity(conn, entity(conn, "Lumen Studio SAS"))
    resolve_all(conn)  # everything rebuilt from the documents: Lumen comes back, and replay removes it again
    assert names(conn) == ["Nordhost GmbH"] and conflict_count(conn) == 0
    resolve_document(conn, docs["lumen"])  # its own document read again
    assert names(conn) == ["Nordhost GmbH"] and conflict_count(conn) == 0
    again = extracted(conn, invoice_answer({"name": "LUMEN STUDIO", "identifiers": {"siren": ["123456789"]}}, US,
                                           number="F-2"))
    resolve_document(conn, again)  # a new document that writes its name another way, with the same number
    assert names(conn) == ["Nordhost GmbH"] and conflict_count(conn) == 0
    assert conn.execute("select counterparty from records where document_id = %s", [again]).fetchone() == {
        "counterparty": None}


def test_undo_brings_it_back_at_the_next_resolve(docs, conn, client):
    correction = client.delete(f"/api/entities/{entity(conn, 'Lumen Studio SAS')}").json()["correction_id"]
    [entry] = client.get("/api/corrections").json()["entries"]
    assert (entry["id"], entry["kind"], entry["summary"], entry["status"]) == \
        (correction, "remove_entity", "Remove Lumen Studio SAS", "active")
    undone = client.post(f"/api/corrections/{correction}/undo")
    assert undone.status_code == 200 and undone.json()["status"] == "revoked"
    assert names(conn) == ["Lumen Studio SAS", "Nordhost GmbH"]  # undo re-reads the documents without the removal
    assert conn.execute("select counterparty from records where document_id = %s", [docs["lumen"]]).fetchone() == {
        "counterparty": entity(conn, "Lumen Studio SAS")}
    resolve_all(conn)
    assert names(conn) == ["Lumen Studio SAS", "Nordhost GmbH"]
    assert client.get("/api/corrections").json()["entries"][0]["status"] == "revoked"


def test_one_of_your_own_entries_is_refused_and_points_to_who_i_am(docs, conn, client):
    mine = entity(conn, "Atelier Exemple SARL")
    r = client.delete(f"/api/entities/{mine}")
    assert (r.status_code, r.json()) == (409, {
        "detail": "Atelier Exemple SARL is one of your own entries: remove it on Who I am instead."})
    with pytest.raises(CorrectionError):
        remove_entity(conn, mine)
    with pytest.raises(NotFoundError):
        remove_entity(conn, 999999)
    assert client.delete("/api/entities/999999").status_code == 404
    assert conn.execute("select count(*) as n from corrections").fetchone()["n"] == 0
    assert entity(conn, "Atelier Exemple SARL") == mine


def test_the_second_team_gets_404_for_the_first_teams_entity(docs, conn, client2):
    lumen = entity(conn, "Lumen Studio SAS")
    assert client2.delete(f"/api/entities/{lumen}").status_code == 404
    assert names(conn) == ["Lumen Studio SAS", "Nordhost GmbH"]


def test_a_removal_in_one_team_leaves_the_same_company_in_another(docs, conn, conn2):
    save_me(conn2, ME)
    extracted(conn2, invoice_answer(LUMEN, US))
    resolve_all(conn2)
    remove_entity(conn, entity(conn, "Lumen Studio SAS"))
    resolve_all(conn2)  # team 2's re-read replays team 2's ledger only
    assert names(conn) == ["Nordhost GmbH"] and names(conn2) == ["Lumen Studio SAS"]


def test_removing_what_was_merged_takes_both_and_later_documents_raise_no_conflict(docs, conn):
    extracted(conn, invoice_answer({"name": "Lumen Design Paris"}, US, number="F-9"))
    resolve_all(conn)
    merge = propose_merge_entities(conn, source_entity_id=entity(conn, "Lumen Design Paris"),
                                   target_entity_id=entity(conn, "Lumen Studio SAS"), evidence="same company")
    apply_proposal(conn, merge["id"])
    assert names(conn) == ["Lumen Studio SAS", "Nordhost GmbH"]
    remove_entity(conn, entity(conn, "Lumen Studio SAS"))
    resolve_all(conn)
    assert names(conn) == ["Nordhost GmbH"] and conflict_count(conn) == 0
    # A later document that names the merged-in spelling: nothing to merge into, the removal takes it, no conflict.
    resolve_document(conn, extracted(conn, invoice_answer({"name": "Lumen Design Paris"}, US, number="F-10")))
    assert names(conn) == ["Nordhost GmbH"] and conflict_count(conn) == 0
    resolve_document(conn, docs["nordhost"])  # and a document that has nothing to do with it
    assert conflict_count(conn) == 0
    # Undoing the removal brings the merged company back, as one.
    removal = [e for e in list_corrections(conn)[1] if e["kind"] == "remove_entity"][0]["id"]
    undo_correction(conn, removal)
    assert names(conn) == ["Lumen Studio SAS", "Nordhost GmbH"] and conflict_count(conn) == 0


def test_earlier_corrections_keep_working_after_a_removal(docs, conn):
    record = conn.execute("select id from records where document_id = %s", [docs["lumen"]]).fetchone()["id"]
    apply_proposal(conn, propose_correct_record(conn, record_id=record, evidence="in dollars", currency="USD")["id"])
    remove_entity(conn, entity(conn, "Lumen Studio SAS"))
    resolve_all(conn)
    kept = conn.execute("select currency, counterparty from records where document_id = %s", [docs["lumen"]]).fetchone()
    assert kept == {"currency": "USD", "counterparty": None} and conflict_count(conn) == 0


def test_the_chat_model_has_no_tool_to_remove_an_entity(conn):
    offered = {t["function"]["name"] for t in tools_for(allow_corrections=True)}
    assert offered == {"sql", "search", "open", *CORRECTION_TOOLS} and not any("remove" in name for name in offered)
    # Nor can a proposal carry it: the screen's removal is applied at once, by the person.
    with pytest.raises(Exception, match="correction_proposals_kind_check"):
        conn.execute("insert into correction_proposals (kind) values ('remove_entity')")
