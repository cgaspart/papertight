"""Reads scanned pages with the OCR engine running on the rented GPU."""
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from functools import partial

from classeur.gpu.recipes import LIGHTON_MODELS
from classeur.ocr import lightonocr, olmocr, paddleocr_vl
from classeur.ocr.pages import render_pages
from classeur.readers import Element

PAGE_READERS = {
    "olmocr": (olmocr.olmocr_page, olmocr.LONGEST),
    "paddleocr-vl": (paddleocr_vl.paddleocr_vl_page, paddleocr_vl.LONGEST),
    **{engine: (partial(lightonocr.lightonocr_page, model=model, method=f"ocr:{engine}"), lightonocr.LONGEST)
       for engine, model in LIGHTON_MODELS.items()},
}


def gpu_ocr(engine: str, base_url: str, readers=PAGE_READERS, workers: int = 8) -> Callable[..., list[Element]]:
    """The worker's OCR function: renders the requested pages and reads them with `engine` at `base_url`, `workers`
    pages in flight. `on_page(done, total)` is called on the caller's thread after each page, in page order."""
    read_page, longest = readers[engine]

    def ocr(data: bytes, mime: str, pages: list[int],
            on_page: Callable[[int, int], None] | None = None) -> list[Element]:
        elements, done = [], 0
        with ThreadPoolExecutor(workers) as pool:
            # A batch at a time: rendering a long scan up front would hold every page image in memory, and pdfium
            # is not thread-safe, so only the engine calls run in the pool.
            for start in range(0, len(pages), workers):
                batch = render_pages(data, mime, pages[start:start + workers], longest)
                futures = [pool.submit(read_page, png, page, base_url) for page, png in batch]
                wait(futures)  # every page of the batch finishes, so a broken engine's errors are all counted
                for future in futures:
                    elements += future.result()  # the first failed page's error, in page order
                    done += 1
                    if on_page:
                        on_page(done, len(pages))
        return elements

    return ocr
