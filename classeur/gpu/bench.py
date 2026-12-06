"""Speed benchmark: times the rented GPU's engine on generated scans, on the GPU itself, and records it in ocr_runs."""
import json
import tempfile
import time
from collections import defaultdict
from pathlib import Path

import pypdfium2 as pdfium

from psycopg import Connection
from psycopg.types.json import Jsonb

from classeur.gpu.recipes import LIGHTON_MODELS, RECIPES
from classeur.gpu.samples import make_samples
from classeur.gpu.scoring import number_recall, score
from classeur.gpu.session import Session
from classeur.gpu.tunnel import ensure_tunnel, scp_from, scp_to, ssh_run
from classeur.ocr import lightonocr, olmocr, paddleocr_vl
from classeur.ocr.gpu_engine import PAGE_READERS, gpu_ocr
from classeur.ocr.pages import render_pages
from classeur.readers import sniff_image_mime
from classeur.store import data_dir, file_path, get_document

RUNNER = Path(__file__).with_name("bench_runner.py")
BURST_PAGES, BURST_IDLE_S = 20, 600  # a small batch of scans, then the idle minutes before automatic renting returns the GPU


def pages_per_min(pages: int, seconds: float) -> float:
    return pages / seconds * 60


def cost_per_1000(price_per_hr: float, pages: int, seconds: float) -> float:
    return price_per_hr / (pages / seconds * 3600) * 1000


def cost_per_burst(price_per_hr: float, pages: int, seconds: float, cold_start_s: float | None) -> float | None:
    """What one small batch costs with automatic renting: startup, 20 pages, then 10 idle minutes."""
    if cold_start_s is None:
        return None
    return price_per_hr * (cold_start_s + BURST_PAGES * seconds / pages + BURST_IDLE_S) / 3600


def body_for(engine: str, sample_png: bytes) -> dict:
    """The engine's own request, with the page at the size that engine reads."""
    [(_, png)] = render_pages(sample_png, "image/png", [1], PAGE_READERS[engine][1])
    if engine == "olmocr":
        return olmocr.request_body(png)
    if engine == "paddleocr-vl":
        return paddleocr_vl.request_body(png)
    return lightonocr.request_body(png, LIGHTON_MODELS[engine])


def record_run(conn: Connection, *, engine: str, gpu: str, provider: str, price_per_hr: float, pages: int,
               seconds: float, cold_start_s: float | None, vram_gb: float | None, accuracy: dict | None = None) -> int:
    return conn.execute(
        """insert into ocr_runs (engine, gpu, provider, price_per_hr, pages, seconds, cold_start_s, vram_gb, accuracy)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning id""",
        [engine, gpu, provider, price_per_hr, pages, seconds, cold_start_s, vram_gb,
         Jsonb(accuracy) if accuracy is not None else None],
    ).fetchone()["id"]


def report_rows(conn: Connection) -> list[dict]:
    rows = conn.execute("select * from ocr_runs order by ran_at desc, id desc").fetchall()
    out = []
    for r in rows:
        price = float(r["price_per_hr"]) if r["price_per_hr"] is not None else None
        timed = r["seconds"] > 0
        costs = {"pages_per_min": pages_per_min(r["pages"], r["seconds"]) if timed else None,
                 "cost_per_1000": None, "cost_per_burst": None}
        if price is not None and timed:
            costs.update(cost_per_1000=cost_per_1000(price, r["pages"], r["seconds"]),
                         cost_per_burst=cost_per_burst(price, r["pages"], r["seconds"], r["cold_start_s"]))
        out.append({**r, "price_per_hr": price, **costs})
    return out


def report_table(rows: list[dict]) -> str:
    def num(value, fmt):
        return format(value, fmt) if value is not None else "-"

    lines = [f"{'engine':18} {'gpu':10} {'provider':8} {'$/h':>6} {'pages/min':>9} {'$/1k pages':>10} "
             f"{'$/burst':>8} {'startup':>8} {'GPU GB':>6}  accuracy"]
    for r in rows:
        startup = f"{r['cold_start_s'] / 60:.1f} min" if r["cold_start_s"] is not None else "-"
        accuracy = " · ".join(f"{k} {v:.2f}" for k, v in (r["accuracy"] or {}).items())
        lines.append(f"{r['engine']:18} {r['gpu'] or '-':10} {r['provider'] or '-':8} {num(r['price_per_hr'], '6.3f')} "
                     f"{num(r['pages_per_min'], '9.1f')} {num(r['cost_per_1000'], '10.3f')} "
                     f"{num(r['cost_per_burst'], '8.3f')} {startup:>8} {num(r['vram_gb'], '6.1f')}  {accuracy}")
    return "\n".join(lines)


