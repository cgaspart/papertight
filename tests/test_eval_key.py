import json

import pytest

from classeur.eval_key import committed_fingerprint, fingerprint, load_key, summary


def _entry(i, tag="element-only", doc=7, **source):
    return {"id": i, "question": f"q{i}", "expected": f"a{i}", "tag": tag, "long_doc": doc in (4, 39, 41),
            "source": {"document_id": doc, "file": "f.pdf", **(source or {"page": 1})}}


def _key():
    key = [_entry(i, "records") for i in range(1, 5)]                       # 4 records
    key += [_entry(i, doc=39, row=i) for i in range(5, 8)]                  # 3 rows of #39
    key += [_entry(i, "report-known") for i in range(8, 11)]                # 3 report-known
    key += [_entry(i) for i in range(11, 27)]                               # 16 element-only
    return key


def _write(tmp_path, key):
    p = tmp_path / "key.json"
    p.write_text(json.dumps(key))
    return p


def test_a_valid_key_loads_and_counts(tmp_path):
    key = load_key(_write(tmp_path, _key()))
    assert summary(key) == {"questions": 26, "records": 4, "element-only": 19, "report-known": 3,
                            "long_doc": 3, "rows_39": 3}


def test_more_than_four_records_questions_are_refused(tmp_path):
    key = _key()
    key[10]["tag"] = "records"
    with pytest.raises(ValueError, match="records"):
        load_key(_write(tmp_path, key))


def test_fewer_than_three_row_lookups_on_39_are_refused(tmp_path):
    key = _key()
    key[4] = _entry(5)
    with pytest.raises(ValueError, match="39"):
        load_key(_write(tmp_path, key))


def test_every_problem_is_named(tmp_path):
    key = _key()
    key[11]["tag"] = "other"                      # unknown tag
    key[12]["id"] = key[13]["id"]                 # duplicate id
    key[14]["source"] = {"document_id": 7, "file": "f.pdf"}  # neither page nor row
    key[15] = _entry(16, doc=41)
    key[15]["long_doc"] = False                   # #41 not flagged
    with pytest.raises(ValueError) as e:
        load_key(_write(tmp_path, key))
    msg = str(e.value)
    assert "tag" in msg and "duplicate" in msg and "page or row" in msg and "long_doc" in msg


def test_a_key_must_have_26_questions(tmp_path):
    with pytest.raises(ValueError, match="26"):
        load_key(_write(tmp_path, _key()[:25]))


def test_the_fingerprint_and_the_committed_line_agree(tmp_path):
    p = _write(tmp_path, _key())
    doc = tmp_path / "key.md"
    doc.write_text(f"# Key\n\nsha256: {fingerprint(p)}\n")
    assert committed_fingerprint(doc) == fingerprint(p)
    assert committed_fingerprint(tmp_path / "missing.md") is None


def test_the_second_key_has_its_own_rules_and_fingerprint_file(tmp_path):
    from classeur.eval_key import KEY_2_DOC, rules_for

    kinds = ["total", "lookup", "list", "count", "compare", "cross-doc", "not-in-docs"]
    key = [_entry(i, kinds[i % 7]) for i in range(101, 118)]  # 17 questions, no rows of #39 needed
    p = tmp_path / "eval_answers_2.json"
    p.write_text(json.dumps(key))
    assert len(load_key(p)) == 17 and rules_for(p)["doc"] == KEY_2_DOC
    key[0]["tag"] = "records"  # the first key's tags don't apply
    p.write_text(json.dumps(key))
    with pytest.raises(ValueError, match="tag"):
        load_key(p)
