"""Runs ON the rented box, piped over SSH as `python3 -u - '<health command>'`: one JSON sample per second.
Standard library only, Python 3.8 syntax: it runs in the engine image's python3, not ours."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

GPU_QUERY = "name,utilization.gpu,power.draw,power.limit,memory.used,memory.total,temperature.gpu"
GPU_KEYS = ("name", "util", "power", "power_limit", "vram_used", "vram_total", "temp")
NO_LIMIT = 2 ** 60  # cgroup v1 writes "no limit" as ~2^63


def parse_gpu(line: str) -> dict:
    name, *values = [v.strip() for v in line.split(",")]
    return dict(zip(GPU_KEYS, [name] + [None if v.startswith("[") else float(v) for v in values]))  # [N/A]


def _read(p: Path) -> str:
    return p.read_text().strip()


def _mem_total(meminfo: Path) -> int:
    line = next(l for l in meminfo.read_text().splitlines() if l.startswith("MemTotal:"))
    return int(line.split()[1]) * 1024


def _stat(p: Path) -> dict:
    return {k: int(v) for k, v in (l.split() for l in _read(p).splitlines())} if p.exists() else {}


def read_cgroup(root: Path = Path("/sys/fs/cgroup"), meminfo: Path = Path("/proc/meminfo")) -> dict:
    """The container's own CPU time, CPU allowance and memory; /proc/stat and /proc/meminfo show the whole host.
    Memory used leaves out inactive file cache, as `docker stats` does: loaded model weights aren't RAM pressure."""
    if (root / "cgroup.controllers").exists():  # cgroup v2
        usec = _stat(root / "cpu.stat")["usage_usec"]
        quota, period = _read(root / "cpu.max").split()
        cores = None if quota == "max" else int(quota) / int(period)
        used, limit = int(_read(root / "memory.current")), _read(root / "memory.max")
        used -= _stat(root / "memory.stat").get("inactive_file", 0)
    else:  # cgroup v1
        usec = int(_read(root / "cpuacct/cpuacct.usage")) // 1000
        quota = int(_read(root / "cpu/cpu.cfs_quota_us"))
        cores = None if quota < 0 else quota / int(_read(root / "cpu/cpu.cfs_period_us"))
        used, limit = int(_read(root / "memory/memory.usage_in_bytes")), _read(root / "memory/memory.limit_in_bytes")
        used -= _stat(root / "memory/memory.stat").get("total_inactive_file", 0)
    no_limit = limit == "max" or int(limit) >= NO_LIMIT
    return {"cpu_usec": usec, "cores": float(cores or os.cpu_count()), "mem_used": used,
            "mem_limit": _mem_total(meminfo) if no_limit else int(limit)}


def in_container() -> bool:
    # ponytail: Docker/Podman markers; a container runtime without them would fall back to the host's /proc
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def read_machine(stat: Path = Path("/proc/stat"), meminfo: Path = Path("/proc/meminfo")) -> dict:
    """A VM is the whole machine, so its /proc totals are its own numbers (a VM's cgroup root has no limits files)."""
    ticks = [int(v) for v in stat.read_text().split("\n", 1)[0].split()[1:9]]  # user nice system idle iowait irq softirq steal
    mem = {l.split(":")[0]: int(l.split()[1]) * 1024 for l in meminfo.read_text().splitlines() if ":" in l}
    return {"cpu_usec": (sum(ticks) - ticks[3] - ticks[4]) * 1_000_000 // os.sysconf("SC_CLK_TCK"),
            "cores": float(os.cpu_count()), "mem_used": mem["MemTotal"] - mem["MemAvailable"], "mem_limit": mem["MemTotal"]}


def cpu_percent(prev_usec: int, usec: int, seconds: float, cores: float) -> float:
    return (usec - prev_usec) / 1e6 / seconds / cores * 100


def read_net(path: Path = Path("/proc/net/dev")) -> dict:
    """Bytes received and sent by the container's interfaces (its own network namespace), loopback excluded."""
    rx = tx = 0
    for line in path.read_text().splitlines()[2:]:  # two header lines
        iface, fields = line.split(":", 1)
        if iface.strip() != "lo":
            fields = fields.split()
            rx, tx = rx + int(fields[0]), tx + int(fields[8])
    return {"rx": rx, "tx": tx}


def engine_up(health: str, timeout: float = 2) -> bool:
    try:
        return subprocess.run(health, shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=timeout).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def _gpu() -> dict | None:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=" + GPU_QUERY, "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=2, check=True).stdout
        return parse_gpu(out.splitlines()[0])  # ponytail: first GPU only, we rent one
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None


def _watch_engine(health: str, state: dict) -> None:
    # Own thread: a health check that hangs while the engine loads must not slow the samples down.
    while True:
        state["up"] = engine_up(health)
        time.sleep(1)


def _safe(read):
    # An odd box (a cgroup file missing, say) loses that panel, not the whole monitor.
    try:
        return read()
    except (OSError, ValueError, KeyError, StopIteration):
        return None


def sample(prev: tuple | None, engine: bool) -> tuple[dict, tuple]:
    """One sample, and the state the next one needs to turn counters into rates."""
    t, cg, net = time.monotonic(), _safe(read_cgroup), _safe(read_net)
    if cg is None and not in_container():  # a VM: the machine's own totals
        cg = _safe(read_machine)
    dt, prev_cg, prev_net = (t - prev[0], prev[1], prev[2]) if prev else (None, None, None)
    return {
        "gpu": _gpu(),
        "cpu": cg and {"percent": cpu_percent(prev_cg["cpu_usec"], cg["cpu_usec"], dt, cg["cores"]) if prev_cg else None,
                       "cores": cg["cores"]},
        "mem": cg and {"used": cg["mem_used"], "limit": cg["mem_limit"]},
        "net": net and {"rx_rate": (net["rx"] - prev_net["rx"]) / dt if prev_net else None,
                        "tx_rate": (net["tx"] - prev_net["tx"]) / dt if prev_net else None,
                        "rx": net["rx"], "tx": net["tx"]},
        "engine": engine,
    }, (t, cg, net)


def main(argv: list[str]) -> None:
    engine = {"up": engine_up(argv[0])}  # known before the first sample, so a ready engine never looks new
    threading.Thread(target=_watch_engine, args=(argv[0], engine), daemon=True).start()
    prev = None
    try:
        while True:
            s, prev = sample(prev, engine["up"])
            print(json.dumps(s), flush=True)
            time.sleep(1 - time.time() % 1)  # on the whole second, so samples don't drift
    except BrokenPipeError:  # the app closed the SSH connection: the tab was closed
        pass


if __name__ == "__main__":
    main(sys.argv[1:])
