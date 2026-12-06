import io
import json
import subprocess
import time

import pytest
from PIL import Image

from classeur.gpu.bench import cost_per_1000, cost_per_burst, pages_per_min, record_run, report_rows, run_bench
from classeur.gpu.bench_runner import run
from classeur.gpu.samples import make_samples
from classeur.gpu.session import Session


@pytest.fixture
def conn(admin):
    """The owner's tools run as the superuser: ocr_runs and eval_runs are not the app's to read."""
    return admin


def test_cost_math():
    assert pages_per_min(120, 60) == 120
    assert round(cost_per_1000(0.40, 120, 60), 4) == 0.0556


def test_cost_of_a_small_burst():
    # 410 s to start, 20 pages at 2 pages/s (10 s), then 10 idle minutes, at $0.40/h: 0.40 × 1,020 / 3,600
    assert round(cost_per_burst(0.40, 120, 60, cold_start_s=410.0), 4) == 0.1133
    assert cost_per_burst(0.40, 120, 60, cold_start_s=None) is None


def test_samples_are_deterministic_scans():
    a, b = make_samples(2), make_samples(2)
    assert a == b and [name for name, _ in a] == ["sample-001.png", "sample-002.png"]
    assert max(Image.open(io.BytesIO(a[0][1])).size) == 2000


def test_runner_excludes_warmup_and_counts_failures():
    def post(url, body):
        time.sleep(0.05)
        if body == b"bad":
            raise OSError("boom")
        return b"{}"
    result = run("http://x", [b"w1", b"w2"] + [b"ok"] * 7 + [b"bad"], concurrency=4, warmup=2, post=post)
    assert (result["pages"], result["failures"]) == (8, 1)
    assert result["seconds"] < 0.3  # 8 timed requests in 2 waves of 4, not 8 × 0.05 s


def test_record_and_report(conn):
    record_run(conn, engine="olmocr", gpu="RTX-4090", provider="vast", price_per_hr=0.40, pages=120, seconds=60,
               cold_start_s=410.0, vram_gb=21.5)
    [row] = report_rows(conn)
    assert (row["pages_per_min"], round(row["cost_per_1000"], 4), row["cold_start_s"]) == (120, 0.0556, 410.0)


def rented(**kw):
    return Session(**{"provider": "vast", "engine": "olmocr", "ssh_user": "root", "ssh_host": "h", "ssh_port": 22,
                      "gpu": "RTX-4090", "price_per_hr": 0.4, "instance_id": "1", "created_at": 0.0,
                      "engine_ready_at": 410.0, **kw})


def fake_ssh(commands):
    def ssh(session, command, timeout):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "21500" if command.startswith("nvidia-smi") else "", "")
    return ssh


def test_a_run_with_too_many_failures_is_not_recorded(conn, data_dir):
    def fetch(session, remote, local):
        local.write_text(json.dumps({"pages": 10, "seconds": 5.0, "failures": 2, "latencies": []}))
    with pytest.raises(RuntimeError, match="2 of 10"):
        run_bench(conn, rented(), pages=10, ssh=fake_ssh([]), scp=lambda *a: None, fetch=fetch)
    assert report_rows(conn) == []


def test_a_run_is_recorded_with_its_costs(conn, data_dir):
    commands, uploaded = [], []

    def fetch(session, remote, local):
        local.write_text(json.dumps({"pages": 120, "seconds": 60.0, "failures": 0, "latencies": []}))

    row = run_bench(conn, rented(), pages=2, warmup=1, ssh=fake_ssh(commands),
                    scp=lambda s, sources, remote_dir: uploaded.extend(p.name for p in sources), fetch=fetch)
    assert "--url http://127.0.0.1:8000/v1/chat/completions" in " ".join(commands)
    assert "bench_runner.py" in uploaded and sum(name.endswith(".json") for name in uploaded) == 3
    assert (row["pages_per_min"], row["cold_start_s"], row["vram_gb"], round(row["cost_per_burst"], 4)) == (
        120, 410.0, 21.0, 0.1133)
