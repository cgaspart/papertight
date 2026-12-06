from classeur import queries
from tests.helpers import doc_with


def test_document_pages_its_elements_and_hides_errors_from_guests(conn):
    doc = doc_with(conn, "one", "two", "three")
    conn.execute("update documents set status = 'failed', error = 'Traceback ...' where id = %s", [doc])
    got = queries.document(conn, doc, is_admin=False, elements_offset=1, elements_limit=1)
    assert [e["text"] for e in got["elements"]] == ["two"] and got["elements_total"] == 3
    assert got["document"]["error"] is None
    assert queries.document(conn, doc, is_admin=True)["document"]["error"] == "Traceback ..."
    assert queries.document(conn, 999_999, is_admin=False) is None
