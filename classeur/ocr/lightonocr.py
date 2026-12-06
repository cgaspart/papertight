"""LightOnOCR-3 served by vLLM: one page image in, labelled blocks with boxes out (its "grounding" mode)."""
import base64
import re

from classeur.http import request_json
from classeur.ocr import markdown_blocks
from classeur.readers import Element

LONGEST = 2048  # the model card renders at 400 DPI, then shrinks to a 2,048 px longest edge
# One block: a "![label](x0,y0,x1,y1)" marker opening a line, coordinates 0–1000 from the top-left, then its
# text, which starts on the marker's line (as the model answers) or the next.
_MARKER = re.compile(r"^!\[([^\]\n]+)\]\((\d+),\s*(\d+),\s*(\d+),\s*(\d+)\)", re.M)


def request_body(png: bytes, model: str) -> dict:
    image = f"data:image/png;base64,{base64.b64encode(png).decode()}"
    return {
        "model": model,
        "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": image}},
                                                  {"type": "text", "text": "grounding"}]}],
        # The model card's settings, but 8,192 output tokens: 4,096 cut dense statement pages mid-table. The served
        # 16,384-token window still fits a 2,048 px page (about 3,800 tokens) plus this.
        "max_tokens": 8192, "temperature": 0.2, "top_p": 0.9,
    }


def parse_grounding(content: str) -> list[tuple[str, list[float] | None, str]]:
    """(label, box as page fractions, text) per block. Text outside any block is read as plain markdown."""
    markers = list(_MARKER.finditer(content))
    head = content[:markers[0].start()] if markers else content
    blocks = [(kind, None, text) for kind, text in markdown_blocks(head)]
    for marker, following in zip(markers, markers[1:] + [None]):
        label = marker.group(1).rstrip("+")  # "+" marks a continuation of the block before
        text = content[marker.end():following.start() if following else len(content)].strip()
        if label == "title":
            text = text.lstrip("#").strip()
        if text:  # image blocks without a description carry nothing to read
            blocks.append((label, [int(v) / 1000 for v in marker.groups()[1:]], text))
    return blocks


def lightonocr_page(png: bytes, page: int, base_url: str, post=request_json, *, model: str,
                    method: str) -> list[Element]:
    reply = post("POST", f"{base_url}/v1/chat/completions", request_body(png, model), {}, 300)
    return [Element(kind, text, page=page, bbox=box, locator={"block": n}, method=method)
            for n, (kind, box, text) in enumerate(parse_grounding(reply["choices"][0]["message"]["content"]), 1)]
