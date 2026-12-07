"""Check the local embedding container against Harrier's reference SentenceTransformer implementation."""
import math
import os
import re
import sys
import time

import httpx
from psycopg import Connection

from classeur.db import connect_admin

MODEL = "microsoft/harrier-oss-v1-0.6b"
MIN_COSINE = 0.999
_SHA_RE = re.compile(r"\b([0-9a-f]{40})\b")


def mean_cosine(a: list[list[float]], b: list[list[float]]) -> float:
    if not a or len(a) != len(b):
        raise ValueError("need two non-empty vector lists of the same length")
    total = 0.0
    for u, v in zip(a, b, strict=True):
        dot = sum(x * y for x, y in zip(u, v, strict=True))
        nu = math.sqrt(sum(x * x for x in u))
        nv = math.sqrt(sum(y * y for y in v))
        total += dot / (nu * nv) if nu and nv else 0.0
    return total / len(a)


def sample_texts(conn: Connection, n: int = 100) -> list[str]:
    """Distinct, non-empty entity names and fact values from memory A, up to `n`."""
    rows = conn.execute(
        """select text from (
             select distinct btrim(name) as text from entities where name is not null and btrim(name) <> ''
             union
             select distinct btrim(value) as text from facts where value is not null and btrim(value) <> ''
           ) t
           order by text
           limit %s""",
        [n],
    ).fetchall()
    return [r["text"] for r in rows]


def server_revision(base_url: str) -> tuple[str, str | None]:
    """Returns (backend label, pinned HF revision sha) from TEI (/info) or llama-server (/props)."""
    with httpx.Client(timeout=30) as client:
        info = client.get(f"{base_url}/info")
        if info.status_code == 200:
            return "TEI", info.json().get("model_sha")
        props = client.get(f"{base_url}/props")
        props.raise_for_status()
        match = _SHA_RE.search(props.json().get("model_path") or "")
        return "llama.cpp", (match.group(1) if match else None)


def _context_overflow(response: httpx.Response) -> tuple[int, int] | None:
    """Returns (prompt_tokens, n_ctx) when llama-server rejects an input for exceeding its context window."""
    if response.status_code != 400:
        return None
    try:
        err = response.json().get("error")
    except ValueError:
        return None
    if not isinstance(err, dict):
        return None
    if err.get("type") != "exceed_context_size_error" and "exceeds the available context size" not in str(err.get("message") or ""):
        return None
    prompt, ctx = err.get("n_prompt_tokens"), err.get("n_ctx")
    if isinstance(prompt, int) and isinstance(ctx, int) and prompt > ctx > 0:
        return prompt, ctx
    return (0, 0)


def _post_batch(client: httpx.Client, url: str, batch: list[str]) -> list[list[float]]:
    r = client.post(url, json={"model": "harrier", "input": batch})
    if r.status_code < 400:
        data = sorted(r.json()["data"], key=lambda item: item["index"])
        return [item["embedding"] for item in data]
    overflow = _context_overflow(r)
    if overflow is None:
        r.raise_for_status()
    if len(batch) > 1:
        # One dense element (e.g. digits/HTML table) exceeded n_ctx: isolate it so the rest of the batch stays uncut.
        return [_post_batch(client, url, [item])[0] for item in batch]
    text = batch[0]
    for _ in range(8):
        prompt, ctx = overflow
        new_len = min(len(text) - 1, max(1, int(len(text) * (ctx / prompt) * 0.90))) if prompt > ctx > 0 else max(1, len(text) // 2)
        if new_len >= len(text):
            break
        text = text[:new_len]
        r = client.post(url, json={"model": "harrier", "input": [text]})
        if r.status_code < 400:
            return [r.json()["data"][0]["embedding"]]
        overflow = _context_overflow(r)
        if overflow is None:
            break
    r.raise_for_status()
    raise AssertionError("unreachable")


def embed_server(base_url: str, texts: list[str], *, batch_size: int | None = None,
                 timeout: float = 300) -> list[list[float]]:
    if not texts:
        return []
    size = batch_size or len(texts)
    url = f"{base_url}/v1/embeddings"
    vectors: list[list[float]] = []
    with httpx.Client(timeout=timeout) as client:
        for i in range(0, len(texts), size):
            vectors.extend(_post_batch(client, url, texts[i:i + size]))
    return vectors


def embed_reference(texts: list[str], revision: str | None) -> list[list[float]]:
    import torch
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError:
        raise SystemExit("The reference embedding needs sentence-transformers: pip install sentence-transformers") from None

    model = SentenceTransformer(MODEL, revision=revision, device="cpu", model_kwargs={"dtype": torch.float32})
    return model.encode(texts, convert_to_numpy=True).tolist()


def main() -> int:
    base_url = os.environ.get("EMBED_URL", "http://embed").rstrip("/")
    backend, model_sha = server_revision(base_url)

    with connect_admin(team=1) as conn:
        texts = sample_texts(conn)
    if not texts:
        print("No entity names or facts to check.", file=sys.stderr)
        return 1

    t0 = time.perf_counter()
    served = embed_server(base_url, texts)
    served_s = time.perf_counter() - t0

    t0 = time.perf_counter()
    ref = embed_reference(texts, model_sha)
    ref_s = time.perf_counter() - t0

    score = mean_cosine(served, ref)
    worst = min(mean_cosine([u], [v]) for u, v in zip(served, ref, strict=True))
    print(f"mean cosine {score:.4f} (min {worst:.4f}) over {len(texts)} texts · {backend} {served_s:.1f} s · reference {ref_s:.1f} s")
    return 0 if score >= MIN_COSINE else 1


if __name__ == "__main__":
    raise SystemExit(main())