def run_bench(conn: Connection, s: Session, *, pages: int = 60, concurrency: int = 8, warmup: int = 4,
              ssh=ssh_run, scp=scp_to, fetch=scp_from) -> dict:
    recipe = RECIPES[s.engine]
    with tempfile.TemporaryDirectory() as tmp:
        bodies = []
        for name, png in make_samples(pages + warmup):
            path = Path(tmp, name.replace(".png", ".json"))
            path.write_text(json.dumps(body_for(s.engine, png)))
            bodies.append(path)
        print(f"Uploading {len(bodies)} generated pages to {s.ssh_host}…", flush=True)
        ssh(s, "rm -rf /root/bench && mkdir -p /root/bench", 60)
        scp(s, [*bodies, RUNNER], "/root/bench/")
        command = (f"python3 /root/bench/bench_runner.py --url http://127.0.0.1:{recipe.port}{recipe.path} "
                   f"--dir /root/bench --concurrency {concurrency} --warmup {warmup} --out /root/bench-result.json")
        print(f"Timing {pages} pages ({warmup} warm-up first), {concurrency} at a time, on the GPU…", flush=True)
        ran = ssh(s, command, 2 * 3600)
        if ran.returncode != 0:
            raise RuntimeError(f"bench_runner failed: {ran.stderr.strip()[-300:]}")
        local = Path(tmp, "result.json")
        fetch(s, "/root/bench-result.json", local)
        result = json.loads(local.read_text())
    vram_mib = float(ssh(s, "nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits", 60).stdout.split()[0])
    if result["failures"] / result["pages"] > 0.1:
        raise RuntimeError(f"benchmark failed: {result['failures']} of {result['pages']} requests failed")
    cold_start = s.engine_ready_at - s.created_at if s.engine_ready_at and s.created_at is not None else None
    run_id = record_run(conn, engine=s.engine, gpu=s.gpu, provider=s.provider, price_per_hr=s.price_per_hr,
                        pages=result["pages"], seconds=result["seconds"], cold_start_s=cold_start,
                        vram_gb=round(vram_mib / 1024, 1))
    return next(r for r in report_rows(conn) if r["id"] == run_id)


def _stored(conn: Connection, document_id: int) -> tuple[bytes, str]:
    data = file_path(get_document(conn, document_id)["sha256"]).read_bytes()
    return data, "application/pdf" if data.startswith(b"%PDF") else sniff_image_mime(data[:16]) or "image/jpeg"


def _text_layer(pdf_bytes: bytes) -> dict[int, str]:
    """The PDF's own text per 1-based page: the answer key for a digital PDF."""
    pdf = pdfium.PdfDocument(pdf_bytes)
    try:
        pages = {n + 1: pdf[n].get_textpage().get_text_range() for n in range(len(pdf))}
    finally:
        pdf.close()
    return {page: text for page, text in pages.items() if text.strip()}


def run_accuracy(conn: Connection, s: Session, answers: list[dict], *, ocr=None) -> dict:
    """OCRs each answer's page from the stored file and scores it. The engine only ever gets page images, so a
    digital PDF's text layer can't help it: that's what makes the text layer a fair answer key."""
    ocr = ocr or gpu_ocr(s.engine, ensure_tunnel(s, RECIPES[s.engine].port))
    started, pages_read = time.monotonic(), 0
    texts: dict[tuple[int, int], str] = defaultdict(str)
    wanted: dict[int, set[int]] = defaultdict(set)
    for answer in answers:
        if "fields" in answer:
            wanted[answer["document_id"]].add(answer["page"])
    for document_id, pages in wanted.items():
        data, mime = _stored(conn, document_id)
        for element in ocr(data, mime, sorted(pages)):
            texts[(document_id, element.page)] += "\n" + element.text
        pages_read += len(pages)
    found = expected = 0
    for answer in answers:
        if answer.get("check") != "text_layer":
            continue
        data, mime = _stored(conn, answer["document_id"])
        layer, read = _text_layer(data), defaultdict(str)
        for element in ocr(data, mime, sorted(layer)):
            read[element.page] += "\n" + element.text
        for page, text in layer.items():
            hits, total = number_recall(text, read[page])
            found, expected = found + hits, expected + total
            texts[(answer["document_id"], page)] = read[page]
        pages_read += len(layer)
    accuracy = score([a for a in answers if "fields" in a], texts)
    # What the engine read, kept to compare engines by eye (e.g. Thai, which no text layer can score).
    dump = data_dir() / "bench" / "ocr" / f"{s.engine}-{s.gpu}.json"
    dump.parent.mkdir(parents=True, exist_ok=True)
    dump.write_text(json.dumps({f"{doc}:{page}": text for (doc, page), text in sorted(texts.items())}, ensure_ascii=False,
                               indent=1))
    if expected:
        accuracy["number_recall"] = found / expected
    run_id = record_run(conn, engine=s.engine, gpu=s.gpu, provider=s.provider, price_per_hr=s.price_per_hr,
                        pages=pages_read, seconds=time.monotonic() - started, cold_start_s=None, vram_gb=None,
                        accuracy=accuracy)
    return next(r for r in report_rows(conn) if r["id"] == run_id)
