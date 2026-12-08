"""The `gpu` command: rent a GPU on Vast or RunPod for an OCR engine, see what it costs, give it back.

    docker compose run --rm gpu up olmocr "RTX 4090" [--tier on-demand] [--offer vast:ID | runpod:GPU-TYPE]
    docker compose run --rm gpu status
    docker compose run --rm gpu down
"""
import argparse
import fcntl
import json
import os
import re
import secrets
import shlex
import subprocess
import time
from pathlib import Path

from classeur.gpu import ImageUnavailable, UnclearFailure, runpod, vast
from classeur.gpu.recipes import RECIPES, Recipe
from classeur.gpu.session import Session, clear_session, load_session, save_session
from classeur.gpu.tunnel import RENTAL_KEY, forget_host, ssh_run
from classeur.store import data_dir

AVOID_TTL_S = 24 * 3600               # shun a failed Vast host for 24 h so fixed hosts return
CREATED_STALL_S = 3 * 60              # fail if Vast never moves past "created"
PULL_STALL_S = 5 * 60                 # fail if a non-empty Vast pull status_msg freezes
SSH_TIMEOUT_S = 2 * 60                # sshd answers within seconds once Vast reports "running"
HEALTH_TIMEOUT_S = 30 * 60            # hard ceiling while the engine is alive and progressing
HEALTH_SSH_DROPS = 6                  # consecutive SSH failures (~1 min) while waiting on the engine
DOWNLOAD_STALL_WINDOW_S = 3 * 60      # window for measuring model/package download progress
DOWNLOAD_MIN_BYTES = 60 * 1024 * 1024 # < 60 MB in 3 min with empty VRAM = stalled download


def until(check, what: str, timeout: float, every: float = 10, sleep=time.sleep, clock=time.monotonic):
    """Calls check() until it returns something truthy and returns it; TimeoutError after `timeout` seconds."""
    end = clock() + timeout
    while not (result := check()):
        if clock() > end:
            raise TimeoutError(f"{what}: not ready after {timeout / 60:.0f} min")
        sleep(every)
    return result


def ssh_ok(s: Session, command: str, timeout: float = 60) -> bool:
    try:
        return ssh_run(s, command, timeout).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def host_cuda(nvidia_smi: str) -> float | None:
    """The highest CUDA version the host's driver supports, from nvidia-smi's header."""
    found = re.search(r"CUDA Version: (\d+\.\d+)", nvidia_smi)
    return float(found.group(1)) if found else None


def pick(offers: list, tier: str, offer_id: str | None = None):
    if offer_id:
        found = [o for o in offers if o.offer_id == offer_id]
    else:
        # RunPod community machines may have no public IP, and our SSH tunnel needs one.
        found = [o for o in offers if o.tier == tier and (o.provider != "runpod" or o.fine_print.startswith("secure"))]
    if not found:
        raise SystemExit(f"No {offer_id or tier} offer available right now")
    # Fast hosts first (vast.FAST_MBPS), then the cheapest: a slow download is the usual failed startup.
    return sorted(found, key=lambda o: (getattr(o, "inet_down", 0) < vast.FAST_MBPS, o.price_per_gpu_hr))


