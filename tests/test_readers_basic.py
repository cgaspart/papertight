import pytest

from classeur.readers import detect_kind
from classeur.readers.jsonr import json_elements
from classeur.readers.pages import _unsnappy, read_pages
from classeur.readers.text import read_txt
from tests.helpers import CALL, write


@pytest.mark.parametrize("name, head, kind", [
    ("a.PDF", b"%PDF-1.7", "pdf"), ("scan", b"%PDF-1.4", "pdf"), ("logo", b"\x89PNG\r\n\x1a\n", "image"),
    ("r.jpeg", b"\xff\xd8\xff\xe0", "image"), ("p.HEIC", b"\x00\x00\x00\x18ftypheic", "unsupported"),
    ("t.json", b"{", "json"), ("m.mbox", b"From ", "mbox"), ("x.xlsm", b"PK\x03\x04", "xlsx"),
    ("00001.eml", b"From: a", "eml"), ("notes.TXT", b"hi", "txt"),
    ("lease.pages", b"PK\x03\x04", "pages")])
def test_detect_kind(name, head, kind):
    assert detect_kind(name, head) == kind


def test_txt_paragraphs_with_line_numbers(tmp_path):
    r = read_txt(write(tmp_path, "n.txt", "Bonjour\nsuite\n\n\nFin é".encode("cp1252")))
    assert [(e.kind, e.text, e.locator) for e in r.elements] == [
        ("paragraph", "Bonjour\nsuite", {"line": 1}), ("paragraph", "Fin é", {"line": 5})]


def test_json_call_transcript():
    assert [(e.kind, e.text, e.locator) for e in json_elements(CALL)] == [
        ("fields", "call_id: c_8841 | started_at: 2026-11-18T14:02:00+01:00 | duration_s: 754", {"path": "$"}),
        ("item", "name: Me", {"path": "$.participants[0]"}),
        ("item", "name: Jason Martin | phone: +33 6 12 34 56 78", {"path": "$.participants[1]"}),
        ("item", "t: 00:11:52 | speaker: Jason Martin | text: Call me back next Tuesday.", {"path": "$.transcript[0]"})]


def test_json_flattens_nested_objects_and_skips_nulls():
    els = json_elements({"contact": {"phone": "1", "email": None}, "tags": ["a", "b"], "ok": True,
                         "meta": {"turns": [{"x": 1}]}})
    assert [(e.text, e.locator["path"]) for e in els] == [
        ("contact.phone: 1 | tags: a, b | ok: true", "$"), ("x: 1", "$.meta.turns[0]")]


def test_json_top_level_list_and_odd_keys():
    els = json_elements([{"first name": "Jo", "line items": [{"a": 1}]}, 3])
    assert [(e.kind, e.text, e.locator["path"]) for e in els] == [
        ("item", "first name: Jo", "$[0]"), ("item", "a: 1", '$[0]["line items"][0]'), ("values", "3", "$")]


def _pb(number: int, value: bytes | int) -> bytes:
    def varint(n):
        out = b""
        while n > 0x7F:
            out, n = out + bytes([n & 0x7F | 0x80]), n >> 7
        return out + bytes([n])
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    return varint(number << 3 | 2) + varint(len(value)) + value


def _iwa(*messages: tuple[int, bytes]) -> bytes:
    """One IWA chunk holding one object, snappy-encoded as a single literal."""
    info = b"".join(_pb(2, _pb(1, kind) + _pb(3, len(body))) for kind, body in messages)
    raw = bytes([len(_pb(1, 7) + info)]) + _pb(1, 7) + info + b"".join(body for _, body in messages)
    block = bytes([len(raw)]) + bytes([60 << 2, len(raw) - 1]) + raw  # tag 60: length-1 in the next byte
    return b"\x00" + len(block).to_bytes(3, "little") + block


def test_pages_body_and_table_cells(tmp_path):
    import zipfile
    path = tmp_path / "lease.pages"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Index/Document.iwa", _iwa((2001, _pb(3, "LEASE\nRent \ufffcPHP 17,000\u2028monthly\n\n".encode()))))
        z.writestr("Index/Tables/DataList-1-2.iwa", _iwa((6005, _pb(3, _pb(1, 1) + _pb(3, b"Unit 1")))))
        z.writestr("Index/DocumentStylesheet.iwa", _iwa((2001, _pb(3, b"style sample"))))
    assert [(e.kind, e.text) for e in read_pages(path).elements] == [
        ("paragraph", "LEASE"), ("paragraph", "Rent PHP 17,000"), ("paragraph", "monthly"), ("cell", "Unit 1")]


def test_unsnappy_overlapping_copy():
    assert _unsnappy(bytes([10, 0x08]) + b"abc" + bytes([0x0D, 3])) == b"abcabcabca"
