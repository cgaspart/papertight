"""OCR worker: reads the pages the CPU worker found without a text layer (scans, photos) on rented GPUs, renting
more of them as pages wait (GPU_AUTOSCALE=on) and giving each back once it is idle."""
import os
import re
import secrets
import threading
import time
import urllib.request
from collections.abc import Callable
from functools import partial

from psycopg import Connection

from classeur import search, telemetry
from classeur.db import apply_schema, connect, connect_admin, refuse_default_worker_secrets
from classeur.embed_check import MIN_COSINE, mean_cosine
from classeur.extraction import queue_extraction
from classeur.gpu import autoscale
from classeur.gpu.recipes import RECIPES
from classeur.gpu.session import Session, load_session, reader_sessions
from classeur.gpu.tunnel import close_tunnel, ensure_tunnel
from classeur.http import open_url
from classeur.ocr.gpu_engine import PAGE_READERS, gpu_ocr
from classeur.queue import MAX_ATTEMPTS, claim, enqueue, reset_running
from classeur.readers import sniff_image_mime
from classeur.store import element_methods, file_path, get_document, insert_elements, set_document
from classeur.worker import run_job

_health: dict[str, tuple[float, bool]] = {}  # instance id → (when checked, answered)
_last_unavailable: dict[str, tuple[float, str]] = {}  # instance id → (last logged time, error text)
_UNAVAILABLE_COOLDOWN_S = 300
# Pages failed in a row by one rental's engine: it's broken even if its health URL answers. Pages are read 8 at a time
# (gpu_engine.gpu_ocr), so this is two whole failed batches; a couple of pages timing out together is not.
ENGINE_ERRORS_TO_STOP = 16
_engine_errors: dict[str, int] = {}  # instance id → pages its engine failed in a row
_engine_errors_lock = threading.Lock()  # the pages of a batch finish on several threads
# Embedded on each new GPU and on the CPU server: the GPU embeds documents only if its vectors match (same weights),
# so the CPU's question vectors still find what it made.
EMBED_CANARY = ["Summary | EBITDA", "Payroll | Time:: 54232.41 - Group Insurance",
                "INTERACTIVE BROKERS LLC, Two Pickwick Plaza, Greenwich, CT 06830"]
EMBED_ROUND_S = 30         # a GPU embeds this long at most before it looks for scans again
EMBED_RECHECK_S = 300      # an embedder that failed is tried again this much later
GPU_EMBED_TIMEOUT_S = 60   # one request to a GPU's embedder: a stuck tunnel costs this, not the CPU's 300 s
GPU_EMBED_BATCH = 256      # texts a GPU takes and sends at once (a 3090 embeds ~190 passages a second)
EMBED_RENT_PAUSE_S = 3600  # after an embedder fails, no GPU is rented for vectors alone for this long
_embed_rent_paused_until = 0.0


def tunnel_url(s: Session) -> str:
    return ensure_tunnel(s, RECIPES[s.engine].port)


def gpu_healthy(s: Session) -> bool:
    """Asks the engine's health URL through the tunnel. The answer is kept 10 s: the loop asks every second."""
    if not s.engine_ready_at:  # still starting: `gpu up` sets this once the engine answers
        return False
    if _engine_errors.get(s.instance_id, 0) >= ENGINE_ERRORS_TO_STOP:
        return False  # no more scans go to it, and automatic renting returns it as silent
    now = time.monotonic()
    checked = _health.get(s.instance_id)
    if checked and now - checked[0] < 10:
        return checked[1]
    path = re.search(r"http://[^/\s]+(/\S*)", RECIPES[s.engine].health).group(1)  # /v1/models or /docs
    try:
        with open_url(tunnel_url(s) + path, timeout=5):
            answered = True
            if _last_unavailable.pop(s.instance_id, None) is not None:
                telemetry.record("ocr.recovered", engine=s.engine, instance_id=s.instance_id)
    except Exception as exc:  # tunnel down, engine gone, outbid: the scans wait
        err = f"{type(exc).__name__}: {exc}"
        prev = _last_unavailable.get(s.instance_id)
        if prev is None or prev[1] != err or now - prev[0] >= _UNAVAILABLE_COOLDOWN_S:
            telemetry.record_exception("ocr.unavailable", exc, level="warning", engine=s.engine, instance_id=s.instance_id)
            _last_unavailable[s.instance_id] = (now, err)
        answered = False
    _health[s.instance_id] = (now, answered)
    return answered


