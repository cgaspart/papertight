import pytest


def document(conn, name, uploaded="2026-11-01", *, kind=None, occurred=None, parent=None, status="done"):
    doc_id = conn.execute(
        """insert into documents (filename, sha256, created_at, status, parent_id)
           values (%s, %s, %s, %s, %s) returning id""", [name, name, uploaded, status, parent],
    ).fetchone()["id"]
    if kind:
        conn.execute("insert into records (document_id, type, occurred_at) values (%s, %s, %s)",
                     [doc_id, kind, occurred])
    return doc_id


def element(conn, doc_id, text, *, kind="paragraph"):
    return conn.execute("insert into elements (document_id, kind, text) values (%s, %s, %s) returning id",
                        [doc_id, kind, text]).fetchone()["id"]


def test_archive_finds_nested_passages_with_one_root_and_matching_excerpts(client, conn, conn2):
    mail = document(conn, "forwarded.eml", "2023-02-09")
    thread = document(conn, "nested.eml", parent=mail)
    attachment = document(conn, "contract.pdf", parent=thread)
    passage = element(conn, attachment, ("boilerplate " * 130) + "unusual provision in the geothermal lease.")
    element(conn, attachment, "Another geothermal provision.")
    invoice = document(conn, "bill.pdf", "2024-03-12", kind="invoice")
    element(conn, invoice, "A third GEOTHERMAL provision")
    miss = document(conn, "unrelated.pdf")
    element(conn, miss, "A geothermal installation.")
    private = document(conn2, "geothermal provision private.pdf", kind="quote")
    element(conn2, private, "geothermal provision private")

    params = {"q": "geothermal provision", "limit": 1}
    first = client.get("/api/archive", params=params).json()
    assert first["total"] == 2 and first["folders"]["Invoices"] == 1 and first["folders"]["Other"] == 1
    assert first["periods"] == [{"year": 2024, "month": 3, "count": 1}, {"year": 2023, "month": 2, "count": 1}]
    assert [row["id"] for row in first["documents"]] == [invoice]
    second = client.get("/api/archive", params=params | {"cursor": first["next_cursor"]}).json()
    assert second["next_cursor"] is None and [row["id"] for row in second["documents"]] == [mail]
    match = second["documents"][0]["match"]
    assert (match["document_id"], match["element_id"]) == (attachment, passage)
    assert "geothermal" in match["text"] and "provision" in match["text"] and "<b>" not in match["text"]
    assert len(match["text"]) <= 300
    assert all(row["match"] is None for row in client.get("/api/archive").json()["documents"])


def test_archive_filename_only_hit_can_be_an_attachment_and_escapes_patterns(client, conn):
    mail = document(conn, "message.eml")
    document(conn, "50%!_SPECIAL.pdf", parent=mail)
    document(conn, "50x!_special.pdf")
    document(conn, "50%!Xspecial.pdf")
    found = client.get("/api/archive", params={"q": "50%!_special"}).json()
    assert [(row["id"], row["match"]) for row in found["documents"]] == [(mail, None)]
    short = client.get("/api/archive", params={"q": "_"}).json()
    assert short["total"] == 2


def test_archive_hit_lookup_is_restricted_to_the_app_and_selected_team(conn, conn2):
    ours = document(conn, "target.pdf")
    theirs = document(conn2, "target.pdf")
    element(conn, ours, "target")
    element(conn2, theirs, "target")
    assert [hit["document_id"] for hit in conn.execute("select * from archive_hits('target')")] == [ours]
    assert not conn.execute("select has_function_privilege('agents','archive_hits(text)','execute') as ok").fetchone()["ok"]
    conn.execute("reset classeur.team")
    assert conn.execute("select * from archive_hits('target')").fetchall() == []


def test_archive_searches_the_entire_team_and_treats_wildcards_literally(client, conn, conn2):
    old = document(conn, "REPORT_%_2022.pdf", kind="credit_note", occurred="2022-12-31")
    document(conn, "REPORTxyz2022.pdf", kind="invoice")
    document(conn, "REPORT_%_child.pdf", kind="receipt", parent=old)
    document(conn2, "REPORT_%_private.pdf", kind="contract")
    conn.execute("""insert into documents (sha256, filename)
                    select 'new-' || n, 'file-' || n from generate_series(1, 505) n""")
    result = client.get("/api/archive", params={"q": "report_%_"}).json()
    assert [d["id"] for d in result["documents"]] == [old]
    assert result["total"] == 1 and result["next_cursor"] is None
    assert result["folders"] == {"Invoices": 1, "Quotes": 0, "Statements": 0, "Contracts": 0, "Receipts": 0, "Other": 0}
    assert result["periods"] == [{"year": 2022, "month": 12, "count": 1}]


