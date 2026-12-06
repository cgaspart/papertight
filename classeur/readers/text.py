from pathlib import Path

from classeur.readers import Element, ReadResult, decode_text, paragraphs


def read_txt(path: Path) -> ReadResult:
    text = decode_text(path.read_bytes())
    return ReadResult(
        method="text",
        elements=[Element("paragraph", block, locator={"line": line}) for line, block in paragraphs(text)],
    )
