import json
from pathlib import Path

import pytest

from classeur.ocr.gpu_engine import gpu_ocr
from classeur.ocr.paddleocr_vl import elements_from_response, paddleocr_vl_page, request_body
from classeur.readers import Element
from tests.helpers import make_pdf

FIXTURE = json.loads(Path("tests/fixtures/paddleocr_vl_response.json").read_text())


def page_response(blocks: list[dict], width=1000, height=2000) -> dict:
    return {"errorCode": 0, "result": {"layoutParsingResults": [{"prunedResult": {
        "width": width, "height": height, "parsing_res_list": blocks}}]}}


def test_request_body_sends_an_image():
    assert request_body(b"\x89PNG") == {"file": "iVBORw==", "fileType": 1, "visualize": False}


def test_blocks_become_elements_with_page_fractions():
    response = page_response([
        {"block_label": "doc_title", "block_content": "FACTURE F-1", "block_bbox": [100, 200, 500, 260],
         "block_id": 0, "block_order": 1},
        {"block_label": "text", "block_content": "  ", "block_bbox": [0, 0, 1, 1], "block_id": 1, "block_order": 2}])
    [e] = elements_from_response(response, page=2)
    assert (e.kind, e.text, e.page, e.bbox, e.locator, e.method) == (
        "doc_title", "FACTURE F-1", 2, [0.1, 0.1, 0.5, 0.13], {"block": 0}, "ocr:paddleocr-vl")


def test_tables_and_footers_without_a_reading_order_keep_their_place():
    # Real pages: PaddleOCR-VL numbers only text blocks; tables, headers and footers get block_order None.
    response = page_response([
        {"block_label": "paragraph_title", "block_content": "FACTURE", "block_bbox": [0, 0, 9, 9], "block_id": 0,
         "block_order": 1},
        {"block_label": "table", "block_content": "<table><tr><td>Total</td></tr></table>",
         "block_bbox": [0, 10, 9, 19], "block_id": 1, "block_order": None},
        {"block_label": "text", "block_content": "IBAN FR76", "block_bbox": [0, 20, 9, 29], "block_id": 2,
         "block_order": 2},
        {"block_label": "footer", "block_content": "page 1", "block_bbox": [0, 30, 9, 39], "block_id": 3,
         "block_order": None}])
    assert [e.kind for e in elements_from_response(response, page=1)] == ["paragraph_title", "table", "text", "footer"]


def test_server_errors_are_raised():
    with pytest.raises(RuntimeError, match="bad file"):
        elements_from_response({"errorCode": 500, "errorMsg": "bad file"}, page=1)


def test_page_elements_from_a_real_response():
    elements = paddleocr_vl_page(b"png", 1, "http://gpu", post=lambda *a: FIXTURE)
    assert any("F-2026-0142" in e.text for e in elements) and all(e.bbox for e in elements)


def test_gpu_ocr_reads_each_requested_page():
    seen = []

    def fake_page(png, page, base_url):
        seen.append((page, base_url))
        return [Element("text", f"p{page}", page=page, method="ocr:x")]

    engine = gpu_ocr("olmocr", "http://127.0.0.1:18080", readers={"olmocr": (fake_page, 1288)})
    assert [e.text for e in engine(make_pdf(["a", None, None]), "application/pdf", [2, 3])] == ["p2", "p3"]
    assert seen == [(2, "http://127.0.0.1:18080"), (3, "http://127.0.0.1:18080")]
