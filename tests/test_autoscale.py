import contextlib
import dataclasses
import time
from types import SimpleNamespace

import pytest

from classeur import ocr_worker
from classeur.gpu.autoscale import Settings, capped_scan, scan_types, settings_from_env, wanted
from classeur.gpu.session import Session, clear_session, save_session
from classeur.ocr_worker import plan, serve, slot
from classeur.readers import Element
from classeur.store import add_file
from tests.helpers import process_all

ON = Settings(enabled=True, engine="olmocr", gpus=("L4", "RTX 3090", "RTX 4090"), tier="on-demand", max_price=0.6,
              idle_minutes=10)


def auto_session(**kw):
    return Session(**{"provider": "vast", "engine": "olmocr", "ssh_user": "root", "ssh_host": "h", "ssh_port": 22,
                      "gpu": "RTX-4090", "price_per_hr": 0.35, "instance_id": "1", "created_at": 0.0, "auto": True,
                      **kw})


def scan_waiting(conn):
    add_file(conn, b"\x89PNG\r\n\x1a\n", "receipt.png")
    process_all(conn)  # the CPU worker queues its OCR job


def never(*a, **kw):
    pytest.fail("should not be called")


class Clock:
    """now() and sleep() for a loop that waits: sleeping moves the time on."""
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def read(data, mime, pages, on_page=None):  # a GPU's engine: every page reads as one line
    return [Element(kind="paragraph", text="Total 12,00 EUR", page=p, method="ocr:olmocr") for p in pages]


# How many GPUs to rent.

def test_nothing_waits_nothing_is_rented():
    assert wanted(queued=0, running=3, pages=900, ready=3, starting=0) == 0


def test_the_first_scan_rents_two_and_the_first_host_up_wins():
    assert wanted(queued=1, running=0, pages=1, ready=0, starting=0) == 2
    assert wanted(queued=1, running=0, pages=1, ready=0, starting=2) == 0


def test_one_gpu_per_150_pages_waiting():
    assert wanted(queued=1000, running=0, pages=3000, ready=0, starting=0) == 21  # 20, and the spare
    assert wanted(queued=979, running=21, pages=2937, ready=21, starting=0) == 0   # 20 needed, 21 read


def test_never_more_gpus_than_scans():
    # One long scan is read by one GPU: more would come up with nothing to read.
    assert wanted(queued=0, running=1, pages=400, ready=1, starting=0) == 0
    assert wanted(queued=1, running=1, pages=405, ready=1, starting=0) == 1


def test_a_big_backlog_of_passages_rents_one_gpu_to_embed_them():
    assert wanted(queued=0, running=0, pages=0, ready=0, starting=0, embed_waiting=True) == 1
    assert wanted(queued=0, running=0, pages=0, ready=0, starting=1, embed_waiting=True) == 0  # one is coming
    assert wanted(queued=0, running=1, pages=4, ready=1, starting=0, embed_waiting=True) == 0  # one is up: it embeds
    assert wanted(queued=1, running=0, pages=1, ready=0, starting=0, embed_waiting=True) == 2  # scans rule as before


def test_a_new_team_gets_one_warm_gpu_before_its_first_scan():
    assert wanted(queued=0, running=0, pages=0, ready=0, starting=0, warm=True) == 1
    assert wanted(queued=0, running=0, pages=0, ready=0, starting=1, warm=True) == 0  # one is already coming
    assert wanted(queued=0, running=0, pages=0, ready=1, starting=0, warm=True) == 0


def test_the_fleet_takes_over_ready_gpus_a_restart_left():
    sessions = {"auto-a": auto_session(engine_ready_at=60.0), "auto-b": auto_session(instance_id="2"),
                "": auto_session(instance_id="3", engine_ready_at=60.0, auto=False)}
    adopt, orphans, more = plan(sessions, {"auto-b"}, {"queued": 1, "running": 0, "pages": 1})
    assert adopt == ["auto-a", ""] and orphans == [] and more == 0  # two ready, one starting: none more


def test_a_half_started_rental_nobody_waits_for_is_returned():
    # A restart, or a thread that died, cut its `gpu up` short. A rental by hand that is starting is left alone.
    sessions = {"auto-a": auto_session(), "auto-b": auto_session(instance_id="2"),
                "": auto_session(instance_id="3", auto=False)}
    assert plan(sessions, {"auto-b"}, None) == ([], ["auto-a"], 0)


def test_no_rental_starts_while_renting_waits():
    assert plan({}, set(), None) == ([], [], 0)


# One GPU's reader.

def test_a_gpu_reads_the_waiting_scans_then_goes_back_when_idle(conn, data_dir):
    scan_waiting(conn)
    clock = Clock()
    why = serve(conn, "auto-a", auto_session(engine_ready_at=1.0), dataclasses.replace(ON, idle_minutes=0.1),
                healthy=lambda s: True, engine=read, now=clock.now, sleep=clock.sleep)
    assert why == "idle" and clock.t >= 6
    assert conn.execute("select status from documents").fetchone()["status"] == "extracting"


