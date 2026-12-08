"""The OCR worker rents GPUs as pages wait and gives each back when idle (GPU_AUTOSCALE=on in .env)."""
import os
from collections.abc import Callable
from dataclasses import dataclass

PAGES_PER_GPU = 150         # one GPU per this many pages waiting: a 3090 reads ~49 a minute, and starts in ~7
RETRY_AFTER_S = 60          # after a failed rental, the next one starts this much later (rentals fail in runs)
SILENT_FOR_S = 10 * 60      # a ready GPU that stops answering this long is returned
# Passages waiting for vectors before a GPU is rented for them alone: ~30 min of the CPU server, ~1.5 min of a 3090.
# ponytail: spreadsheet rows are left out (reuse makes most of them free), so a big new template stays on the CPU.
EMBED_BACKLOG_FOR_GPU = 15_000
DEFAULT_MAX_GPUS = 4


@dataclass(frozen=True)
class Settings:
    enabled: bool
    engine: str
    gpus: tuple[str, ...]
    tier: str
    max_price: float | None
    idle_minutes: float
    max_gpus: int = DEFAULT_MAX_GPUS


def settings_from_env(env=os.environ) -> Settings:
    enabled = env.get("GPU_AUTOSCALE", "off").strip().lower() == "on"
    price = env.get("GPU_MAX_PRICE", "").strip()
    if enabled and not price:
        raise SystemExit("GPU_AUTOSCALE=on needs GPU_MAX_PRICE in .env: the most to pay per GPU-hour, e.g. 0.40")
    raw_cap = env.get("GPU_MAX_COUNT", str(DEFAULT_MAX_GPUS)).strip()
    max_gpus = max(1, int(raw_cap)) if raw_cap else DEFAULT_MAX_GPUS
    return Settings(
        enabled=enabled,
        # The benchmark's pick: PaddleOCR-VL read the test documents best and ran as fast on an RTX 3090 as on an
        # RTX 4090.
        engine=env.get("GPU_ENGINE", "paddleocr-vl"),
        gpus=tuple(g.strip() for g in env.get("GPU_TYPES", "RTX 3090").split(",") if g.strip()),
        tier=env.get("GPU_TIER", "on-demand"),
        max_price=float(price) if price else None,
        idle_minutes=float(env.get("GPU_IDLE_MINUTES", "30")),
        max_gpus=max_gpus,
    )


def capped_scan(scan: Callable, max_price: float) -> Callable:
    return lambda gpu: [o for o in scan(gpu) if o.price_per_gpu_hr <= max_price]


def scan_types(scan: Callable) -> Callable:
    """Turns a one-type search into one over "L4,RTX 3090,...", so the cheapest offer of all of them is rented."""
    return lambda gpus: [o for gpu in gpus.split(",") if gpu.strip() for o in scan(gpu.strip())]


def wanted(queued: int, running: int, pages: int, ready: int, starting: int, embed_waiting: bool = False,
           warm: bool = False, max_gpus: int | None = None) -> int:
    """How many more GPUs to rent. `queued`/`running`: scans waiting and being read; `pages`: their pages.
    One GPU per PAGES_PER_GPU pages, but never more than there are scans (one scan is read by one GPU), and while
    none is ready, one spare, so the first host that starts wins (a stalled image pull or a host SSH never reaches
    costs minutes each). `embed_waiting`: EMBED_BACKLOG_FOR_GPU passages wait for vectors; with no scans, one GPU
    embeds them, unless one is already up or coming. `warm`: a team signed up within the idle minutes, so one GPU
    starts before its first scan, on the same terms. `max_gpus`, when set, caps total concurrent GPUs (ready+starting)."""
    if queued <= 0:
        more = 1 if (embed_waiting or warm) and not ready and not starting else 0
    else:
        gpus = max(1, min(queued + running, -(-pages // PAGES_PER_GPU)))
        more = max(0, gpus + (0 if ready else 1) - ready - starting)
    if max_gpus is not None:
        more = max(0, min(more, max(0, max_gpus) - ready - starting))
    return more
