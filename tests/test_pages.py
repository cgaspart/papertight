import io

import pytest
from PIL import Image

from classeur.http import request_json
from classeur.ocr.pages import render_pages, rotate_png
from tests.helpers import make_pdf, png_of, serve


def test_request_json_raises_readable_http_errors():
    with serve(429, b'{"message": "rate limited"}') as url:
        with pytest.raises(RuntimeError, match='HTTP 429: {"message": "rate limited"}'):
            request_json("POST", url, {"a": 1})


def test_render_pdf_page_to_the_requested_size():
    [(page, png)] = render_pages(make_pdf(["A", "B"]), "application/pdf", [2], longest=1288)
    img = Image.open(io.BytesIO(png))
    assert page == 2 and max(img.size) == 1288 and img.size[1] > img.size[0]  # A4 portrait


def test_render_photo_is_turned_upright():
    img = Image.new("RGB", (300, 100), "white")
    exif = img.getexif()
    exif[0x0112] = 6  # stored sideways, displayed rotated 90° clockwise
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)
    [(page, png)] = render_pages(buf.getvalue(), "image/jpeg", [1], longest=600)
    assert page == 1 and Image.open(io.BytesIO(png)).size == (200, 600)


def test_rotate_png():
    assert Image.open(io.BytesIO(rotate_png(png_of(Image.new("RGB", (40, 10))), 90))).size == (10, 40)
