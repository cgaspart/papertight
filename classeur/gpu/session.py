"""The rented GPU, kept in GPU_STATE_DIR (or data/) as gpu.json so `gpu down` always finds it."""
import ipaddress
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from classeur.store import data_dir

_VALID_PROVIDERS = frozenset(("vast", "runpod"))
_SAFE_USER = re.compile(r"^[a-zA-Z_][a-zA-Z0-9._-]{0,31}$")
_SAFE_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,63}$")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass
class Session:
    provider: str              # "vast" | "runpod"
    engine: str                # key of RECIPES
    ssh_user: str
    ssh_host: str | None
    ssh_port: int
    gpu: str
    price_per_hr: float
    instance_id: str | None = None
    offer_id: str | None = None
    tier: str | None = None
    created_at: float | None = None
    ssh_ready_at: float | None = None
    engine_ready_at: float | None = None
    auto: bool = False         # rented by the OCR worker (GPU_AUTOSCALE), which also returns it
    machine_id: int | None = None  # Vast host id, so any startup failure keeps us off it


def state_dir() -> Path:
    """Dedicated directory for GPU session state and SSH known_hosts, isolated from untrusted file storage when set."""
    raw = os.environ.get("GPU_STATE_DIR", "").strip()
    if raw:
        p = Path(raw)
        p.mkdir(parents=True, exist_ok=True)
        return p
    return data_dir()


def validate_session(s: Session) -> Session:
    """Rejects malformed or option-injecting SSH/session fields before saving, loading, or invoking ssh/scp."""
    if s.provider not in _VALID_PROVIDERS:
        raise ValueError(f"invalid GPU provider: {s.provider!r}")
    if not isinstance(s.ssh_user, str) or not _SAFE_USER.fullmatch(s.ssh_user):
        raise ValueError(f"invalid ssh_user: {s.ssh_user!r}")
    if s.ssh_host is not None:
        if not isinstance(s.ssh_host, str) or not _SAFE_HOST.fullmatch(s.ssh_host):
            raise ValueError(f"invalid ssh_host: {s.ssh_host!r}")
        try:
            ip = ipaddress.ip_address(s.ssh_host.strip("[]"))
        except ValueError:
            pass
        else:
            if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                    or ip.is_reserved or ip.is_unspecified or not ip.is_global):
                raise ValueError(f"non-public ssh_host IP refused: {s.ssh_host!r}")
    if not isinstance(s.ssh_port, int) or isinstance(s.ssh_port, bool) or not (1 <= s.ssh_port <= 65535):
        raise ValueError(f"invalid ssh_port: {s.ssh_port!r}")
    if s.instance_id is not None:
        if (not isinstance(s.instance_id, str) or ".." in s.instance_id
                or not _SAFE_ID.fullmatch(s.instance_id)):
            raise ValueError(f"invalid instance_id: {s.instance_id!r}")
    return s


def _path(name: str | None = None):
    # A name gives a rental its own file: GPU_SESSION for benchmark runs that rent in parallel, "auto-..." for the OCR
    # worker's rentals (one per GPU). The unnamed one, gpu.json, is rented by hand with `gpu up`.
    name = (os.environ.get("GPU_SESSION", "") if name is None else name).strip()
    if name and not _SAFE_NAME.fullmatch(name):
        raise ValueError(f"invalid GPU session name: {name!r}")
    return state_dir() / (f"gpu-{name}.json" if name else "gpu.json")


def load_session(name: str | None = None) -> Session | None:
    try:
        return validate_session(Session(**json.loads(_path(name).read_text())))
    except FileNotFoundError:
        return None


def save_session(s: Session, name: str | None = None) -> None:
    validate_session(s)
    target = _path(name)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(s), indent=1))
    os.replace(tmp, target)  # atomic: a crash mid-write never leaves half a session behind


def clear_session(name: str | None = None) -> None:
    _path(name).unlink(missing_ok=True)


def all_sessions() -> dict[str, Session]:
    """Every rental, for the monitor page: "" is gpu.json, a name is gpu-<name>.json."""
    base = state_dir()
    found = {}
    for p in [base / "gpu.json", *sorted(base.glob("gpu-*.json"))]:
        try:
            s = validate_session(Session(**json.loads(p.read_text())))
            found[p.stem.removeprefix("gpu-") if p.name != "gpu.json" else ""] = s
        except (FileNotFoundError, ValueError, TypeError):  # gone, half-written, invalid, or from another version
            pass
    return found


def is_reader(name: str) -> bool:
    """The rentals that read scans: the OCR worker's ("auto-...") and the one rented by hand (""), not a benchmark's."""
    return name == "" or name.startswith("auto-")


def reader_sessions() -> dict[str, Session]:
    return {name: s for name, s in all_sessions().items() if is_reader(name)}