def cmd_up(engine: str, gpu: str, offer: str | None = None, tier: str = "interruptible", *, scan, create,
           wait_running, wait_ssh, wait_health, destroy=None, on_avoid=None, max_attempts: int = 3,
           now=time.time, auto: bool = False, name: str | None = None) -> Session:
    if load_session(name):
        raise SystemExit("A GPU is already rented. Run `gpu down` first.")
    recipe = RECIPES[engine]
    attempts = 1 if offer else max_attempts
    tried: set[str] = set()
    last_error: BaseException | None = None
    suspects: list[int] = []  # hosts whose failure may have been ours: avoided once another host starts
    for attempt in range(attempts):
        try:
            candidates = [o for o in pick(scan(gpu), tier, offer) if o.offer_id not in tried]
        except SystemExit:
            if last_error is not None:
                raise last_error
            raise
        if not candidates:
            if last_error is not None:
                raise last_error
            raise SystemExit(f"No {offer or tier} offer available right now")
        # The cheapest first. Search results lag behind rentals, so an offer someone else just took is refused
        # (HTTP 4xx, nothing rented): try the next. A pinned --offer has no next.
        offers = candidates[:5]
        for i, o in enumerate(offers):
            tried.add(o.offer_id)
            try:
                instance_id = create(o.offer_id, recipe, o.price_per_gpu_hr if o.tier == "interruptible" else None)
                break
            except RuntimeError as e:
                if i == len(offers) - 1 or not str(e).startswith("HTTP 4"):
                    raise
                print(f"{o.offer_id} was refused ({str(e)[:80]}). Trying the next offer…", flush=True)
        s = Session(provider=o.provider, engine=engine, ssh_user="root", ssh_host=None, ssh_port=22, gpu=o.gpu,
                    price_per_hr=o.price_per_gpu_hr, instance_id=instance_id, offer_id=o.offer_id,
                    tier=o.tier, created_at=now(), auto=auto)
        save_session(s, name)  # before any waiting: `gpu down` finds the rental even after a crash or Ctrl-C
        print(f"Rented {s.gpu} on {s.provider} ({s.instance_id}) at ${s.price_per_hr:.3f}/h. Waiting for it to start…",
              flush=True)
        try:
            s.ssh_host, s.ssh_port = wait_running(s)
            save_session(s, name)
            wait_ssh(s)
            s.ssh_ready_at = now()
            save_session(s, name)
            print(f"SSH is up at {s.ssh_host}:{s.ssh_port}. Waiting for {engine} to load…", flush=True)
            wait_health(s, recipe)
            s.engine_ready_at = now()
            save_session(s, name)
            if on_avoid:
                for machine in suspects:  # another host started, so those failures were the hosts'
                    on_avoid(machine)
            return s
        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as e:
            if s.provider == "vast" and s.machine_id and on_avoid and not isinstance(e, ImageUnavailable):
                if isinstance(e, UnclearFailure):
                    suspects.append(s.machine_id)
                else:
                    on_avoid(s.machine_id)
            if destroy is None:
                raise
            destroy(s)  # if this fails the session stays, so `gpu down` can still clean it up
            if s.ssh_host:
                forget_host(s)
            clear_session(name)
            last_error = e
            if attempt == attempts - 1 or isinstance(e, ImageUnavailable):  # another host would fail the same way
                raise
            print(f"{s.provider} {s.instance_id} failed ({e}). Destroyed it; trying the next offer…", flush=True)
    raise last_error  # unreachable


def cmd_status(now=time.time) -> str:
    s = load_session()
    if s is None:
        return "No GPU rented."
    hours = (now() - s.created_at) / 3600 if s.created_at else 0.0
    state = "engine ready" if s.engine_ready_at else "SSH up, engine loading" if s.ssh_ready_at else "starting"
    return (f"{s.gpu} on {s.provider} ({s.instance_id}), {s.engine}: {state}. "
            f"{hours:.2f} h so far, ${hours * s.price_per_hr:.2f} at ${s.price_per_hr:.3f}/h.")


def cmd_down(*, destroy, name: str | None = None) -> None:
    s = load_session(name)
    if s is None:
        print("No GPU rented.")
        return
    destroy(s)  # if this fails the session stays, so `gpu down` can be run again
    if s.ssh_host:
        forget_host(s)
    clear_session(name)
    print(f"Destroyed {s.provider} {s.instance_id}.")


# What the commands above are given when run for real.

def _key(name: str) -> str:
    key = os.environ.get(name)
    if not key:
        raise SystemExit(f"{name} is not set (set it in .env)")
    return key


def _public_key() -> str:
    if Path(RENTAL_KEY).is_file():
        pub = subprocess.run(["ssh-keygen", "-y", "-f", RENTAL_KEY], capture_output=True, text=True)
        if pub.returncode == 0 and pub.stdout.strip():
            return pub.stdout.strip().splitlines()[0]
    keys = subprocess.run(["ssh-add", "-L"], capture_output=True, text=True).stdout.splitlines()
    if not keys:
        raise SystemExit(f"Could not derive a public key from {RENTAL_KEY} or ssh-add -L")
    return keys[0]


def find_offers(gpu: str, tier: str, recipe: Recipe) -> list:
    # ponytail: Vast only. RunPod (runpod.py) was never rented and can't start the default engine's image; search it
    # again once its path is tried (`og.scan(1, providers={"runpod": ...})`, as before the 2026-11-23 review).
    return vast.offers(gpu, tier, recipe, avoid=avoided())