def test_a_spare_that_comes_up_after_the_scans_were_taken_goes_back_at_once(conn, data_dir):
    clock = Clock()
    assert serve(conn, "auto-a", auto_session(engine_ready_at=1.0), ON, healthy=lambda s: True, engine=never,
                 now=clock.now, sleep=clock.sleep) == "late"
    assert clock.t == 0


def test_a_warm_gpu_waits_its_idle_minutes_for_the_first_upload(data_dir, monkeypatch):
    seen = {}
    monkeypatch.setattr(ocr_worker, "serve", lambda conn, name, s, settings, worked: seen.setdefault("worked", worked)
                        and "idle")
    slot("auto-a", ON, {}, lambda name: auto_session(engine_ready_at=1.0), lambda name, why: None, adopt=False,
         warm=True)
    assert seen["worked"] is True  # so serve() never returns it as "late"


def test_a_gpu_taken_over_after_a_restart_waits_its_idle_minutes(conn, data_dir):
    clock = Clock()
    assert serve(conn, "auto-a", auto_session(engine_ready_at=1.0), ON, worked=True, healthy=lambda s: True,
                 engine=never, now=clock.now, sleep=clock.sleep) == "idle"
    assert clock.t >= 600


def test_a_spare_stays_while_a_scan_waits_out_its_retry_delay(conn, admin, data_dir, monkeypatch):
    scan_waiting(conn)
    monkeypatch.setattr("classeur.queue.RETRY_DELAY_S", 3600)
    admin.execute("update jobs set attempts = 1, updated_at = now() where stage = 'ocr'")  # failed once just now
    clock = Clock()
    assert serve(conn, "auto-a", auto_session(engine_ready_at=1.0), ON, healthy=lambda s: True, engine=never,
                 now=clock.now, sleep=clock.sleep) == "idle"


def _waiting_passages(conn, n=3):
    doc = conn.execute("insert into documents (sha256, filename) values ('d', 'deck.pdf') returning id").fetchone()["id"]
    for i in range(n):
        conn.execute("insert into elements (document_id, kind, text) values (%s, 'paragraph', %s)", [doc, f"page {i}"])


def test_with_no_scans_a_gpu_embeds_what_waits_and_that_counts_as_work(conn, data_dir):
    _waiting_passages(conn)
    sent, clock = [], Clock()
    gpu = lambda texts: sent.extend(texts) or [[0.1] * 1024 for _ in texts]  # noqa: E731
    why = serve(conn, "auto-a", auto_session(engine_ready_at=1.0), dataclasses.replace(ON, idle_minutes=0.1),
                healthy=lambda s: True, engine=never, embedder=lambda s: gpu, now=clock.now, sleep=clock.sleep)
    assert why == "idle" and sent == ["page 0", "page 1", "page 2"]  # embedded, so not a "late" spare, in one request
    assert conn.execute("select count(*) as n from elements where embedding is null").fetchone()["n"] == 0


def test_a_failing_gpu_embedder_leaves_the_gpu_reading_and_the_vectors_to_the_cpu(conn, data_dir):
    _waiting_passages(conn)
    clock = Clock()

    def broken(texts):
        raise ConnectionError("tunnel closed")
    assert serve(conn, "auto-a", auto_session(engine_ready_at=1.0), ON, healthy=lambda s: True, engine=never,
                 embedder=lambda s: broken, now=clock.now, sleep=clock.sleep) == "late"
    assert conn.execute("select count(*) as n from elements where embedding is null").fetchone()["n"] == 3


def test_a_gpu_embeds_only_once_its_vectors_match_the_cpu_servers(monkeypatch):
    from classeur import search
    s = auto_session(engine="paddleocr-vl", engine_ready_at=1.0)
    monkeypatch.setattr(ocr_worker, "ensure_tunnel", lambda s, port: f"http://127.0.0.1:1{port}")
    monkeypatch.setattr(ocr_worker, "_embed_rent_paused_until", 0.0)
    gpu_vectors = {"http://127.0.0.1:18081": [1.0, 0.0]}
    monkeypatch.setattr(search, "embed_server",
                        lambda url, texts, **kw: [gpu_vectors.get(url, [1.0, 0.0]) for _ in texts])
    embed = ocr_worker.gpu_embedder(s)
    assert embed.keywords == {"url": "http://127.0.0.1:18081", "timeout": ocr_worker.GPU_EMBED_TIMEOUT_S,
                              "batch_size": ocr_worker.GPU_EMBED_BATCH}
    assert ocr_worker._embed_rent_paused_until == 0.0
    gpu_vectors["http://127.0.0.1:18081"] = [0.0, 1.0]  # other weights: its vectors would not match questions
    assert ocr_worker.gpu_embedder(s) is None and ocr_worker._embed_rent_paused_until > time.time()
    assert ocr_worker.gpu_embedder(auto_session(engine="olmocr")) is None  # an image without an embedder


