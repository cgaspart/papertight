import base64
import io
import json
from pathlib import Path

from PIL import Image

from classeur.ocr.olmocr import PROMPT, olmocr_page, parse_page, request_body
from tests.helpers import png_of

FIXTURE = json.loads(Path("tests/fixtures/olmocr_response.json").read_text())


def test_request_body_matches_the_model_card():
    body = request_body(b"\x89PNG")
    assert (body["model"], body["temperature"], body["max_tokens"]) == ("allenai/olmOCR-2-7B-1025-FP8", 0.1, 8000)
    text_part, image_part = body["messages"][0]["content"]
    assert text_part == {"type": "text", "text": PROMPT}
    assert image_part == {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw=="}}


def test_parse_page_splits_front_matter():
    meta, text = parse_page("---\nprimary_language: fr\nis_rotation_valid: True\nrotation_correction: 0\n"
                            "is_table: False\nis_diagram: False\n---\nFACTURE F-1\n\nTotal 300,00 €\n")
    assert (meta["primary_language"], meta["is_rotation_valid"]) == ("fr", True)
    assert text == "FACTURE F-1\n\nTotal 300,00 €"


def test_page_elements_from_a_real_response():
    elements = olmocr_page(b"png", 3, "http://gpu", post=lambda *a: FIXTURE)
    assert elements and all(e.page == 3 and e.method == "ocr:olmocr" and e.bbox is None for e in elements)
    assert any("F-2026-0142" in e.text for e in elements)


def test_sideways_page_is_rotated_and_retried():
    calls = []

    def post(method, url, body, headers, timeout):
        calls.append(body)
        content = ("---\nis_rotation_valid: False\nrotation_correction: 90\n---\n" if len(calls) == 1
                   else "---\nis_rotation_valid: True\nrotation_correction: 0\n---\nUpright text")
        return {"choices": [{"message": {"content": content}}]}

    elements = olmocr_page(png_of(Image.new("RGB", (40, 10))), 1, "http://gpu", post=post)
    assert len(calls) == 2 and [e.text for e in elements] == ["Upright text"]
    resent = calls[1]["messages"][0]["content"][1]["image_url"]["url"].split(",", 1)[1]
    assert Image.open(io.BytesIO(base64.b64decode(resent))).size == (10, 40)  # the 40×10 page, turned
