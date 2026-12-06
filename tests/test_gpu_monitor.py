import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from classeur.gpu import stub
from classeur.gpu.session import all_sessions, save_session
from classeur.gpu.stub import cpu_percent, engine_up, parse_gpu, read_cgroup, read_net
from classeur.gpu.tunnel import stub_command
from tests.test_gpu_session import vast_session


def test_parse_gpu():
    assert parse_gpu("NVIDIA GeForce RTX 4090, 87, 312.45, 450.00, 21934, 24564, 64") == {
        "name": "NVIDIA GeForce RTX 4090", "util": 87.0, "power": 312.45, "power_limit": 450.0,
        "vram_used": 21934.0, "vram_total": 24564.0, "temp": 64.0}


def test_parse_gpu_missing_power():
    g = parse_gpu("NVIDIA A40, 0, [N/A], [Not Supported], 0, 46068, 31")
    assert (g["power"], g["power_limit"], g["temp"]) == (None, None, 31.0)


def write(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def test_cgroup_v2(tmp_path):
    root = write(tmp_path, {"cgroup.controllers": "cpu memory", "cpu.stat": "usage_usec 5000000\nuser_usec 1\n",
                            "cpu.max": "800000 100000", "memory.current": "2147483648", "memory.max": "34359738368",
                            "memory.stat": "anon 900000000\nfile 1073741824\ninactive_file 1073741824\n"})
    # used = current − inactive file cache, as `docker stats` shows: loading model weights isn't running out of RAM
    assert read_cgroup(root, tmp_path / "none") == {"cpu_usec": 5000000, "cores": 8.0,
                                                    "mem_used": 1073741824, "mem_limit": 34359738368}


def test_cgroup_v2_without_limits(tmp_path, monkeypatch):
    monkeypatch.setattr("os.cpu_count", lambda: 32)
    root = write(tmp_path / "cg", {"cgroup.controllers": "", "cpu.stat": "usage_usec 1\n", "cpu.max": "max 100000",
                                   "memory.current": "1", "memory.max": "max"})
    meminfo = write(tmp_path, {"meminfo": "MemTotal:       65536000 kB\n"}) / "meminfo"
    c = read_cgroup(root, meminfo)
    assert (c["cores"], c["mem_limit"]) == (32.0, 65536000 * 1024)


def test_cgroup_v1(tmp_path):
    root = write(tmp_path, {"cpuacct/cpuacct.usage": "3000000000", "cpu/cpu.cfs_quota_us": "400000",
                            "cpu/cpu.cfs_period_us": "100000", "memory/memory.usage_in_bytes": "1073741824",
                            "memory/memory.limit_in_bytes": "9223372036854771712",
                            "memory/memory.stat": "cache 600000000\ntotal_inactive_file 536870912\n"})
    meminfo = write(tmp_path, {"meminfo": "MemTotal: 1000 kB\n"}) / "meminfo"
    assert read_cgroup(root, meminfo) == {"cpu_usec": 3000000, "cores": 4.0,
                                          "mem_used": 536870912, "mem_limit": 1024000}


def test_cpu_percent():
    assert cpu_percent(0, 2_000_000, 1.0, 8.0) == 25.0   # 2 core-seconds in 1 s on 8 cores


def test_read_net_skips_loopback(tmp_path):
    dev = tmp_path / "dev"
    dev.write_text(
        "Inter-|   Receive                                                |  Transmit\n"
        " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
        "    lo: 9999999     100    0    0    0     0          0         0  9999999     100    0    0    0     0       0          0\n"
        "  eth0: 8589934592 6000000 0    0    0     0          0         0  52428800  400000    0    0    0     0       0          0\n"
        "  eth1:1000        10      0    0    0     0          0         0  2000         20    0    0    0     0       0          0\n")
    assert read_net(dev) == {"rx": 8589935592, "tx": 52430800}


def test_engine_up():
    assert engine_up("true") and not engine_up("false")


def test_engine_up_times_out():
    t = time.monotonic()
    assert not engine_up("sleep 5", timeout=0.5) and time.monotonic() - t < 2


def test_stub_command(data_dir):
    cmd = stub_command(vast_session(ssh_host="ssh5.vast.ai"))
    assert cmd[0] == "ssh" and "ConnectTimeout=10" in cmd and cmd[-2] == "root@ssh5.vast.ai"
    assert cmd[-1] == "PATH=/usr/local/bin:$PATH python3 -u - 'curl -sf -o /dev/null http://127.0.0.1:8000/v1/models'"


async def collect(gen):
    return [chunk async for chunk in gen]


def test_stream_relays_lines_then_reports_the_exit():
    from classeur.app import sse

    cmd = [sys.executable, "-c",
           "print('{\"a\": 1}'); import sys; sys.exit('ssh: connect to host x port 22: Connection refused')"]
    assert asyncio.run(collect(sse(cmd, Path(os.devnull)))) == [
        "retry: 5000\n\n", 'data: {"a": 1}\n\n',
        "event: down\ndata: ssh: connect to host x port 22: Connection refused\n\n"]


def test_closing_the_stream_kills_ssh():
    from classeur.app import sse

    async def run():
        gen = sse([sys.executable, "-c", "import os, time; print(os.getpid(), flush=True); time.sleep(30)"],
                  Path(os.devnull))
        await gen.__anext__()                              # retry
        pid = int((await gen.__anext__()).split()[1])
        await gen.aclose()
        return pid
    with pytest.raises(ProcessLookupError):
        os.kill(asyncio.run(run()), 0)


@pytest.fixture
def client(owner_client):
    """The GPU pages are the owner's: every test below opens them as an admin."""
    return owner_client


def test_only_an_admin_can_open_the_gpu_pages(anon, admin, data_dir):
    from tests.conftest import _signed_in

    save_session(vast_session(created_at=1000.0))
    guest = _signed_in(admin, 1, "Camille", "camille@example.com")
    for browser in (anon, guest):  # 404, as for a page that does not exist
        for path in ("/gpu", "/gpu?box=", "/gpu/stream", "/gpu/stream?box="):
            r = browser.get(path)
            assert r.status_code == 404 and "RTX-4090" not in r.text, path


def test_gpu_page_without_a_rental(client):
    assert "No GPU rented" in client.get("/gpu").text
    assert client.get("/gpu/stream").status_code == 204


def test_gpu_stream_waits_for_the_instance(client, data_dir):
    save_session(vast_session(ssh_host=None))
    body = client.get("/gpu/stream?box=").text
    assert "event: down\ndata: waiting for the instance to start" in body


def test_gpu_page_shows_the_rental(client, data_dir):
    save_session(vast_session(created_at=1000.0))
    page = client.get("/gpu?box=").text
    assert "RTX-4090" in page and "7835610" in page and "0.35" in page
    assert 'EventSource("/gpu/stream?box="' in page and "window.onSample" in page and "AudioContext" in page


def test_first_sample_already_knows_the_engine():
    # Else every page load sees false → true and chimes although the engine was ready all along.
    with open(stub.__file__) as f:
        p = subprocess.Popen([sys.executable, "-u", "-", "true"], stdin=f, stdout=subprocess.PIPE, text=True)
    try:
        first = json.loads(p.stdout.readline())
    finally:
        p.kill()
        p.wait()
        p.stdout.close()
    assert first["engine"] is True
    assert set(first) == {"gpu", "cpu", "mem", "net", "engine"} and first["cpu"]["percent"] is None


def test_a_missing_cgroup_file_still_shows_the_gpu(monkeypatch):
    def missing():
        raise FileNotFoundError("/sys/fs/cgroup/cpu.max")
    monkeypatch.setattr(stub, "read_cgroup", missing)
    monkeypatch.setattr(stub, "in_container", lambda: True)  # a container never falls back to the host's /proc
    monkeypatch.setattr(stub, "_gpu", lambda: {"util": 50.0})
    sample, _ = stub.sample(None, True)
    assert (sample["gpu"], sample["cpu"], sample["mem"], sample["engine"]) == ({"util": 50.0}, None, None, True)


def test_read_machine(tmp_path, monkeypatch):
    monkeypatch.setattr("os.cpu_count", lambda: 16)
    monkeypatch.setattr("os.sysconf", lambda name: 100)  # 100 clock ticks per second
    stat = tmp_path / "stat"
    stat.write_text("cpu  1000 50 300 9000 100 20 30 40 0 0\ncpu0 500 25 150 4500 50 10 15 20 0 0\n")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       32000000 kB\nMemFree:         1000000 kB\nMemAvailable:   24000000 kB\n")
    # busy = everything but idle and iowait; used = total − available, as btop and `free` show
    assert stub.read_machine(stat, meminfo) == {"cpu_usec": (1000 + 50 + 300 + 20 + 30 + 40) * 10_000, "cores": 16.0,
                                                "mem_used": 8000000 * 1024, "mem_limit": 32000000 * 1024}


def test_a_vm_shows_its_own_cpu_and_memory(monkeypatch):
    def missing():
        raise FileNotFoundError("/sys/fs/cgroup/cpu.max")  # a VM's cgroup root has no cpu.max or memory.current
    monkeypatch.setattr(stub, "read_cgroup", missing)
    monkeypatch.setattr(stub, "in_container", lambda: False)
    monkeypatch.setattr(stub, "read_machine", lambda: {"cpu_usec": 1, "cores": 16.0, "mem_used": 2, "mem_limit": 3})
    monkeypatch.setattr(stub, "_gpu", lambda: None)
    sample, _ = stub.sample(None, True)
    assert (sample["cpu"], sample["mem"]) == ({"percent": None, "cores": 16.0}, {"used": 2, "limit": 3})


def test_reload_does_not_wait_for_open_gpu_streams():
    # An event stream never ends, so `uvicorn --reload` would wait for an open /gpu tab forever.
    compose = yaml.safe_load((Path(__file__).parents[1] / "docker-compose.yml").read_text())
    assert "--timeout-graceful-shutdown" in compose["services"]["app"]["command"]


def save_named(monkeypatch, name, **kw):
    monkeypatch.setenv("GPU_SESSION", name)   # how `gpu up` names a parallel benchmark rental
    save_session(vast_session(**kw))
    monkeypatch.delenv("GPU_SESSION")


def test_all_sessions_lists_every_rental(data_dir, monkeypatch):
    save_session(vast_session(instance_id="1"))
    save_named(monkeypatch, "l4-a", instance_id="2", gpu="L4")
    (data_dir / "gpu-broken.json").write_text("{")   # a corrupt record is skipped, not fatal
    assert {k: s.instance_id for k, s in all_sessions().items()} == {"": "1", "l4-a": "2"}


def fake_stub(s):
    return [sys.executable, "-c", "import json, os, time; "
            f"print(json.dumps({{'util': {s.instance_id}, 'pid': os.getpid()}}), flush=True); time.sleep(30)"]


def test_all_boxes_stream_labels_each_box(data_dir, monkeypatch):
    from classeur import app
    save_session(vast_session(instance_id="1"))
    save_named(monkeypatch, "l4-a", instance_id="2", ssh_host=None)
    monkeypatch.setattr(app, "stub_command", fake_stub)

    async def run():
        gen, chunks = app.all_boxes(every=0.1), []
        async for c in gen:
            chunks.append(c)
            if any('"util": 1' in x for x in chunks) and any("waiting" in x for x in chunks):
                break
        await gen.aclose()
        await asyncio.sleep(0.5)   # the pumps reap their killed processes
        return chunks
    chunks = asyncio.run(asyncio.wait_for(run(), 10))
    # instance ids, not just names: a box re-rented under the same name must redraw its card (time, price)
    assert chunks[0] == "retry: 5000\n\n" and 'event: boxes\ndata: {"": "1", "l4-a": "2"}\n\n' in chunks
    sample = next(json.loads(c[6:]) for c in chunks if c.startswith("data: {"))
    assert sample["box"] == "" and sample["sample"]["util"] == 1
    assert 'event: down\ndata: {"box": "l4-a", "reason": "waiting for the instance to start"}\n\n' in chunks


def test_closing_all_boxes_kills_every_ssh(data_dir, monkeypatch):
    from classeur import app
    save_session(vast_session(instance_id="1"))
    save_named(monkeypatch, "b", instance_id="2")
    monkeypatch.setattr(app, "stub_command", fake_stub)

    async def run():
        gen, pids = app.all_boxes(every=0.1), set()
        async for c in gen:
            if c.startswith("data: {"):
                pids.add(json.loads(c[6:])["sample"]["pid"])
                if len(pids) == 2:
                    break
        await gen.aclose()
        await asyncio.sleep(0.5)   # the pumps run their cleanup
        alive = []
        for pid in pids:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except ProcessLookupError:
                pass
        return pids, alive
    pids, alive = asyncio.run(asyncio.wait_for(run(), 10))
    assert len(pids) == 2 and alive == []


def test_box_page_and_unknown_box(client, data_dir, monkeypatch):
    save_named(monkeypatch, "l4-a", ssh_host=None, gpu="L4")
    page = client.get("/gpu?box=l4-a").text
    assert "L4" in page and 'EventSource("/gpu/stream?box="' in page
    r = client.get("/gpu?box=nope", follow_redirects=False)
    assert r.status_code in (302, 303, 307) and r.headers["location"] == "/gpu"
    assert "waiting for the instance to start" in client.get("/gpu/stream?box=l4-a").text
    assert client.get("/gpu/stream?box=nope").status_code == 204


def test_overview_shows_every_rental(client, data_dir, monkeypatch):
    save_session(vast_session(created_at=1000.0))
    save_named(monkeypatch, "l4-a", gpu="L4", instance_id="2", price_per_hr=0.2)
    page = client.get("/gpu").text
    assert "RTX-4090" in page and "L4" in page and 'href="/gpu?box=l4-a"' in page and 'href="/gpu?box="' in page
    assert 'EventSource("/gpu/stream")' in page and "window.onBoxSample" in page and "2 rented" in page


def test_a_box_that_fails_to_start_says_why(data_dir, monkeypatch):
    from classeur import app
    save_named(monkeypatch, "old", instance_id="9", engine="nope")   # an engine this version doesn't know

    async def run():
        gen = app.all_boxes(every=0.1)
        async for c in gen:
            if c.startswith("event: down"):
                await gen.aclose()
                return c
    down = asyncio.run(asyncio.wait_for(run(), 10))
    assert '"box": "old"' in down and "nope" in down


def test_ssh_left_behind_by_a_reload_is_reaped():
    # A reload can end the app before cancelled pumps kill their ssh; an init process reaps those orphans.
    compose = yaml.safe_load((Path(__file__).parents[1] / "docker-compose.yml").read_text())
    assert compose["services"]["app"].get("init") is True