def engine_for(s: Session, *, base_url=tunnel_url) -> Callable:
    """The rented GPU's engine as an OCR function, counting its failed pages (gpu_healthy stops a broken one)."""
    read_page, longest = PAGE_READERS[s.engine]

    def counted(*args, **kwargs):  # the engine's errors only: a page that won't render is the file's fault
        try:
            elements = read_page(*args, **kwargs)
        except Exception:
            with _engine_errors_lock:
                _engine_errors[s.instance_id] = n = _engine_errors.get(s.instance_id, 0) + 1
            if n == ENGINE_ERRORS_TO_STOP:
                telemetry.record("ocr.engine_stopped", level="warning", engine=s.engine, instance_id=s.instance_id,
                                 consecutive_errors=n)
                print(f"ocr: {s.engine} on {s.instance_id} failed {n} pages in a row: no more scans go to it",
                      flush=True)
            raise
        with _engine_errors_lock:
            _engine_errors.pop(s.instance_id, None)
        return elements

    return gpu_ocr(s.engine, base_url(s), readers={s.engine: (counted, longest)})


def gpu_embedder(s: Session) -> Callable | None:
    """The rental's embedder as an embed function, once its vectors match the CPU server's for EMBED_CANARY. None
    when its image has none, or it does not answer or does not match: that GPU then only reads scans, the CPU embeds,
    and no GPU is rented for vectors alone for EMBED_RENT_PAUSE_S."""
    global _embed_rent_paused_until
    if not (port := RECIPES[s.engine].embed_port):
        return None
    try:
        url = ensure_tunnel(s, port)
        cosine = mean_cosine(search.embed(EMBED_CANARY),
                             search.embed(EMBED_CANARY, url=url, timeout=GPU_EMBED_TIMEOUT_S))
    except Exception as exc:
        telemetry.record_exception("embed.gpu_unavailable", exc, level="warning", instance_id=s.instance_id)
        cosine = None
    if cosine is None or cosine < MIN_COSINE:
        if cosine is not None:
            telemetry.record("embed.gpu_mismatch", level="error", instance_id=s.instance_id, cosine=round(cosine, 6))
        _embed_rent_paused_until = time.time() + EMBED_RENT_PAUSE_S
        return None
    telemetry.record("embed.gpu_ready", instance_id=s.instance_id, gpu=s.gpu, cosine=round(cosine, 6))
    return partial(search.embed, url=url, timeout=GPU_EMBED_TIMEOUT_S, batch_size=GPU_EMBED_BATCH)


def process_ocr_job(conn: Connection, job: dict, engine: Callable) -> None:
    try:
        _deep_read(conn, job, engine)
    except Exception as exc:
        doc = get_document(conn, job["document_id"])
        parsed = (doc or {}).get("parsed") or {}
        if doc is None:
            return  # its team was removed while the GPU read it
        if job["attempts"] < MAX_ATTEMPTS or not parsed.get("text_pages") or parsed.get("fallback_done"):
            raise
        # The GPU can't read this text PDF: the fallback worker's Docling reads it instead of failing it.
        enqueue(conn, doc["id"], "fallback")
        telemetry.record_exception("ocr.handed_to_fallback", exc, level="warning", scoped=True)


