from classeur.gpu.recipes import RECIPES
from classeur.ocr.gpu_engine import PAGE_READERS
from classeur.ocr.lightonocr import lightonocr_page, parse_grounding, request_body

# The grounding format from the model card: a "![label](x0,y0,x1,y1)" line (0–1000 from the top-left), then the text.
GROUNDED = ("![title](80,70,920,140)\n# Company report 2025\n![text](80,175,920,225)\nRevenue rose 20%.\n"
            "![table+](100,300,900,600)\n<table><tr><td>Total</td><td>61.92</td></tr></table>\n"
            "![image](80,700,460,900)\n")


def test_request_body_matches_the_model_card_with_room_for_dense_pages():
    # The card's 4,096 output tokens cut two dense pages of your IB statement mid-table (Task 10).
    body = request_body(b"\x89PNG", "lightonai/LightOnOCR-3-4B")
    assert (body["model"], body["max_tokens"], body["temperature"], body["top_p"]) == (
        "lightonai/LightOnOCR-3-4B", 8192, 0.2, 0.9)
    image, text = body["messages"][0]["content"]
    assert image == {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw=="}}
    assert text == {"type": "text", "text": "grounding"}


def test_grounding_blocks_become_elements_with_boxes():
    reply = {"choices": [{"message": {"content": GROUNDED}}]}
    elements = lightonocr_page(b"png", 2, "http://gpu", post=lambda *a: reply, model="m", method="ocr:lightonocr-3-4b")
    assert [(e.kind, e.text, e.bbox) for e in elements] == [
        ("title", "Company report 2025", [0.08, 0.07, 0.92, 0.14]),
        ("text", "Revenue rose 20%.", [0.08, 0.175, 0.92, 0.225]),
        ("table", "<table><tr><td>Total</td><td>61.92</td></tr></table>", [0.1, 0.3, 0.9, 0.6])]
    assert all(e.page == 2 and e.method == "ocr:lightonocr-3-4b" for e in elements)


def test_a_reply_without_boxes_is_still_read():
    reply = {"choices": [{"message": {"content": "# FACTURE F-1\n\nTotal 300,00 €"}}]}
    elements = lightonocr_page(b"png", 1, "http://gpu", post=lambda *a: reply, model="m", method="ocr:x")
    assert [(e.kind, e.text, e.bbox) for e in elements] == [("title", "FACTURE F-1", None),
                                                            ("paragraph", "Total 300,00 €", None)]


def test_both_sizes_can_be_rented_and_read():
    for engine in ("lightonocr-3-4b", "lightonocr-3-0.8b"):
        assert engine in RECIPES and PAGE_READERS[engine][1] == 2048


def test_a_block_s_text_starts_on_its_marker_line():
    # LightOnOCR-3 4B's real answer on a generated invoice (Task 10): text follows the marker on the same line.
    content = ("![title](48,51,365,78) # FACTURE N° F-2026-0001\n\n"
               "![text](50,79,435,162) Studio Lumen SAS - 4 rue des Tanneurs, 69002 Lyon\n\n"
               "![table](52,161,882,418) <table>\n  <tr>\n    <td>Maintenance mensuelle</td>\n  </tr>\n</table>")
    assert parse_grounding(content) == [
        ("title", [0.048, 0.051, 0.365, 0.078], "FACTURE N° F-2026-0001"),
        ("text", [0.05, 0.079, 0.435, 0.162], "Studio Lumen SAS - 4 rue des Tanneurs, 69002 Lyon"),
        ("table", [0.052, 0.161, 0.882, 0.418], "<table>\n  <tr>\n    <td>Maintenance mensuelle</td>\n  </tr>\n</table>"),
    ]