def create(offer_id: str, recipe: Recipe, bid: float | None, *, sleep=time.sleep) -> str:
    if not Path(RENTAL_KEY).is_file():  # else SSH fails on every host once it is paid for
        raise SystemExit(f"No SSH key for rentals at {RENTAL_KEY}: make a dedicated key pair (e.g. "
                         "ssh-keygen -t ed25519 -f rental_key), register its .pub on Vast and set RENTAL_SSH_KEY in .env")
    provider, name = offer_id.split(":", 1)
    if provider == "vast":
        key, label = _key("VAST_API_KEY"), f"classeur-{secrets.token_hex(4)}"
        try:
            # No registry login: it would reach the host's Docker, and the engine images are public.
            return vast.create_instance(offer_id, recipe, bid, key, label=label)
        except Exception as e:
            if isinstance(e, RuntimeError) and str(e).startswith("HTTP 4"):
                raise  # refused: nothing was rented
            raise RuntimeError(f"{e}; {_lost_rental(label, key, sleep)}") from e
    return runpod.create_pod(name, recipe, _public_key(), _key("RUNPOD_API_KEY"))


def _lost_rental(label: str, key: str, sleep) -> str:
    """Vast may have made the rental and lost only its reply, and no session holds it: find it by label, destroy it."""
    answered = False
    for attempt in range(3):
        if attempt:
            sleep(10)
        try:
            found = vast.labelled(label, key)
        except (OSError, RuntimeError):
            continue
        answered = True
        if found:
            try:
                for instance_id in found:
                    vast.destroy_instance(instance_id, key)
            except Exception as e:
                return (f"Vast made the rental anyway ({', '.join(found)}) and destroying it failed ({e}): "
                        "run `vastai destroy instance`")
            return f"destroyed the rental Vast made anyway ({', '.join(found)})"
    if answered:
        return "Vast made no rental"
    return f"could not check whether Vast made a rental: run `vastai show instances` (label {label})"


def _read_avoid(path, now_t: float, default_ttl: float = AVOID_TTL_S) -> dict[str, float]:
    if not path.exists():
        return {}
    raw = json.loads(path.read_text())
    if isinstance(raw, list):  # legacy format from before TTL expiry
        return {str(int(m)): now_t + default_ttl for m in raw}
    return {str(int(m)): float(exp) for m, exp in raw.items() if float(exp) > now_t}


def avoided(*, now=time.time) -> list[int]:
    return sorted(int(m) for m in _read_avoid(data_dir() / "vast-avoid.json", now()))


def avoid(machine_id: int, *, ttl: float = AVOID_TTL_S, now=time.time) -> None:
    path = data_dir() / "vast-avoid.json"
    lock = data_dir() / "vast-avoid.lock"
    tmp = data_dir() / f"vast-avoid.{os.getpid()}.tmp"
    with lock.open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        now_t = now()
        entries = _read_avoid(path, now_t, ttl)
        key = str(int(machine_id))
        entries[key] = max(entries.get(key, 0.0), now_t + ttl)
        tmp.write_text(json.dumps(dict(sorted(entries.items(), key=lambda kv: int(kv[0])))))
        os.replace(tmp, path)


def wait_running(s: Session, *, clock=time.monotonic) -> tuple[str, int]:
    recipe = RECIPES[s.engine]
    if s.provider == "vast":
        seen = {}
        last_progress = (None, None, clock())

        def running():
            nonlocal last_progress
            if (instance := vast.get_instance(s.instance_id, _key("VAST_API_KEY"))) is None:
                return None  # Vast's API didn't answer: no news about the host
            seen.update(instance)
            if seen.get("machine_id"):
                s.machine_id = int(seen["machine_id"])
            addr = vast.ssh_address(seen)
            if addr is not None:
                return addr
            now_t = clock()
            status, msg = seen.get("actual_status"), (seen.get("status_msg") or "").strip()
            if (status, msg) != last_progress[:2]:
                last_progress = (status, msg, now_t)
            elapsed = now_t - last_progress[2]
            if status in (None, "", "created") and elapsed >= CREATED_STALL_S:
                raise TimeoutError(f"the Vast instance: stuck at {status or 'creating'} for {elapsed / 60:.0f} min")
            if msg and elapsed >= PULL_STALL_S:
                raise TimeoutError(f"the Vast instance: pull stalled for {elapsed / 60:.0f} min ({msg[:120]})")
            return None

        try:
            return until(running, "the Vast instance", recipe.running_timeout_s)
        except (ImageUnavailable, UnclearFailure):  # not proof against this host: `cmd_up` decides
            raise
        except (RuntimeError, TimeoutError):  # offline, can't start containers, or stalled: avoid it
            if seen.get("machine_id"):
                avoid(seen["machine_id"])
            raise
    return until(lambda: runpod.ssh_address(runpod.get_pod(s.instance_id, _key("RUNPOD_API_KEY"))),
                 "the RunPod pod", recipe.running_timeout_s)


