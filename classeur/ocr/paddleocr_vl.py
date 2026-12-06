"""PaddleOCR-VL behind PaddleX serving: one page image in, laid-out blocks with boxes out."""
import base64

from classeur.http import request_json
from classeur.readers import Element

LONGEST = 2000  # longest side of the page images sent to it


def request_body(png: bytes) -> dict:
    # visualize False: otherwise every reply carries base64 preview images (~190 KB a page).
    return {"file": base64.b64encode(png).decode(), "fileType": 1, "visualize": False}


def elements_from_response(response: dict, page: int) -> list[Element]:
    if response.get("errorCode"):
        raise RuntimeError(response.get("errorMsg") or f"PaddleOCR-VL error {response['errorCode']}")
    result = response["result"]["layoutParsingResults"][0]["prunedResult"]
    size = (result["width"], result["height"]) * 2
    # The list is already in reading order. block_order is None for tables, headers and footers, so don't sort on it.
    return [Element(b["block_label"], b["block_content"].strip(), page=page,
                    bbox=[min(max(v / s, 0.0), 1.0) for v, s in zip(b["block_bbox"], size)],
                    locator={"block": b["block_id"]}, method="ocr:paddleocr-vl")
            for b in result["parsing_res_list"] if (b.get("block_content") or "").strip()]


def paddleocr_vl_page(png: bytes, page: int, base_url: str, post=request_json) -> list[Element]:
    return elements_from_response(post("POST", f"{base_url}/layout-parsing", request_body(png), {}, 300), page)
