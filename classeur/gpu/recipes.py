"""How each OCR engine is started on a rented GPU. Verified on Vast RTX 4090s on 2026-11-21 (Task 1 spike);
RunPod reuses `onstart` behind an SSH server bootstrap (Task 6), unverified until its first rental."""
import os
import shlex
from dataclasses import dataclass


@dataclass(frozen=True)
class Recipe:
    engine: str        # "olmocr" | "paddleocr-vl"
    image: str         # pinned tag
    disk_gb: int
    port: int          # engine HTTP port on the GPU host (bound to 127.0.0.1)
    path: str          # request path
    onstart: str       # runs in the container (Vast runtype "ssh", RunPod start command): starts the server in the background
    health: str        # shell run on the host; exits 0 once the server answers
    min_cuda: float = 13.0             # host driver CUDA version the image needs
    running_timeout_s: int = 8 * 60    # max wait for the host to pull the image and start the container
    health_timeout_s: int = 30 * 60    # hard ceiling while the engine is alive and progressing
    preflight_url: str | None = "https://huggingface.co/"  # must be reachable before waiting on weights
    downloads_at_start: bool = True    # False for pre-built images with weights baked in (skips download-stall check)
    embed_port: int | None = None      # the image's embedder (docker/paddleocr-vl-embed), on 127.0.0.1 like the engine


OLMOCR_IMAGE = "vllm/vllm-openai:v0.34.0"  # CUDA 13.0
OLMOCR_ARGS = "allenai/olmOCR-2-7B-1025-FP8 --max-model-len 16384"
# LightOnOCR-3 (Task 7c) on the same vLLM image, flags from its model card. Unverified until its first rental.
LIGHTON_MODELS = {"lightonocr-3-4b": "lightonai/LightOnOCR-3-4B", "lightonocr-3-0.8b": "lightonai/LightOnOCR-3-0.8B"}
LIGHTON_ARGS = "--trust-remote-code --default-chat-template-kwargs '{\"enable_thinking\": false}' --max-model-len 16384"

# PaddleOCR-VL 1.8 + vLLM + serving deps + model weights, baked in. Put together by hand on a Vast machine from the
# steps in docker/paddleocr-vl/Dockerfile, which hasn't been built yet: Baidu's base image plus 4 layers.
# Pinned by digest: a tag can be pushed over. GitHub lists this as the image's only version (2026-11-22 17:46 UTC).
# The embedder layer on top (docker/paddleocr-vl-embed): that image, unchanged,
# was sha256:3750b1abf4acc6baae319b86691b0c495121306a8a411b86299d394deac93388. 13.0 GB compressed (11.7 before).
PADDLE_IMAGE = os.environ.get(
    "GPU_PADDLE_IMAGE",
    "ghcr.io/cgaspart/paddleocr-vl:paddleocr3.8-nvidia-gpu-v1-embed-b12648"
    "@sha256:37ccc2ff71f7c47dbdf60f8863d590e3435ae90135429ce23d208804381e1f7e",
)


def _background(script: str) -> str:
    """Starts `script` detached, recording its PID and exit code so `wait_health` catches an early crash at once."""
    wrapped = (f"rm -f /root/engine.exit; echo $$ > /root/engine.pid; ({script}); "
               "rc=$?; echo $rc > /root/engine.exit; exit $rc")
    return f"nohup sh -c {shlex.quote(wrapped)} > /root/engine.log 2>&1 &"


def _until_either_exits(a: str, b: str) -> str:
    """Shell that waits while both processes live, then stops both and fails. PaddleX goes on answering /docs with
    its VLM dead, so taking both down is how the worker's health check sees a broken engine."""
    return (f'while kill -0 "${a}" 2>/dev/null && kill -0 "${b}" 2>/dev/null; do sleep 2; done; '
            f'kill "${a}" "${b}" 2>/dev/null; exit 1')


EMBED_PORT = 8081
# The embedder: production's llama.cpp build and Harrier file, the CPU server's flags, every layer on the GPU (~1.6 GB).
# Started first, so it holds its memory before vLLM sizes itself. Not part of the reader's health or of
# _until_either_exits: a broken embedder only means this GPU does not embed (ocr_worker.gpu_embedder checks it).
_EMBEDDER = ("if [ -x /opt/llama/llama-server ]; then "
             "LD_LIBRARY_PATH=/opt/llama/lib:$LD_LIBRARY_PATH nohup /opt/llama/llama-server "
             "-m /opt/llama/harrier-q8_0.gguf --embeddings --pooling last --host 127.0.0.1 "
             f"--port {EMBED_PORT} -c 4096 -b 4096 -ub 4096 -ngl 99 > /root/embed.log 2>&1 & "
             f"for i in $(seq 60); do curl -sf -o /dev/null http://127.0.0.1:{EMBED_PORT}/health && break; sleep 1; done; "
             "fi")


def _paddle_script(host: str) -> str:
    """One container: the embedder on :8081, then VLM behind vLLM on :8118 + PaddleOCR-VL-1.8 serving on :8080 (all
    deps & weights baked in)."""
    env = ("export PADDLE_PDX_CACHE_HOME=/opt/paddle-cache/paddlex "
           "HF_HOME=/opt/paddle-cache/huggingface "
           "HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True")
    vlm = ("nohup /opt/genai/bin/python /usr/local/bin/paddlex_genai_server --model_name PaddleOCR-VL-1.8-0.9B "
           "--host 127.0.0.1 --port 8118 --backend vllm > /root/vlm.log 2>&1 & VLM_PID=$!")
    wait_vlm = ("until curl -sf -o /dev/null http://127.0.0.1:8118/v1/models; do "
                "kill -0 \"$VLM_PID\" 2>/dev/null || "
                "{ echo 'vlm exited:' >&2; tail -n 20 /root/vlm.log >&2; exit 1; }; sleep 2; done")
    serve = f"paddlex --serve --pipeline /root/paddleocr-vl.yaml --host {host} --port 8080 & SERVE_PID=$!"
    return f"{_EMBEDDER}; {env}; {vlm}; {wait_vlm}; {serve}; {_until_either_exits('VLM_PID', 'SERVE_PID')}"


RECIPES: dict[str, Recipe] = {
    "olmocr": Recipe(
        engine="olmocr",
        image=OLMOCR_IMAGE,
        disk_gb=60,
        port=8000,
        path="/v1/chat/completions",
        onstart=_background(f"export PATH=/usr/local/bin:$PATH; exec vllm serve {OLMOCR_ARGS} --host 127.0.0.1 --port 8000"),
        health="curl -sf -o /dev/null http://127.0.0.1:8000/v1/models",
    ),
    "paddleocr-vl": Recipe(
        engine="paddleocr-vl",
        image=PADDLE_IMAGE,
        disk_gb=80,
        port=8080,
        path="/layout-parsing",
        onstart=_background(_paddle_script("127.0.0.1")),
        health="curl -sf -o /dev/null http://127.0.0.1:8080/docs",
        running_timeout_s=12 * 60,
        health_timeout_s=10 * 60,
        preflight_url=None,
        downloads_at_start=False,
        embed_port=EMBED_PORT,
    ),
    **{engine: Recipe(
        engine=engine,
        image=OLMOCR_IMAGE,
        disk_gb=40,
        port=8000,
        path="/v1/chat/completions",
        onstart=_background(f"export PATH=/usr/local/bin:$PATH; exec vllm serve {model} {LIGHTON_ARGS} --host 127.0.0.1 --port 8000"),
        health="curl -sf -o /dev/null http://127.0.0.1:8000/v1/models",
    ) for engine, model in LIGHTON_MODELS.items()},
}
