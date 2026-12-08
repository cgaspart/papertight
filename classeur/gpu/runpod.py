"""Renting on RunPod through its REST API (v2): a pod we can SSH into, then read and delete it."""
from classeur.gpu.recipes import Recipe
from classeur.http import request_json

API = "https://api.runpod.io/v2"

# The engine images have no SSH server (RunPod only starts one in its own images), so the pod installs one
# with our key before starting the engine. A failed install stops the pod, which `gpu up` reports.
SSHD = ("apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server > /dev/null"
        " && mkdir -p /run/sshd /root/.ssh && printf '%s\\n' \"$PUBLIC_KEY\" > /root/.ssh/authorized_keys"
        " && chmod 700 /root/.ssh && chmod 600 /root/.ssh/authorized_keys"
        " && /usr/sbin/sshd -o PasswordAuthentication=no -o PermitRootLogin=prohibit-password")


def _auth(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}"}


def create_pod(gpu_type_id: str, recipe: Recipe, public_key: str, api_key: str, http=request_json) -> str:
    body = {"name": f"classeur-{recipe.engine}", "image": recipe.image, "gpu": {"id": gpu_type_id, "count": 1},
            "cloud": "SECURE",  # community machines may have no public IP, and our SSH tunnel needs one
            "disk": recipe.disk_gb, "ports": ["22/tcp"], "env": {"PUBLIC_KEY": public_key},
            "entrypoint": ["bash", "-c", f"{SSHD} || exit 1; ({recipe.onstart}); sleep infinity"]}
    return http("POST", f"{API}/pods", body, _auth(api_key), 60)["id"]


def get_pod(pod_id: str, api_key: str, http=request_json) -> dict:
    return http("GET", f"{API}/pods/{pod_id}", None, _auth(api_key), 30)


def delete_pod(pod_id: str, api_key: str, http=request_json) -> None:
    try:
        http("DELETE", f"{API}/pods/{pod_id}", None, _auth(api_key), 30)
    except RuntimeError as e:
        if not str(e).startswith("HTTP 404"):  # already gone is what we wanted
            raise


def ssh_address(pod: dict) -> tuple[str, int] | None:
    """(host, port) once the pod runs with direct SSH, None while it starts, an error once it can't start."""
    status = pod.get("status")
    if status in ("EXITED", "ERROR", "TERMINATED"):
        raise RuntimeError(f"The RunPod pod is {status}")
    direct = (pod.get("ssh") or {}).get("direct")
    return (direct["host"], int(direct["port"])) if status == "RUNNING" and direct else None
