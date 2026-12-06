from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path


@dataclass
class Element:
    kind: str
    text: str
    page: int | None = None
    bbox: list[float] | None = None      # [x0, y0, x1, y1] as fractions of the page, top-left origin
    locator: dict | None = None
    confidence: float | None = None
    method: str | None = None            # None → the ReadResult's method


@dataclass
class Child:
    """A file found inside a file: an email attachment, a message in an .mbox."""
    filename: str
    data: bytes


@dataclass
class ReadResult:
    method: str
    elements: list[Element] = field(default_factory=list)
    parsed: dict = field(default_factory=dict)
    children: Iterable[Child] = field(default_factory=list)   # may be a generator (big .mbox); read it once
    ocr_pages: list[int] = field(default_factory=list)   # 1-based pages with no text layer


def decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")  # French exports from Windows tools


def paragraphs(text: str) -> list[tuple[int, str]]:
    """Runs of non-blank lines, with the 1-based line number where each starts."""
    out, block, start = [], [], 0
    for n, line in enumerate(text.splitlines() + [""], 1):
        if line.strip():
            start = start if block else n
            block.append(line.rstrip())
        elif block:
            out.append((start, "\n".join(block)))
            block = []
    return out


def sniff_image_mime(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


EXTENSIONS = {
    ".pdf": "pdf", ".docx": "docx", ".pptx": "pptx", ".html": "html", ".htm": "html", ".md": "md",
    ".txt": "txt", ".xlsx": "xlsx", ".xlsm": "xlsx", ".xls": "xls", ".csv": "csv", ".eml": "eml", ".mbox": "mbox",
    ".json": "json", ".pages": "pages", ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image",
}


def detect_kind(filename: str, head: bytes) -> str:
    # Content wins over the name: attachments often have no extension or a wrong one.
    if head.startswith(b"%PDF"):
        return "pdf"
    if sniff_image_mime(head):
        return "image"
    return EXTENSIONS.get(Path(filename).suffix.lower(), "unsupported")


def read_image(path: Path) -> ReadResult:
    if office.local_ocr_enabled() and not office.gpu_reads_pdfs():
        return office.read_image_local(path)
    return ReadResult(method="image", ocr_pages=[1])


# Imported here, after the classes above, because the reader modules import them.
from classeur.readers.jsonr import read_json  # noqa: E402
from classeur.readers.mail import read_eml, read_mbox  # noqa: E402
from classeur.readers import office  # noqa: E402
from classeur.readers.office import read_office  # noqa: E402
from classeur.readers.pages import read_pages  # noqa: E402
from classeur.readers.sheets import read_csv, read_xls, read_xlsx  # noqa: E402
from classeur.readers.text import read_txt  # noqa: E402

READERS: dict[str, Callable[[Path], ReadResult]] = {
    "csv": read_csv,
    "eml": read_eml,
    "image": read_image,
    "json": read_json,
    "mbox": read_mbox,
    "pages": read_pages,
    "txt": read_txt,
    "xls": read_xls,
    "xlsx": read_xlsx,
    **{kind: partial(read_office, kind=kind) for kind in ("docx", "pptx", "html", "md")},
}


def read(path: Path, kind: str) -> ReadResult:
    if kind == "pdf":  # looked up on the module, so the GPU switch is read at each call
        return office.read_pdf_first_glance(path) if office.gpu_reads_pdfs() else office.read_pdf(path)
    return READERS[kind](path)