def test_a_tunnel_that_does_not_open_is_a_silent_gpu_not_a_crash(conn, data_dir, monkeypatch):
    def no_tunnel(s):
        raise RuntimeError("SSH tunnel to h failed")
    monkeypatch.setattr(ocr_worker, "engine_for", no_tunnel)
    scan_waiting(conn)
    clock = Clock()
    assert serve(conn, "auto-a", auto_session(engine_ready_at=1.0), ON, healthy=lambda s: True,
                 now=clock.now, sleep=clock.sleep) == "silent"


def test_a_gpu_that_stops_answering_is_returned(conn, data_dir):
    scan_waiting(conn)
    clock = Clock()
    assert serve(conn, "auto-a", auto_session(engine_ready_at=1.0), ON, healthy=lambda s: False, engine=never,
                 now=clock.now, sleep=clock.sleep) == "silent"
    assert clock.t >= 600
    assert conn.execute("select status from jobs where stage = 'ocr'").fetchone()["status"] == "queued"


def test_a_hand_rented_gpu_reads_until_it_is_given_back_by_hand(conn, data_dir):
    s = auto_session(engine_ready_at=1.0, auto=False)
    save_session(s, "")
    clock = Clock()

    def sleep(seconds):
        clock.sleep(seconds)
        if clock.t > 3600:
            clear_session("")
    assert serve(conn, "", s, ON, healthy=lambda s: True, engine=never, now=clock.now, sleep=sleep) == "gone"


# Renting and returning.

def test_a_failed_rental_is_returned_and_the_next_waits_a_minute(data_dir):
    state, returned = {"retry_at": 0.0}, []

    def rent(name):
        raise SystemExit("No on-demand offer available right now")  # how `gpu up` says it
    slot("auto-a", ON, state, rent, lambda name, why: returned.append((name, why)), adopt=False)
    assert returned == [("auto-a", "failed")] and state["retry_at"] > time.time() + 50


def test_a_rented_gpu_reads_then_is_returned(data_dir, monkeypatch):
    returned = []
    monkeypatch.setattr(ocr_worker, "connect", lambda **kw: contextlib.nullcontext())
    monkeypatch.setattr(ocr_worker, "serve", lambda conn, name, s, settings, worked: "idle")
    slot("auto-a", ON, {}, lambda name: auto_session(engine_ready_at=1.0),
         lambda name, why: returned.append((name, why)), adopt=False)
    assert returned == [("auto-a", "idle")]


def test_a_hand_rented_gpu_is_never_returned(data_dir, monkeypatch):
    save_session(auto_session(engine_ready_at=1.0, auto=False), "")
    monkeypatch.setattr(ocr_worker, "connect", lambda **kw: contextlib.nullcontext())
    monkeypatch.setattr(ocr_worker, "serve", lambda conn, name, s, settings, worked: "gone")
    slot("", ON, {}, never, never, adopt=True)


def test_a_gpu_given_back_before_its_thread_starts_is_left_alone(data_dir):
    slot("auto-a", ON, {}, never, never, adopt=True)


def test_offers_above_the_price_cap_are_never_rented():
    cheap, dear = SimpleNamespace(price_per_gpu_hr=0.5), SimpleNamespace(price_per_gpu_hr=0.9)
    assert capped_scan(lambda gpu: [dear, cheap], 0.6)("RTX 4090") == [cheap]


def test_every_gpu_type_is_searched():
    l4, rtx = SimpleNamespace(gpu="L4"), SimpleNamespace(gpu="RTX-3090")
    assert scan_types(lambda gpu: {"L4": [l4], "RTX 3090": [rtx]}[gpu])("L4, RTX 3090") == [l4, rtx]


def test_autoscale_needs_a_price_cap(monkeypatch):
    monkeypatch.setenv("GPU_AUTOSCALE", "on")
    monkeypatch.delenv("GPU_MAX_PRICE", raising=False)
    with pytest.raises(SystemExit, match="GPU_MAX_PRICE"):
        settings_from_env()


def test_automatic_renting_uses_paddleocr_vl_on_an_rtx_3090_by_default():
    # Your pick after the Task 10 benchmark (2026-11-22): the most accurate on your documents, cheapest on a 3090.
    settings = settings_from_env({})
    assert (settings.engine, settings.gpus) == ("paddleocr-vl", ("RTX 3090",))


def test_a_refused_return_is_tried_again_until_vast_takes_it(data_dir):
    tries, waits = [], []

    def give_back(name, why):
        tries.append(why)
        if len(tries) < 3:
            raise RuntimeError("HTTP 502 from Vast")
    ocr_worker.returned(give_back, "auto-a", "idle", sleep=waits.append)
    assert tries == ["idle"] * 3 and waits == [60, 60]
