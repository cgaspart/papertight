from classeur.extract_check import score
from classeur.identity import load_me, save_me
from classeur.resolve import resolve_all, resolve_document
from tests.helpers import extracted, invoice_answer

# Made-up: a person, the holding they own, and a subsidiary the holding owns.
PROFILE = [
    {"kind": "person", "name": "Camille Exemple", "aliases": [], "identifiers": {"emails": ["camille@exemple.fr"]}},
    {"kind": "company", "name": "Holding Exemple", "aliases": [], "identifiers": {"siren": "111111111"},
     "owned_by": "Camille Exemple"},
    {"kind": "company", "name": "Subsidiary A SAS", "aliases": [], "identifiers": {"siren": "222222222"},
     "owned_by": "Holding Exemple"},
]
NORDHOST = {"name": "Nordhost GmbH"}
HOLDING = {"name": "Holding Exemple", "identifiers": {"siren": ["111111111"]}}
SUB = {"name": "Subsidiary A SAS", "identifiers": {"siren": ["222222222"]}}


def _record(conn) -> dict:
    return conn.execute("""select r.direction, o.name as own, c.name as cp from records r
                           left join entities o on o.id = r.own_entity left join entities c on c.id = r.counterparty
                           where r.type = 'invoice'""").fetchone()


def _id(conn, name: str) -> int:
    return conn.execute("select id from entities where name = %s", [name]).fetchone()["id"]


def _owns(conn) -> list[tuple]:
    return [(r["a"], r["b"]) for r in conn.execute(
        """select a.name as a, b.name as b from links l join entities a on a.id = l.from_entity
           join entities b on b.id = l.to_entity where l.type = 'owns' order by a.id""")]


def test_each_record_says_which_of_your_companies_it_belongs_to(conn):
    save_me(conn, PROFILE)
    resolve_document(conn, extracted(conn, invoice_answer(NORDHOST, SUB, gross=41.65)))
    assert _record(conn) == {"direction": "received", "own": "Subsidiary A SAS", "cp": "Nordhost GmbH"}


def test_an_invoice_between_your_companies_is_seen_from_the_seller(conn):
    save_me(conn, PROFILE)
    resolve_document(conn, extracted(conn, invoice_answer(HOLDING, SUB, gross=2000, number="MF-1")))
    assert _record(conn) == {"direction": "sent", "own": "Holding Exemple", "cp": "Subsidiary A SAS"}


def test_the_same_one_of_yours_on_both_sides_stays_flagged(conn):
    save_me(conn, PROFILE)
    resolve_document(conn, extracted(conn, invoice_answer(SUB, {"name": "SUBSIDIARY A"})))
    assert _record(conn)["direction"] is None


def test_who_owns_what_is_saved_and_survives_rereading(conn):
    save_me(conn, PROFILE)
    owns = [("Camille Exemple", "Holding Exemple"), ("Holding Exemple", "Subsidiary A SAS")]
    assert _owns(conn) == owns
    assert [e["owned_by"] for e in load_me(conn)] == [None, "Camille Exemple", "Holding Exemple"]
    resolve_all(conn)
    assert _owns(conn) == owns
    save_me(conn, PROFILE)
    assert _owns(conn) == owns


def test_who_i_am_saves_who_owns_what(client, conn):
    r = client.put("/api/identity", json={"entities": [
        {"kind": "person", "name": "Camille Exemple", "identifiers": "email: camille@exemple.fr"},
        {"kind": "company", "name": "Holding Exemple", "identifiers": "siren: 111111111", "owned_by": "Camille Exemple"},
        {"kind": "company", "name": "Subsidiary A SAS", "identifiers": "siren: 222222222", "owned_by": "Holding Exemple"},
        {"kind": "company", "name": "", "owned_by": None}]})
    assert r.status_code == 200
    assert _owns(conn) == [("Camille Exemple", "Holding Exemple"), ("Holding Exemple", "Subsidiary A SAS")]
    page = client.get("/api/identity").json()["entities"]
    assert [(e["name"], e["owned_by"]) for e in page] == [
        ("Camille Exemple", None), ("Holding Exemple", "Camille Exemple"), ("Subsidiary A SAS", "Holding Exemple")]
    assert page[2]["id"] == _id(conn, "Subsidiary A SAS")  # the screen links each entry to its own page


def test_a_document_says_which_of_your_companies(client, conn):
    save_me(conn, PROFILE)
    bill = extracted(conn, invoice_answer(NORDHOST, SUB, gross=41.65))
    fees = extracted(conn, invoice_answer(HOLDING, SUB, gross=2000, number="MF-1"))
    resolve_all(conn)
    [record] = client.get(f"/api/documents/{bill}").json()["records"]
    assert (record["direction"], record["own_name"], record["counterparty_is_me"]) == \
        ("received", "Subsidiary A SAS", False)
    [record] = client.get(f"/api/documents/{fees}").json()["records"]  # between your companies
    assert (record["own_name"], record["counterparty_name"], record["counterparty_is_me"]) == \
        ("Holding Exemple", "Subsidiary A SAS", True)


def test_your_company_page_shows_its_own_invoices_from_its_side(client, conn):
    save_me(conn, PROFILE)
    extracted(conn, invoice_answer(HOLDING, SUB, gross=2000, number="MF-1"))
    extracted(conn, invoice_answer(NORDHOST, HOLDING, gross=41.65, number="H-1"))
    resolve_all(conn)
    def page(name):
        return client.get(f"/api/entities/{_id(conn, name)}").json()
    assert page("Holding Exemple")["totals"] == {"received": [{"currency": "EUR", "total": 41.65}],
                                                 "sent": [{"currency": "EUR", "total": 2000.0}]}
    assert page("Subsidiary A SAS")["totals"]["received"] == [{"currency": "EUR", "total": 2000.0}]
    assert [i["other"] for i in page("Nordhost GmbH")["invoices"]] == ["Holding Exemple"]


def test_score_checks_which_of_your_companies(conn):
    save_me(conn, PROFILE)
    doc = extracted(conn, invoice_answer(NORDHOST, SUB))
    resolve_all(conn)
    assert score(conn, [{"document_id": doc, "own": "SUBSIDIARY A"}]) == {"own": {"right": 1, "checked": 1, "missed": []}}