def _deep_read(conn: Connection, job: dict, engine: Callable) -> None:
    doc = get_document(conn, job["document_id"])
    data = file_path(doc["sha256"]).read_bytes()
    pages = doc["parsed"]["ocr_pages"]
    mime = "application/pdf" if doc["kind"] == "pdf" else sniff_image_mime(data[:16]) or "image/jpeg"
    set_document(conn, doc["id"], progress=None)  # a new attempt counts from page 0
    started = time.monotonic()
    # Network calls, outside the transaction. The page count is saved as pages finish, for the screen.
    elements = engine(data, mime, pages,
                      on_page=lambda done, total: set_document(conn, doc["id"], progress={"done": done, "total": total}))
    telemetry.record("ocr.read", scoped=True, pages=len(pages), seconds=round(time.monotonic() - started, 1))
    with conn.transaction():
        # Those pages had no text layer, so anything on them came from OCR: a rerun replaces it.
        conn.execute("delete from elements where document_id = %s and page = any(%s)", [doc["id"], pages])
        insert_elements(conn, doc["id"], elements, default_method="ocr")
        set_document(conn, doc["id"], method=element_methods(conn, doc["id"]) or doc["method"])
        queue_extraction(conn, doc["id"])  # the document now waits for the model


def serve(conn: Connection, name: str, s: Session, settings: autoscale.Settings, *, worked: bool = False,
          healthy=gpu_healthy, engine=None, embedder=gpu_embedder, load=load_session, now=time.time,
          sleep=time.sleep) -> str:
    """Reads scans on one GPU until it is no longer needed, and says why: "late" (a spare that came up after the
    others took the scans), "idle", "silent" (stopped answering), or "gone" (a hand rental given back by hand).
    With no scan to read it embeds what waits for vectors (search.backfill, shared with the CPU worker), which counts
    as work. A rental made by hand (auto false) is never idle: it reads until `gpu down`."""
    worker = f"ocr:{s.engine}@{s.instance_id}"
    last_work, silent_since = now(), None
    embed, embed_check_at = None, 0.0
    while True:
        if not s.auto and load(name) is None:
            return "gone"
        try:  # the engine function is made once the tunnel answers: a slow tunnel is a silent GPU, not a crash
            engine = engine or (engine_for(s) if healthy(s) else None)
        except Exception as exc:
            telemetry.record_exception("ocr.unavailable", exc, level="warning", engine=s.engine,
                                       instance_id=s.instance_id)
        if engine is None or not healthy(s):
            silent_since = silent_since or now()
            if now() - silent_since >= autoscale.SILENT_FOR_S:
                return "silent"
            sleep(1)
            continue
        silent_since = None
        job = claim(conn, "ocr", worker)
        if job is not None:
            run_job(conn, job, "ocr", lambda c, j: process_ocr_job(c, j, engine), worker)
            last_work, worked = now(), True
            continue
        # One embedding round at a time, so a scan that comes in waits EMBED_ROUND_S at most.
        if embed is None and now() >= embed_check_at:
            embed, embed_check_at = embedder(s), now() + EMBED_RECHECK_S
        if embed is not None:
            try:
                if search.backfill_teams(conn, embed_fn=embed, until=time.monotonic() + EMBED_ROUND_S,
                                         batch=GPU_EMBED_BATCH, request_chars=GPU_EMBED_BATCH * search.EMBED_CHARS):
                    last_work, worked = now(), True
                    continue
            except Exception as exc:  # the embedder or its tunnel failed: this GPU goes on reading, the CPU embeds
                telemetry.record_exception("embed.gpu_error", exc, level="warning", instance_id=s.instance_id)
                embed = None
        # A spare that came up after the others took every scan goes back at once. A scan waiting out its retry
        # delay is not taken yet, so while one waits, this GPU stays for its idle minutes.
        if s.auto and not worked and not conn.execute("select queued from ocr_queue()").fetchone()["queued"]:
            return "late"
        if s.auto and now() - last_work >= settings.idle_minutes * 60:
            return "idle"
        sleep(1)


