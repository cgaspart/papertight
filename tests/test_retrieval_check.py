import json

from classeur.retrieval_check import hits, main


def test_hits_tell_the_document_from_the_exact_spot():
    row_source = {"document_id": 39, "row": 12}
    assert hits([{"document_id": 39, "page": None, "locator": {"row": 12}}], row_source) == (True, True)
    assert hits([{"document_id": 39, "page": None, "locator": {"row": 13}}], row_source) == (True, False)
    assert hits([{"document_id": 7, "page": 2, "locator": None}], row_source) == (False, False)
    assert hits([{"document_id": 7, "page": 2, "locator": None}], {"document_id": 7, "page": 2}) == (True, True)


def test_a_key_changed_after_its_fingerprint_is_refused(tmp_path, capsys):
    key = tmp_path / "key.json"
    key.write_text(json.dumps([]))
    doc = tmp_path / "key.md"
    doc.write_text("sha256: " + "0" * 64 + "\n")
    assert main(["--key", str(key), "--doc", str(doc), "3"]) == 1
    assert "fingerprint" in capsys.readouterr().err
