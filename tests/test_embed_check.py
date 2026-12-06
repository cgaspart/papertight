import httpx
import pytest

from classeur.embed_check import embed_server, mean_cosine, sample_texts


def test_embed_server_isolates_and_shrinks_context_overflow_in_batch(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        batch = request.read()
        import json
        items = json.loads(batch)["input"]
        seen.append([len(x) for x in items])
        for item in items:
            # Simulate dense digits tokenizing at 0.8 tokens/char against n_ctx=4096.
            tokens = int(len(item) * 0.8) + 1
            if tokens > 4096:
                return httpx.Response(400, json={"error": {
                    "code": 400,
                    "type": "exceed_context_size_error",
                    "message": f"request ({tokens} tokens) exceeds the available context size (4096 tokens)",
                    "n_prompt_tokens": tokens,
                    "n_ctx": 4096,
                }})
        return httpx.Response(200, json={"data": [
            {"index": i, "embedding": [float(len(item))]} for i, item in enumerate(items)
        ]})

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))

    vecs = embed_server("http://embed", ["short", "1234567890" * 600, "also short"], batch_size=32)
    assert len(vecs) == 3
    assert vecs[0] == [5.0] and vecs[2] == [10.0]
    assert 4000 <= vecs[1][0] <= 5119  # shrunk proportionally from 6000 to fit inside 4096 tokens
    assert seen[0] == [5, 6000, 10]  # tried batch first, then isolated single items
    assert seen[1] == [5] and seen[-1] == [10]


def test_embed_server_reraises_non_overflow_400(monkeypatch):
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(
        transport=httpx.MockTransport(lambda req: httpx.Response(400, json={"error": {"message": "bad json"}})), **kw
    ))
    with pytest.raises(httpx.HTTPStatusError):
        embed_server("http://embed", ["ok"])


def test_mean_cosine_ignores_length_and_compares_direction():
    assert mean_cosine([[1, 0], [0, 2]], [[3, 0], [0, 1]]) == pytest.approx(1.0)
    assert mean_cosine([[1, 0]], [[0, 1]]) == pytest.approx(0.0)
    assert mean_cosine([[1, 0], [1, 0]], [[1, 0], [-1, 0]]) == pytest.approx(0.0)


def test_sample_texts_are_memory_a_names_and_facts(conn):
    lumen = conn.execute(
        "insert into entities (kind, name) values ('company', 'Lumen Studio SAS') returning id"
    ).fetchone()["id"]
    conn.execute("insert into entities (kind, name) values ('person', 'Jason Martin')")
    conn.execute("insert into entities (kind, name) values ('company', 'Lumen Studio SAS')")  # duplicate
    conn.execute("insert into entities (kind, name) values ('company', '   ')")  # blank
    conn.execute(
        "insert into facts (subject, predicate, value) values (%s, 'callback', 'Call back on 2026-11-24')", [lumen]
    )
    conn.execute("insert into facts (subject, predicate, value) values (%s, 'note', null)", [lumen])
    conn.execute("insert into facts (subject, predicate, value) values (%s, 'note', '')", [lumen])
    assert sorted(sample_texts(conn)) == ["Call back on 2026-11-24", "Jason Martin", "Lumen Studio SAS"]
    assert len(sample_texts(conn, n=2)) == 2