def plan(sessions: dict[str, Session], threads: set[str],
         queue: dict | None, *, max_gpus: int | None = None) -> tuple[list[str], list[str], int]:
    """One look at the fleet: the ready GPUs no thread reads on yet (a worker restart left them), the half-started
    rentals nobody waits for any more (a restart, or a thread that died, cut their `gpu up` short), and how many to
    rent. `threads`: the names that have a thread, renting, reading or returning. `queue`: ocr_queue()'s row, None
    while no rental may start."""
    adopt = [name for name, s in sessions.items() if name not in threads and s.engine_ready_at]
    orphans = [name for name, s in sessions.items() if name not in threads and s.auto and not s.engine_ready_at]
    ready = sum(1 for name in [*threads, *adopt] if (s := sessions.get(name)) and s.engine_ready_at)
    starting = len(threads) + len(adopt) - ready
    return adopt, orphans, autoscale.wanted(**queue, ready=ready, starting=starting, max_gpus=max_gpus) if queue else 0


def fleet(settings: autoscale.Settings):
    """The real renting and returning, for `run`: rent(name) and give_back(name, why)."""
    from classeur.gpu.__main__ import (avoid, cmd_down, cmd_up, create, destroy, find_offers, wait_health,
                                       wait_running, wait_ssh)

    recipe = RECIPES[settings.engine]
    scan = autoscale.capped_scan(autoscale.scan_types(lambda gpu: find_offers(gpu, settings.tier, recipe)),
                                 settings.max_price)

    def rent(name: str) -> Session:
        return cmd_up(settings.engine, ",".join(settings.gpus), tier=settings.tier, auto=True, scan=scan,
                      create=create, destroy=destroy, on_avoid=avoid, wait_running=wait_running, wait_ssh=wait_ssh,
                      wait_health=wait_health, name=name)

    def give_back(name: str, why: str) -> None:
        s = load_session(name)
        cmd_down(destroy=destroy, name=name)
        if s is not None:
            close_tunnel(s)
            _health.pop(s.instance_id, None)
            _last_unavailable.pop(s.instance_id, None)
            with _engine_errors_lock:
                _engine_errors.pop(s.instance_id, None)
            hours = max(0.0, (time.time() - s.created_at) / 3600) if s.created_at else 0.0
            telemetry.record("gpu.returned", provider=s.provider, gpu=s.gpu, engine=s.engine, why=why,
                             instance_id=s.instance_id, price_per_hr=s.price_per_hr, hours=round(hours, 4),
                             cost=round(hours * s.price_per_hr, 4) if s.created_at else None)

    return rent, give_back


def returned(give_back, name: str, why: str, *, sleep=time.sleep) -> None:
    """Gives the GPU back, trying again every minute while Vast refuses: a rental left behind costs money."""
    while True:
        try:
            return give_back(name, why)
        except Exception as exc:
            telemetry.record_exception("ocr.return_error", exc, level="error", name=name, why=why)
            print(f"ocr: returning {name} failed ({type(exc).__name__}); trying again in a minute", flush=True)
            sleep(60)


def slot(name: str, settings: autoscale.Settings, state: dict, rent, give_back, *, adopt: bool,
         warm: bool = False) -> None:
    """One GPU's thread: rents it (or takes over one a restart left ready), reads on it, returns it. A warm GPU,
    rented for a new team before any scan, is never "late": it waits its idle minutes for the first upload."""
    s = load_session(name) if adopt else None
    if adopt and s is None:
        return  # given back by hand meanwhile
    try:
        if s is None:
            try:
                s = rent(name)
            except (Exception, SystemExit) as exc:  # `gpu up` reports "no offer" with SystemExit
                telemetry.record_exception("ocr.rental_error", exc, level="warning", engine=settings.engine)
                print(f"ocr: renting {name} failed ({type(exc).__name__}); the next try starts in {autoscale.RETRY_AFTER_S} s",
                      flush=True)
                state["retry_at"] = time.time() + autoscale.RETRY_AFTER_S
                returned(give_back, name, "failed")  # `gpu up` saves the rental before waiting, so a half-made one is destroyed
                return
            telemetry.record("ocr.autoscale", outcome="up", engine=s.engine, instance_id=s.instance_id, gpu=s.gpu)
        # ponytail: one database connection per GPU; Postgres allows 100, so ~80 GPUs (12,000 pages waiting) at once.
        with connect(application_name=f"ocr-{name or 'main'}") as conn:
            why = serve(conn, name, s, settings, worked=adopt or warm)
        print(f"ocr: {name or 'gpu.json'} on {s.instance_id} done ({why})", flush=True)
        if s.auto:
            returned(give_back, name, why)
    except Exception as exc:  # the database went away, say: the GPU goes back, and renting pauses a minute
        state["retry_at"] = time.time() + autoscale.RETRY_AFTER_S
        telemetry.record_exception("worker.crashed", exc, stage="ocr", worker=f"ocr-{name}")
        if s is not None and s.auto:
            returned(give_back, name, "crashed")


