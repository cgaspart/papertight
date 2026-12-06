"""Renting on Vast through its REST API: offers that can run our image, then create, read and destroy."""
import re
from dataclasses import asdict, dataclass

from opengpu import vast as og  # openGPU's Vast search: its URL, GPU names and offer parser

from classeur.gpu import ImageUnavailable, UnclearFailure
from classeur.gpu.recipes import Recipe
from classeur.http import request_json

API = "https://console.vast.ai/api/v0"
API_V1 = "https://console.vast.ai/api/v1"
# What a host's Docker says when our container can't start, by whose fault it is. Checked in this order: a refused
# image also starts with "Error response from daemon".
IMAGE_REFUSED = re.compile(r"pull access denied|manifest (?:unknown|\S+ not found)|unauthorized|denied: |"
                           r"invalid reference format", re.I)
HOST_BROKEN = re.compile(r"oci runtime|unresolvable cdi|cdi device|nvidia-container|no space left on device|"
                         r"failed to create (?:task|shim)|docker_build\(\)\s+error", re.I)
DOWNLOAD_FAILED = re.compile(r"error response from daemon|error pulling image", re.I)  # host's network, or registry


# Hosts that download at least this fast are rented first, cheapest first among them; slower ones (down to the search's
# 500 Mbps floor) only once those are taken. The reader image is 11.7 GB: on 2026-11-27, 4 of 6 failed rentals were
# hosts still downloading it, and a hard 1,000 floor would have left 14 offers under $0.60/h instead of 36.
FAST_MBPS = 1000


@dataclass(frozen=True)
class Offer(og.Offer):
    inet_down: float = 0.0  # Mbps, as the host advertises it


def _auth(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}"}


# The model comes from huggingface.co inside the rental, which Vast bills per GB at the host's rate ($0.003–0.052/GB
# seen on our invoices); pulling the image itself is free. Capped, a 20 GB model costs at most $0.10 to fetch.
MAX_DOWNLOAD_USD_PER_GB = 0.005


def offers(gpu: str, tier: str, recipe: Recipe, http=request_json, *, avoid=()) -> list:
    """The cheapest one-GPU offers whose driver and disk can run the recipe, as openGPU Offers."""
    # openGPU's offers carry no CUDA version, so this is its search plus the driver and disk filters.
    body = {"verified": {"eq": True}, "external": {"eq": False}, "rentable": {"eq": True}, "rented": {"eq": False},
            "num_gpus": {"eq": 1}, "gpu_name": {"in": og.gpu_names(gpu)}, "type": og.SEARCH_TYPE[tier],
            "cuda_max_good": {"gte": recipe.min_cuda}, "disk_space": {"gte": recipe.disk_gb},
            # Hosts that stay up and download the model fast: a cheap slow one costs more in startup.
            "reliability2": {"gte": 0.98}, "inet_down": {"gte": 500},
            "allocated_storage": recipe.disk_gb, "order": [["dph_total", "asc"]], "limit": 64}
    if recipe.downloads_at_start:
        body["inet_down_cost"] = {"lte": MAX_DOWNLOAD_USD_PER_GB}
    if avoid:  # machines that failed to start for us
        body["machine_id"] = {"notin": sorted(avoid)}
    # Mainland China reaches huggingface.co slowly or not at all, and every engine downloads its model from there.
    found = [o for o in http("POST", og.URL, body, {}, 30)["offers"]
             if (o.get("geolocation") or "").rsplit(",", 1)[-1].strip() != "CN"]
    speed = {f"vast:{o['id']}": float(o.get("inet_down") or 0) for o in found}
    return [Offer(**asdict(o), inet_down=speed[o.offer_id]) for o in og.parse(found, tier)]


def create_instance(offer_id: str, recipe: Recipe, bid: float | None, api_key: str, http=request_json, *,
                    label: str | None = None) -> str:
    body = {"client_id": "me", "image": recipe.image, "disk": recipe.disk_gb, "runtype": "ssh",
            "onstart": recipe.onstart}
    if bid is not None:
        body["price"] = bid  # interruptible: our bid per hour; on-demand sends none
    if label:
        body["label"] = label  # finds the rental if Vast's reply is lost
    reply = http("PUT", f"{API}/asks/{offer_id.removeprefix('vast:')}/", body, _auth(api_key), 30)
    return str(reply["new_contract"])


def labelled(label: str, api_key: str, http=request_json) -> list[str]:
    """Our instances that carry `label`."""
    # Vast retired the v0 list (HTTP 410, seen 2026-11-27); the one-instance v0 path still answers.
    instances = http("GET", f"{API_V1}/instances/", None, _auth(api_key), 30).get("instances") or []
    return [str(i["id"]) for i in instances if i.get("label") == label]


def get_instance(instance_id: str, api_key: str, http=request_json) -> dict | None:
    """The instance as Vast sees it, or None when Vast's API doesn't answer (network, timeout, HTTP 5xx): that says
    nothing about the host, so ask again later."""
    try:
        return http("GET", f"{API}/instances/{instance_id}/?owner=me", None, _auth(api_key), 30).get("instances") or {}
    except OSError:
        return None
    except RuntimeError as e:
        if str(e).startswith("HTTP 5"):
            return None
        raise


def destroy_instance(instance_id: str, api_key: str, http=request_json) -> None:
    try:
        http("DELETE", f"{API}/instances/{instance_id}/", {}, _auth(api_key), 30)
    except RuntimeError as e:
        if not str(e).startswith("HTTP 404"):  # already gone is what we wanted
            raise


def ssh_address(instance: dict) -> tuple[str, int] | None:
    """(host, port) once the instance runs, None while it starts, an error once it can't start."""
    status = instance.get("actual_status")
    if status in ("exited", "unknown", "offline"):
        raise RuntimeError(f"The Vast instance is {status}")
    if status == "running" and instance.get("ssh_host") and instance.get("ssh_port"):
        return instance["ssh_host"], int(instance["ssh_port"])
    message = (instance.get("status_msg") or "")[:200]
    if IMAGE_REFUSED.search(message):
        raise ImageUnavailable(f"Vast could not pull the engine image, and no host would: {message}")
    if HOST_BROKEN.search(message):
        raise RuntimeError(f"The Vast host could not start the container: {message}")
    if DOWNLOAD_FAILED.search(message):
        raise UnclearFailure(f"The Vast host could not start the container: {message}")
    return None
