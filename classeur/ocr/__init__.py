"""OCR: turning page images into elements."""
import re

_IMAGE_PLACEHOLDER = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def markdown_blocks(md: str) -> list[tuple[str, str]]:
    blocks = []
    for block in re.split(r"\n\s*\n", md.strip()):
        block = block.strip()
        if not block or _IMAGE_PLACEHOLDER.fullmatch(block):
            continue
        if block.startswith("#"):
            blocks.append(("title", block.lstrip("#").strip()))
        elif all(line.lstrip().startswith("|") for line in block.splitlines()) or block.lower().startswith("<table"):
            blocks.append(("table", block))
        else:
            blocks.append(("paragraph", block))
    return blocks
