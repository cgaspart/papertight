"""Pages as PNGs for the GPU engines."""
import io
import threading

import pypdfium2 as pdfium
from PIL import Image, ImageOps

# Cap image pixel count (~40 MP) before exif_transpose/resizing to prevent decompression OOM bombs.
Image.MAX_IMAGE_PIXELS = 40_000_000

# pdfium is not thread-safe, and each rented GPU's reader renders its own pages: only pdfium's part (~10–25 ms a page)
# waits here, the resizing and PNG making (~80–200 ms) run side by side. ponytail: ~50 GPUs' worth of pages a second;
# render in a process pool beyond that.
_pdfium = threading.Lock()


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _fit(img: Image.Image, longest: int) -> Image.Image:
    scale = longest / max(img.size)
    return img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                      Image.Resampling.LANCZOS)


def render_pages(data: bytes, mime: str, pages: list[int], longest: int) -> list[tuple[int, bytes]]:
    """One (page, png) per requested 1-based page, longest side exactly `longest` px."""
    if mime != "application/pdf":
        # Phones store photos sideways and record the turn in EXIF.
        return [(1, _png(_fit(ImageOps.exif_transpose(Image.open(io.BytesIO(data))), longest)))]
    images = []
    with _pdfium:
        pdf = pdfium.PdfDocument(data)
        try:
            for n in pages:
                page = pdf[n - 1]
                images.append((n, page.render(scale=longest / max(page.get_size())).to_pil().copy()))
        finally:
            pdf.close()
    return [(n, _png(_fit(img, longest))) for n, img in images]  # rendering can land a pixel off


def rotate_png(png: bytes, degrees: int) -> bytes:
    """Turns the image counter-clockwise by 90, 180 or 270 degrees."""
    return _png(Image.open(io.BytesIO(png)).rotate(degrees, expand=True))
