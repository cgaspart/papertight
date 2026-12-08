"""SSH from our containers to the GPU host: the tunnel to the engine, remote commands, file copies."""
import shlex
import socket
import subprocess
import threading
import time
from pathlib import Path

from classeur.gpu.recipes import RECIPES
from classeur.gpu.session import Session, state_dir, validate_session

# The containers that rent and reach GPUs also open untrusted files, so they never get your SSH agent: rentals sign in
# with a key made only for them (RENTAL_SSH_KEY in .env), registered on Vast (docker-compose.yml mounts it).
RENTAL_KEY = "/run/secrets/rental_key"
LOCAL_PORT = 18080  # the first GPU's tunnel; each further GPU takes the next free port
_tunnels: dict[tuple[str, int], tuple[int, subprocess.Popen]] = {}  # (instance id, remote port) -> (local port, ssh)
_tunnels_lock = threading.Lock()  # each GPU's reader thread opens its own


def _target(s: Session) -> str:
    validate_session(s)
    if not s.ssh_host:
        raise ValueError("session has no ssh_host")
    return f"{s.ssh_user}@{s.ssh_host}"


def _known_hosts(s: Session) -> Path:
    # One file per rental: Vast hands the same proxy host:port to later rentals, each with a new key, and one shared
    # file, rewritten by a rental's `ssh-keygen -R` while parallel rentals appended to it, kept a stale key (Task 10).
    validate_session(s)
    return state_dir() / f"gpu_known_hosts-{s.provider}-{s.instance_id}"


def ssh_options(s: Session) -> list[str]:
    validate_session(s)
    return ["-p", str(s.ssh_port), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={_known_hosts(s)}", "-o", "ServerAliveInterval=30",
            "-o", "ConnectTimeout=10", "-i", RENTAL_KEY, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none"]


def _scp_options(s: Session) -> list[str]:
    return ["-P", *ssh_options(s)[1:]]  # scp spells the port option -P


def tunnel_command(s: Session, local_port: int, remote_port: int) -> list[str]:
    # Loopback on both ends: the engine is reachable only through this tunnel, and only from this container.
    return ["ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
            *ssh_options(s), "--", _target(s)]


def stub_command(s: Session) -> list[str]:
    """Streams the monitor: stub.py goes in on stdin and one JSON sample per second comes back out."""
    return ["ssh", *ssh_options(s), "--", _target(s),
            "PATH=/usr/local/bin:$PATH python3 -u - " + shlex.quote(RECIPES[s.engine].health)]


def forget_host(s: Session) -> None:
    """Drops the rental's host keys with the rental."""
    _known_hosts(s).unlink(missing_ok=True)


def ssh_run(s: Session, command: str, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(["ssh", *ssh_options(s), "--", _target(s), command],
                          capture_output=True, text=True, timeout=timeout)


def scp_to(s: Session, sources: list[Path], remote_dir: str) -> None:
    subprocess.run(["scp", *_scp_options(s), "--", *map(str, sources), f"{_target(s)}:{remote_dir}"],
                   check=True, capture_output=True)


def scp_from(s: Session, remote_path: str, local_path: Path) -> None:
    subprocess.run(["scp", *_scp_options(s), "--", f"{_target(s)}:{remote_path}", str(local_path)],
                   check=True, capture_output=True)


def wait_for_port(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)


def _free_port() -> int:
    """The first port from LOCAL_PORT up that no tunnel of this process holds and nothing answers on. Called under
    _tunnels_lock, so two GPUs' threads never pick the same one before their ssh binds it."""
    held = {port for port, _ in _tunnels.values()}
    return next(p for p in range(LOCAL_PORT, LOCAL_PORT + 1000) if p not in held and not wait_for_port(p, 0))


def close_tunnel(s: Session) -> None:
    """Stops the tunnels to this rental (reader, embedder), e.g. once it is returned."""
    with _tunnels_lock:
        procs = [_tunnels.pop(key)[1] for key in [k for k in _tunnels if k[0] == s.instance_id]]
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)


def ensure_tunnel(s: Session, remote_port: int) -> str:
    """The local URL of `remote_port` on this rental (its reader, or its embedder), opening the tunnel first if
    nothing answers there. Each port has its own ssh, so a broken embedder tunnel never touches the reader's."""
    key = (s.instance_id, remote_port)
    with _tunnels_lock:
        port, proc = _tunnels.get(key, (0, None))
        if proc is None or proc.poll() is not None:  # never opened, or died: restarted on the same port, since
            port = port or _free_port()                   # the engine function keeps the URL it was made with
            proc = subprocess.Popen(tunnel_command(s, port, remote_port), stdin=subprocess.DEVNULL)
            _tunnels[key] = (port, proc)
    if not wait_for_port(port, 20):
        raise RuntimeError(f"SSH tunnel to {s.ssh_host} failed")
    return f"http://127.0.0.1:{port}"
