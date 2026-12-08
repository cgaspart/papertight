import socket

from classeur.gpu.session import Session, clear_session, load_session, save_session
from classeur.gpu.tunnel import tunnel_command, wait_for_port


def vast_session(**kw):
    return Session(**{"provider": "vast", "engine": "olmocr", "ssh_user": "root", "ssh_host": "ssh5.vast.ai",
                      "ssh_port": 31022, "gpu": "RTX-4090", "price_per_hr": 0.35, "instance_id": "7835610",
                      "offer_id": "vast:123", **kw})


def test_session_roundtrip(data_dir):
    save_session(vast_session(created_at=1.0))
    assert load_session() == vast_session(created_at=1.0)
    clear_session()
    assert load_session() is None


def test_tunnel_binds_loopback_on_both_ends(data_dir):
    # And it signs in with the key made for rentals only, never with your SSH agent (review, 2026-11-23).
    assert tunnel_command(vast_session(), 18080, 8000) == [
        "ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-L", "127.0.0.1:18080:127.0.0.1:8000",
        "-p", "31022", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={data_dir}/gpu_known_hosts-vast-7835610", "-o", "ServerAliveInterval=30",
        "-o", "ConnectTimeout=10", "-i", "/run/secrets/rental_key", "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none", "--", "root@ssh5.vast.ai"]


def test_each_rental_keeps_its_own_host_keys(data_dir):
    # Vast hands the same proxy host:port to later rentals, each with a new key; parallel rentals once left a stale
    # key in a shared file (Task 10).
    first, second = tunnel_command(vast_session(), 18080, 8000), tunnel_command(vast_session(instance_id="2"), 18080, 8000)
    assert [o for o in first if "UserKnownHostsFile" in o] != [o for o in second if "UserKnownHostsFile" in o]


def test_wait_for_port():
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert wait_for_port(port, timeout=1)
    assert not wait_for_port(port, timeout=0.2)


def test_named_sessions_live_side_by_side(data_dir, monkeypatch):
    # Parallel benchmark runs each keep their own rental; the unnamed one is the OCR worker's.
    monkeypatch.setenv("GPU_SESSION", "l4-olmocr")
    save_session(vast_session(created_at=1.0))
    assert (data_dir / "gpu-l4-olmocr.json").exists() and load_session().created_at == 1.0
    monkeypatch.delenv("GPU_SESSION")
    assert load_session() is None


def test_each_gpu_gets_its_own_tunnel_and_a_dead_one_reopens_on_its_port(data_dir, monkeypatch):
    # Several GPUs read at once (2026-11-27): each needs its own local port, and a reader keeps the URL it started with.
    from classeur.gpu import tunnel

    opened = []

    class Ssh:
        def __init__(self, cmd, **kw):
            opened.append(next(a for a in cmd if a.startswith("127.0.0.1:")).split(":")[1])
            self.alive = True

        def poll(self):
            return None if self.alive else 255

        def terminate(self):
            self.alive = False

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(tunnel.subprocess, "Popen", Ssh)
    monkeypatch.setattr(tunnel, "wait_for_port", lambda port, timeout: timeout > 0)  # free until our ssh binds it
    monkeypatch.setattr(tunnel, "_tunnels", {})
    a, b = vast_session(instance_id="1"), vast_session(instance_id="2")
    url_a, url_b = tunnel.ensure_tunnel(a, 8000), tunnel.ensure_tunnel(b, 8000)
    assert (url_a, url_b) == ("http://127.0.0.1:18080", "http://127.0.0.1:18081")
    assert tunnel.ensure_tunnel(a, 8000) == url_a and len(opened) == 2
    tunnel._tunnels[("1", 8000)][1].alive = False
    assert tunnel.ensure_tunnel(a, 8000) == url_a and len(opened) == 3 and opened[2] == opened[0]
    # The embedder on the same rental: its own port and its own ssh, and returning the rental closes both.
    assert tunnel.ensure_tunnel(a, 8081) == "http://127.0.0.1:18082" and len(opened) == 4
    tunnel.close_tunnel(a)
    assert set(tunnel._tunnels) == {("2", 8000)}