def test_archive_facets_and_dates_follow_the_main_record(client, conn):
    invoice = document(conn, "one.pdf", kind="invoice", occurred="2023-01-30")
    document(conn, "two.pdf", "2023-01-21", kind="credit_note")
    document(conn, "three.pdf", kind="quote", occurred="2024-03-02")
    for kind in ("receipt", "statement", "contract", "email"):
        document(conn, kind, kind=kind)
    statement = document(conn, "statement.pdf", kind="bank_line", occurred="2030-02-01")
    conn.execute("insert into records (document_id, type, occurred_at) values (%s, 'bank_statement', '2024-04-05')",
                 [statement])
    document(conn, "unknown.pdf")
    pending = document(conn, "pending", "2026-01-01 00:30:00+02", kind="invoice", status="extracting")
    conn.execute("insert into records (document_id, type, occurred_at) values (%s, 'bank_line', '2028-02-01')", [invoice])
    result = client.get("/api/archive").json()
    assert result["folders"] == {"Invoices": 2, "Quotes": 1, "Statements": 2, "Contracts": 1, "Receipts": 1, "Other": 2}
    assert result["total"] == 10
    stmt = next(d for d in result["documents"] if d["id"] == statement)
    assert (stmt["type"], stmt["archive_date"]) == ("bank_statement", "2024-04-05")
    row = next(d for d in result["documents"] if d["id"] == pending)
    assert (row["archive_date"], row["date_source"], row["stage"]) == ("2025-12-31", "upload", "connecting")
    filtered = client.get("/api/archive", params={"folder": "Invoices", "year": 2023, "month": 1}).json()
    assert filtered["total"] == 2 and filtered["folders"] == result["folders"]
    assert [(d["archive_date"], d["date_source"]) for d in filtered["documents"]] == [
        ("2023-01-30", "document"), ("2023-01-21", "upload")]
    none = client.get("/api/archive", params={"folder": "Invoices", "year": 1999}).json()
    assert none["documents"] == [] and none["total"] == 0 and none["next_cursor"] is None
    assert none["periods"] == [{"year": 2023, "month": 1, "count": 2}]


def test_archive_pages_keep_their_place_among_tied_dates(client, conn):
    ids = [document(conn, str(i), kind="receipt", occurred="2025-12-24") for i in range(4)]
    first = client.get("/api/archive", params={"limit": 2}).json()
    assert [d["id"] for d in first["documents"]] == ids[::-1][:2]
    document(conn, "arrived while browsing", kind="receipt", occurred="2025-12-25")
    second = client.get("/api/archive", params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert [d["id"] for d in second["documents"]] == ids[::-1][2:]
    assert second["total"] == 5 and second["next_cursor"] is None


@pytest.mark.parametrize("params", [{"folder": "unknown"}, {"month": 4}, {"year": 0}, {"year": 2025, "month": 13},
                                    {"limit": 0}, {"limit": 101}, {"cursor": "invalid"}, {"cursor": "2024-02-30.1"},
                                    {"q": "\x00"}, {"q": "x" * 256}])
def test_archive_rejects_invalid_filters(client, params):
    assert client.get("/api/archive", params=params).status_code == 422


def test_archive_limits_raw_errors_to_admins(client, owner_client, conn, anon):
    row = document(conn, "err.pdf", status="failed")
    conn.execute("update documents set error = 'internal diagnostic' where id = %s", [row])
    assert anon.get("/api/archive").status_code == 401
    assert client.get("/api/archive").json()["documents"][0]["error"] is None
    assert owner_client.get("/api/archive").json()["documents"][0]["error"] == "internal diagnostic"


def test_small_home_list_tracks_off_page_work_and_respects_the_kind_filter(client, conn, monkeypatch):
    monkeypatch.delenv("GPU_AUTOSCALE", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    pdf = document(conn, "scan.pdf", status="ocr")
    conn.execute("update documents set kind = 'pdf' where id = %s", [pdf])
    document(conn, "extracting.txt", status="extracting")
    current = document(conn, "latest.txt")
    document(conn, "attachment.txt", parent=current, status="queued")
    data = client.get("/api/documents", params={"limit": 1}).json()
    assert [d["id"] for d in data["documents"]] == [current]
    assert data["total"] == 3 and data["read"] == 1
    assert data["busy"] is False and data["waiting_for_gpu"] is True and data["waiting_for_llm"] is True
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only")
    assert client.get("/api/documents", params={"limit": 1}).json()["busy"] is True
    pdfs = client.get("/api/documents", params={"limit": 1, "kind": "pdf"}).json()
    assert [d["id"] for d in pdfs["documents"]] == [pdf]
    assert pdfs["busy"] is False and pdfs["waiting_for_gpu"] is True and pdfs["waiting_for_llm"] is False


def test_archive_table_match_excerpts_strip_markup_and_decode_entities(client, conn):
    html_doc = document(conn, "benchmark.pdf")
    html_table = (
        "<table><tr><td>Acteur</td><td>Prix d&#x27;entrée</td><td>Notes</td></tr>"
        + ("<tr><td>Autre</td><td>10 €</td><td>Remplissage standard sans mention particulière</td></tr>" * 8)
        + "<tr><td>Freebe</td><td>12,50 € TTC/mois</td><td>Selon l&#x27;offre jusqu&#x27;au 31/01/2027</td></tr>"
        + "</table>"
    )
    html_el = element(conn, html_doc, html_table, kind="table")

    md_doc = document(conn, "pricing.pdf")
    md_table = (
        "| Désignation           | Qté |   Total HT |\n"
        "| --------------------- | --- | ---------: |\n"
        "| Maintenance mensuelle |   1 |   500,00 € |\n"
        "| Option archivage      |   2 |   120,00 € |"
    )
    md_el = element(conn, md_doc, md_table, kind="table")

    html_hit = client.get("/api/archive", params={"q": "Freebe offre"}).json()["documents"][0]["match"]
    assert (html_hit["document_id"], html_hit["element_id"]) == (html_doc, html_el)
    assert set(html_hit) == {"document_id", "element_id", "text"}
    assert "Freebe" in html_hit["text"] and "l'offre" in html_hit["text"]
    assert "<td" not in html_hit["text"] and "&#x27;" not in html_hit["text"]
    assert len(html_hit["text"]) <= 300

    md_hit = client.get("/api/archive", params={"q": "archivage"}).json()["documents"][0]["match"]
    assert (md_hit["document_id"], md_hit["element_id"]) == (md_doc, md_el)
    assert "Option archivage | 2 | 120,00 €" in md_hit["text"]
    assert "---" not in md_hit["text"]
    assert len(md_hit["text"]) <= 300
