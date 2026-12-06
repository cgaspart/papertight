"""Runs ON the GPU machine (standard library only): sends request bodies to the engine and times them, so the
network between your Mac and the GPU never counts.

    python3 bench_runner.py --url http://127.0.0.1:8000/v1/chat/completions --dir /root/bench \
        --concurrency 8 --warmup 4 --out /root/bench-result.json
"""
import argparse
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def _post(url: str, body: bytes, timeout: float) -> bytes:
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def run(url: str, bodies: list[bytes], concurrency: int, warmup: int, post=None, timeout: float = 600) -> dict:
    post = post or (lambda u, b: _post(u, b, timeout))
    for body in bodies[:warmup]:  # loads the model and compiles kernels; not timed
        try:
            post(url, body)
        except Exception:
            pass  # a broken engine shows up as failures in the timed part

    def timed(body: bytes) -> float:
        started = time.monotonic()
        post(url, body)
        return time.monotonic() - started

    latencies, failures = [], 0
    started = time.monotonic()
    with ThreadPoolExecutor(concurrency) as pool:
        for future in [pool.submit(timed, body) for body in bodies[warmup:]]:
            try:
                latencies.append(future.result())
            except Exception:
                failures += 1
    return {"pages": len(bodies[warmup:]), "seconds": time.monotonic() - started, "failures": failures,
            "latencies": latencies}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--dir", required=True, help="one JSON request body per page, read in name order")
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--warmup", type=int, default=4)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    bodies = [f.read_bytes() for f in sorted(Path(args.dir).glob("*.json"))]
    Path(args.out).write_text(json.dumps(run(args.url, bodies, args.concurrency, args.warmup)))


if __name__ == "__main__":
    main()
