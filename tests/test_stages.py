"""Which reading stage a document is at, for the screens."""
import time

import pytest

from classeur import stages
from classeur.gpu.session import Session, save_session

READY = Session(provider="vast", engine="paddleocr-vl", ssh_user="root", ssh_host="h", ssh_port=1, gpu="RTX 3090",
                price_per_hr=0.2, auto=True, created_at=1.0, engine_ready_at=2.0)


@pytest.mark.parametrize("status, job_stage, job_status, gpu, expected", [
    ("queued", None, None, "none", "unboxing"),
    ("parsing", "parse", "running", "ready", "unboxing"),
    ("ocr", "fallback", "queued", "none", "in_line"),
    ("ocr", "fallback", "running", "ready", "deep_read"),
    ("ocr", "ocr", "running", "ready", "deep_read"),
    ("ocr", "ocr", "queued", "ready", "in_line"),
    ("ocr", "ocr", "queued", "starting", "warming"),
    ("ocr", "ocr", "queued", "none", "warming"),
    ("ocr", None, None, "none", "warming"),
    ("extracting", "extract", "queued", "none", "connecting"),
    ("done", None, None, "ready", "ready"),
    ("failed", None, None, "none", "failed"),
    ("unsupported", None, None, "none", "unsupported"),
])
def test_stage(status, job_stage, job_status, gpu, expected):
    assert stages.stage(status, job_stage, job_status, gpu) == expected


def test_gpu_state():
    starting = Session(**{**vars(READY), "engine_ready_at": None})
    assert stages.gpu_state(load=lambda: {}) == "none"
    assert stages.gpu_state(load=lambda: {"auto-a": starting}) == "starting"
    assert stages.gpu_state(load=lambda: {"auto-a": starting, "auto-b": READY}) == "ready"  # any one that reads


def test_steps():
    gpu = ["unboxing", "first_glance", "warming", "deep_read", "connecting", "ready"]
    assert stages.steps("pdf", {"first_glance": True, "text_pages": 3, "ocr_pages": [1, 2, 3]}) == gpu
    assert stages.steps("image", {"ocr_pages": [1]}) == [s for s in gpu if s != "first_glance"]
    assert stages.steps("pdf", {"first_glance": True, "text_pages": 0, "ocr_pages": [1]}) == [s for s in gpu if s != "first_glance"]
    assert stages.steps("xlsx", {}) == ["unboxing", "connecting", "ready"]
    assert stages.steps(None, None) == ["unboxing", "connecting", "ready"]


def test_ten_uploads_with_one_on_the_gpu_show_one_deep_read_and_the_rest_in_line(client, conn, admin, data_dir):
    save_session(READY)
    ids = [conn.execute("""insert into documents (sha256, filename, kind, status, parsed)
                           values (%s, 'scan.pdf', 'pdf', 'ocr', '{"ocr_pages": [1]}') returning id""",
                        [f"sha-{n}"]).fetchone()["id"] for n in range(10)]
    for doc_id in ids:
        conn.execute("insert into jobs (document_id, stage) values (%s, 'ocr')", [doc_id])
    conn.execute("update jobs set status = 'running' where document_id = %s", [ids[0]])
    conn.execute("""update documents set progress = '{"done": 37, "total": 112}' where id = %s""", [ids[0]])
    docs = client.get("/api/documents").json()["documents"]
    assert sorted(d["stage"] for d in docs) == ["deep_read"] + ["in_line"] * 9
    reading = next(d for d in docs if d["stage"] == "deep_read")
    assert reading["progress"] == {"done": 37, "total": 112} and reading["id"] == ids[0]
    assert all(d["stage_since"] and d["steps"][-1] == "ready" for d in docs)
    assert all(d["progress"] is None for d in docs if d["stage"] != "deep_read")

    one = client.get(f"/api/documents/{ids[0]}").json()["document"]
    assert (one["stage"], one["progress"]) == ("deep_read", {"done": 37, "total": 112})
    assert one["steps"] == ["unboxing", "warming", "deep_read", "connecting", "ready"]


def test_a_finished_document_has_no_stage_time(client, conn, data_dir):
    doc_id = conn.execute("""insert into documents (sha256, filename, kind, status)
                             values ('s', 'rent.xlsx', 'xlsx', 'done') returning id""").fetchone()["id"]
    [doc] = client.get("/api/documents").json()["documents"]
    assert (doc["id"], doc["stage"], doc["stage_since"], doc["progress"]) == (doc_id, "ready", None, None)


def test_a_page_count_shows_only_while_the_gpu_reads(client, conn, data_dir):
    # Review, 2026-11-25: after the GPU gave up, "page 40 of 112" stayed frozen through the fallback's whole read.
    doc_id = conn.execute("""insert into documents (sha256, filename, kind, status, parsed, progress)
                             values ('s', 'lease.pdf', 'pdf', 'ocr', '{"ocr_pages": [1]}', '{"done": 40, "total": 112}')
                             returning id""").fetchone()["id"]
    conn.execute("insert into jobs (document_id, stage, status) values (%s, 'fallback', 'running')", [doc_id])
    [doc] = client.get("/api/documents").json()["documents"]
    assert (doc["stage"], doc["progress"]) == ("deep_read", None)
    assert client.get(f"/api/documents/{doc_id}").json()["document"]["progress"] is None
