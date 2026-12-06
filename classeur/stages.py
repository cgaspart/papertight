"""Which reading stage a document is at, in words the screens turn into names: unboxing, warming (the GPU starts),
in_line (the GPU reads another document first), deep_read, connecting (the model), ready, failed, unsupported, held
(kept over the month's cap, read later: classeur/usage.py)."""
from typing import Literal

from classeur.gpu.session import reader_sessions

GpuState = Literal["none", "starting", "ready"]
_DONE = {"done": "ready", "failed": "failed", "unsupported": "unsupported", "extracting": "connecting", "held": "held"}


def gpu_state(load=reader_sessions) -> GpuState:
    sessions = load().values()
    return "ready" if any(s.engine_ready_at for s in sessions) else "starting" if sessions else "none"


def stage(status: str, job_stage: str | None, job_status: str | None, gpu: GpuState) -> str:
    """`job_stage`/`job_status`: the document's newest queued or running job, if any."""
    if status in _DONE:
        return _DONE[status]
    if status != "ocr":
        return "unboxing"  # queued, parsing
    if job_status == "running":
        return "deep_read"
    # A queued fallback job waits for the one the fallback worker is reading; a GPU that answers reads another first.
    return "in_line" if job_stage == "fallback" or gpu == "ready" else "warming"


def steps(kind: str | None, parsed: dict | None) -> list[str]:
    """The stages this document goes through, for the screen's list of steps. in_line is shown in warming's place."""
    parsed = parsed or {}
    if not parsed.get("ocr_pages") and not parsed.get("first_glance"):
        return ["unboxing", "connecting", "ready"]
    first = ["first_glance"] if parsed.get("text_pages") else []
    return ["unboxing", *first, "warming", "deep_read", "connecting", "ready"]
