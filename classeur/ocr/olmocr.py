"""olmOCR served by vLLM: one page image in, markdown out."""
import base64

import yaml

from classeur.http import request_json
from classeur.ocr import markdown_blocks
from classeur.ocr.pages import rotate_png
from classeur.readers import Element

MODEL = "allenai/olmOCR-2-7B-1025-FP8"
LONGEST = 1288  # longest side of the page images, as the model was trained

# olmocr v0.4.0 olmocr/prompts/prompts.py build_no_anchoring_v4_yaml_prompt() (Apache-2.0)
PROMPT = (
    "Attached is one page of a document that you must process. "
    "Just return the plain text representation of this document as if you were reading it naturally. Convert equations to LateX and tables to HTML.\n"
    "If there are any figures or charts, label them with the following markdown syntax ![Alt text describing the contents of the figure](page_startx_starty_width_height.png)\n"
    "Return your output as markdown, with a front matter section on top specifying values for the primary_language, is_rotation_valid, rotation_correction, is_table, and is_diagram parameters."
)


def request_body(png: bytes) -> dict:
    image = f"data:image/png;base64,{base64.b64encode(png).decode()}"
    return {
        "model": MODEL,
        "temperature": 0.1,
        "max_tokens": 8000,
        "messages": [{"role": "user", "content": [{"type": "text", "text": PROMPT},
                                                  {"type": "image_url", "image_url": {"url": image}}]}],
    }


_MAX_FRONT_MATTER_CHARS = 16_384


class _NoAliasSafeLoader(yaml.SafeLoader):
    def fetch_anchor(self):
        raise yaml.YAMLError("YAML anchors are not allowed")

    def fetch_alias(self):
        raise yaml.YAMLError("YAML aliases are not allowed")


def parse_page(content: str) -> tuple[dict, str]:
    """The YAML front matter between the first two `---` lines, then the page text."""
    content = content.strip()
    if not content.startswith("---"):
        return {}, content
    parts = content.split("---", 2)
    if len(parts) < 3:
        return {}, content
    _, front, text = parts
    if len(front) > _MAX_FRONT_MATTER_CHARS:
        return {}, text.strip()
    try:
        meta = yaml.load(front, Loader=_NoAliasSafeLoader)
    except yaml.YAMLError:
        meta = None
    return meta if isinstance(meta, dict) else {}, text.strip()


def _read(png: bytes, base_url: str, post) -> tuple[dict, str]:
    response = post("POST", f"{base_url}/v1/chat/completions", request_body(png), {}, 300)
    return parse_page(response["choices"][0]["message"]["content"])


def olmocr_page(png: bytes, page: int, base_url: str, post=request_json) -> list[Element]:
    meta, text = _read(png, base_url, post)
    turn = meta.get("rotation_correction")
    if meta.get("is_rotation_valid") is False and turn in (90, 180, 270):
        # The model says the page is sideways: turn it as olmocr's pipeline.py (v0.4.0) does, and ask once more.
        _, text = _read(rotate_png(png, turn), base_url, post)
    return [Element(kind, block, page=page, locator={"block": n}, method="ocr:olmocr")
            for n, (kind, block) in enumerate(markdown_blocks(text), 1)]
