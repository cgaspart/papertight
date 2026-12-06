"""The rented GPU, kept in data/gpu.json so `gpu down` always finds it."""
import json
import os
from dataclasses import asdict, dataclass

from classeur.store import data_dir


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


def _path(name: str | None = None):
    # A name gives a rental its own file: GPU_SESSION for benchmark runs that rent in parallel, "auto-…" for the OCR
    # worker's rentals (one per GPU). The unnamed one, data/gpu.json, is rented by hand with `gpu up`.
    name = (os.environ.get("GPU_SESSION", "") if name is None else name).strip()
    return data_dir() / (f"gpu-{name}.json" if name else "gpu.json")


def load_session(name: str | None = None) -> Session | None:
    try:
        return Session(**json.loads(_path(name).read_text()))
    except FileNotFoundError:
        return None


def save_session(s: Session, name: str | None = None) -> None:
    tmp = _path(name).with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(s), indent=1))
    os.replace(tmp, _path(name))  # atomic: a crash mid-write never leaves half a session behind


def clear_session(name: str | None = None) -> None:
    _path(name).unlink(missing_ok=True)


def all_sessions() -> dict[str, Session]:
    """Every rental, for the monitor page: "" is data/gpu.json, a name is data/gpu-<name>.json."""
    found = {}
    for p in [data_dir() / "gpu.json", *sorted(data_dir().glob("gpu-*.json"))]:
        try:
            found[p.stem.removeprefix("gpu-") if p.name != "gpu.json" else ""] = Session(**json.loads(p.read_text()))
        except (FileNotFoundError, ValueError, TypeError):  # gone, half-written by hand, or from another version
            pass
    return found


def is_reader(name: str) -> bool:
    """The rentals that read scans: the OCR worker's ("auto-…") and the one rented by hand (""), not a benchmark's."""
    return name == "" or name.startswith("auto-")


def reader_sessions() -> dict[str, Session]:
    return {name: s for name, s in all_sessions().items() if is_reader(name)}