def run(settings: autoscale.Settings, *, sleep=time.sleep) -> None:
    refuse_default_worker_secrets()
    rent, give_back = fleet(settings)
    if os.environ.get("DATABASE_ADMIN_URL"):
        with connect_admin() as admin:
            apply_schema(admin)
    with connect(application_name="ocr") as conn:
        recovered = reset_running(conn, "ocr")
        telemetry.record("worker.started", level="warning" if recovered else "info", worker="ocr", stage="ocr",
                         interrupted_jobs=recovered)
        print(f"ocr: {recovered} interrupted ocr job(s) requeued or failed", flush=True)
        if settings.enabled:
            print(f"ocr: renting {', '.join(settings.gpus)} ({settings.tier}, at most ${settings.max_price}/h, "
                  f"max {settings.max_gpus}), one per {autoscale.PAGES_PER_GPU} pages waiting, each returned after "
                  f"{settings.idle_minutes:g} idle minutes", flush=True)
        threads: dict[str, threading.Thread] = {}
        state = {"retry_at": 0.0}
        while True:
            threads = {name: t for name, t in threads.items() if t.is_alive()}
            renting = settings.enabled and time.time() >= state["retry_at"]
            # warm: an activated team signed up within the idle minutes, so one GPU is ready for its first upload
            queue = conn.execute(
                "select queued, running, pages, exists (select 1 from teams t join users u on u.team_id = t.id "
                "where t.created_at > now() - make_interval(secs => %s) "
                "and (u.password_hash is not null or u.google_sub is not null)) as warm from ocr_queue()",
                [settings.idle_minutes * 60]).fetchone() if renting else None
            if queue is not None:  # a big backlog of passages and no scans: a GPU is rented to embed them
                queue["embed_waiting"] = bool(RECIPES[settings.engine].embed_port) \
                    and time.time() >= _embed_rent_paused_until \
                    and conn.execute("select embed_waiting(%s) as w", [autoscale.EMBED_BACKLOG_FOR_GPU]).fetchone()["w"]
            adopt, orphans, more = plan(reader_sessions(), set(threads), queue, max_gpus=settings.max_gpus)
            started = {name: threading.Thread(target=returned, args=(give_back, name, "unfinished"))
                       for name in orphans}
            for name in [*adopt, *(f"auto-{secrets.token_hex(3)}" for _ in range(more))]:
                started[name] = threading.Thread(target=slot, args=(name, settings, state, rent, give_back),
                                                 kwargs={"adopt": name in adopt,
                                                         "warm": bool(queue and queue["warm"] and not queue["queued"])})
            for name, t in started.items():
                t.name, t.daemon = f"ocr-{name}", True
                t.start()
            threads.update(started)
            if more and not queue["queued"] and queue["warm"]:
                print("ocr: a team signed up; renting a GPU before its first scan", flush=True)
            elif more and not queue["queued"]:
                print(f"ocr: {autoscale.EMBED_BACKLOG_FOR_GPU}+ passages wait for vectors; renting a GPU to embed them",
                      flush=True)
            elif more:
                print(f"ocr: {queue['queued']} scans ({queue['pages']} pages with those being read) wait; renting "
                      f"{more} more GPU(s), {len(threads)} in all", flush=True)
            sleep(2)


if __name__ == "__main__":
    try:
        run(autoscale.settings_from_env())
    except Exception as exc:
        telemetry.record_exception("worker.crashed", exc, stage="ocr", worker="ocr")
        raise