def _check_vast_alive(s: Session) -> None:
    if s.provider != "vast" or not os.environ.get("VAST_API_KEY"):
        return
    try:
        inst = vast.get_instance(s.instance_id, _key("VAST_API_KEY"))
    except RuntimeError:
        return  # Vast refused the question; let the SSH probe decide
    if inst is not None:  # None: Vast's API didn't answer
        vast.ssh_address(inst)


def wait_ssh(s: Session, *, ssh=ssh_run, check_alive=_check_vast_alive) -> None:
    def probe():
        if check_alive is not None:
            check_alive(s)
        try:
            ran = ssh(s, "true", 20)
        except subprocess.TimeoutExpired:
            return False
        if ran.returncode == 0:
            return True
        err = (ran.stderr or "").strip()
        if "REMOTE HOST IDENTIFICATION HAS CHANGED" in err or "Host key verification failed" in err:
            raise RuntimeError(f"SSH host key error on {s.ssh_host}:{s.ssh_port}: {err[:200]}")
        return False

    until(probe, "SSH", SSH_TIMEOUT_S)
    # Vast offers are filtered on the driver; RunPod's API can't be, so its host is checked here.
    recipe = RECIPES[s.engine]
    cuda = host_cuda(ssh(s, "nvidia-smi", 30).stdout)
    if cuda is not None and cuda < recipe.min_cuda:
        raise RuntimeError(f"This host's driver supports CUDA {cuda}, and {s.engine} needs {recipe.min_cuda}")
    if recipe.preflight_url:
        ran = ssh(s, f"curl -sSfIL --max-time 10 {shlex.quote(recipe.preflight_url)} -o /dev/null", 20)
        if ran.returncode != 0:
            err = ((ran.stderr or "").strip().splitlines() or [""])[-1][:160]
            raise RuntimeError(f"This host cannot reach {recipe.preflight_url}: {err}")


def _health_probe(recipe: Recipe) -> str:
    rx = ("awk 'NR>2 { sub(/^ +/, \"\"); split($0, a, \":\"); "
          "if (a[1] != \"lo\") { split(a[2], b, \" \"); s += b[1] } } "
          "END { printf \"%.0f\\n\", s+0 }' /proc/net/dev 2>/dev/null")
    vram = "nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>/dev/null | head -n1 | tr -dc '0-9'"
    return (
        f"if {recipe.health}; then echo READY; "
        "elif [ -f /root/engine.exit ]; then echo \"DEAD exit $(cat /root/engine.exit)\"; tail -n 20 /root/engine.log 2>/dev/null; "
        "elif [ -f /root/engine.pid ] && ! kill -0 \"$(cat /root/engine.pid)\" 2>/dev/null; then "
        "echo 'DEAD signal'; tail -n 20 /root/engine.log 2>/dev/null; "
        f"else rx=$({rx}); vram=$({vram}); echo \"LOADING ${{rx:-0}} ${{vram:-0}}\"; fi"
    )


def wait_health(s: Session, recipe: Recipe, *, ssh=ssh_run, clock=time.monotonic) -> None:
    probe_cmd = _health_probe(recipe)
    ssh_drops = 0
    rx_samples: list[tuple[float, int]] = []

    def check():
        nonlocal ssh_drops
        try:
            ran = ssh(s, probe_cmd, 30)
        except subprocess.TimeoutExpired:
            ran = None
        if ran is None or ran.returncode != 0:
            ssh_drops += 1
            if ssh_drops >= HEALTH_SSH_DROPS:
                raise RuntimeError(f"Lost SSH to {s.ssh_host} while waiting for {recipe.engine}")
            return False
        ssh_drops = 0
        lines = (ran.stdout or "").splitlines()
        first = lines[0].strip() if lines else ""
        if first == "READY":
            return True
        if first.startswith("DEAD"):
            tail = "\n".join(lines[1:]).strip()
            detail = f": {tail[-400:]}" if tail else ""
            # Our recipe or image, or the host's GPU: only another host starting will tell.
            why = first.removeprefix("DEAD ").strip()
            raise UnclearFailure(f"The {recipe.engine} engine died at startup ({why}){detail}")
        if first.startswith("LOADING") and recipe.downloads_at_start:
            parts = first.split()
            rx = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            vram = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            if vram >= 500:
                rx_samples.clear()  # weights are in VRAM; now loading or compiling on GPU
            elif rx is not None:
                now_t = clock()
                rx_samples.append((now_t, rx))
                if now_t - rx_samples[0][0] >= DOWNLOAD_STALL_WINDOW_S:
                    while len(rx_samples) > 1 and now_t - rx_samples[1][0] >= DOWNLOAD_STALL_WINDOW_S:
                        rx_samples.pop(0)
                    dt, gained = now_t - rx_samples[0][0], rx - rx_samples[0][1]
                    if gained < DOWNLOAD_MIN_BYTES:
                        raise RuntimeError(
                            f"The {recipe.engine} engine download stalled ({gained / 1e6:.1f} MB in {dt / 60:.1f} min)")
        return False

    try:
        until(check, f"the {recipe.engine} engine", recipe.health_timeout_s)
    except TimeoutError as e:  # alive but never answering: a slow host, or our engine stuck
        raise UnclearFailure(str(e)) from e


def destroy(s: Session) -> None:
    if s.provider == "vast":
        vast.destroy_instance(s.instance_id, _key("VAST_API_KEY"))
    else:
        runpod.delete_pod(s.instance_id, _key("RUNPOD_API_KEY"))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="gpu", description="Rent a GPU on Vast or RunPod for OCR, and give it back.")
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("up", help="rent the cheapest matching GPU and start the engine on it")
    up.add_argument("engine", choices=sorted(RECIPES))
    up.add_argument("gpu", help='GPU type, e.g. "RTX 4090"')
    up.add_argument("--tier", choices=["interruptible", "on-demand"], default="interruptible",
                    help="interruptible is cheaper but can be outbid (Vast only; RunPod is on-demand)")
    up.add_argument("--offer", help="rent this exact offer: vast:ID or runpod:GPU-TYPE")
    up.add_argument("--max-price", type=float, help="never rent above this many USD per GPU-hour")
    sub.add_parser("status", help="what is rented, for how long, and what it has cost")
    sub.add_parser("down", help="destroy the rented GPU")
    bench = sub.add_parser("bench", help="time the rented engine on generated scans, on the GPU itself, and record it")
    bench.add_argument("--pages", type=int, default=60)
    bench.add_argument("--concurrency", type=int, default=8)
    bench.add_argument("--warmup", type=int, default=4)
    sub.add_parser("accuracy", help="score the rented engine on your documents (data/bench/answers.json)")
    sub.add_parser("report", help="every recorded run: speed, $/1k pages, $/burst, startup, GPU memory, accuracy")
    args = parser.parse_args(argv)
    if args.command == "up":
        recipe = RECIPES[args.engine]
        try:
            s = cmd_up(args.engine, args.gpu, args.offer, args.tier,
                       scan=lambda gpu: [o for o in find_offers(gpu, args.tier, recipe)
                                         if args.max_price is None or o.price_per_gpu_hr <= args.max_price],
                       create=create, destroy=destroy, on_avoid=avoid,
                       wait_running=wait_running, wait_ssh=wait_ssh, wait_health=wait_health)
        except Exception as e:  # whatever went wrong, say whether something is still rented
            left = "The rental is still running: `gpu down` destroys it." if load_session() else "Nothing was rented."
            raise SystemExit(f"{e}\n{left}") from e
        print(f"{s.engine} is ready on {s.gpu} ({s.provider}) at ${s.price_per_hr:.3f}/h. "
              "Run `gpu down` when you are done.")
    elif args.command == "status":
        print(cmd_status())
    elif args.command == "down":
        cmd_down(destroy=destroy)
    else:
        from classeur.db import apply_schema, connect_admin
        from classeur.gpu.bench import report_rows, report_table, run_accuracy, run_bench
        from classeur.store import data_dir

        with connect_admin(team=1) as conn:
            apply_schema(conn)  # ocr_runs may be newer than the running app and workers
            if args.command == "report":
                print(report_table(report_rows(conn)))
                return
            s = load_session()
            if s is None or not s.engine_ready_at:
                raise SystemExit("No GPU is ready: run `gpu up` first")
            if args.command == "bench":
                row = run_bench(conn, s, pages=args.pages, concurrency=args.concurrency, warmup=args.warmup)
            else:
                key = data_dir() / "bench" / "answers.json"
                if not key.exists():
                    raise SystemExit(f"No answer key at {key}: Task 10 drafts it with you")
                row = run_accuracy(conn, s, json.loads(key.read_text()))
            print(report_table([row]))


if __name__ == "__main__":
    main()
