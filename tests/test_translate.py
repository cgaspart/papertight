"""Bilingual localization: extraction-time EN/FR fast path, on-demand LLM translation cached in Postgres,
surviving resolve_all(), team RLS isolation, and graceful fallback when OpenRouter is unavailable."""
import json
import re
from datetime import date, timedelta
from pathlib import Path

from classeur import translate
from classeur.identity import save_me
from classeur.resolve import resolve_all
from tests.helpers import ME, answer_party, extracted

TODAY = date.today()


def _reply(payload: dict) -> dict:
    return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload, ensure_ascii=False)}}]}


def _bilingual_contract():
    soon = (TODAY + timedelta(days=14)).isoformat()
    return {
        "type": "contract",
        "occurred_at": TODAY.isoformat(),
        "summary": "AppleCare+ coverage for 16-inch MacBook Pro.",
        "summary_fr": "Couverture AppleCare+ pour MacBook Pro 16 pouces.",
        "parties": [
            answer_party({"name": "Apple"}, "seller", 1),
            answer_party({"name": "Atelier Exemple SARL"}, "buyer", 2),
        ],
        "amounts": None,
        "fields": {},
        "links": [],
        "bank_lines": [],
        "facts": [{
            "subject": "Apple",
            "predicate": "warranty_ends",
            "object": "Atelier Exemple SARL",
            "title": "AppleCare+ coverage ends",
            "description": "Hardware coverage for 16-inch MacBook Pro expires.",
            "fr": {
                "title": "Fin de la couverture AppleCare+",
                "description": "La couverture matérielle du MacBook Pro 16 pouces prend fin.",
            },
            "happens_at": soon,
            "ref": 3,
        }],
    }


def _legacy_contract(doc_type: str = "contract"):
    soon = (TODAY + timedelta(days=20)).isoformat()
    return {
        "type": doc_type,
        "occurred_at": TODAY.isoformat(),
        "summary": "AppleCare+ coverage for 16-inch MacBook Pro.",
        "parties": [
            answer_party({"name": "Apple"}, "seller", 1),
            answer_party({"name": "Atelier Exemple SARL"}, "buyer", 2),
        ],
        "amounts": None,
        "fields": {},
        "links": [],
        "bank_lines": [],
        "facts": [{
            "subject": "Apple",
            "predicate": "warranty_ends",
            "object": "Atelier Exemple SARL",
            "value": "2029-05-12",
            "happens_at": soon,
            "ref": 3,
        }],
    }


def test_extraction_time_translations_serve_en_and_fr_without_calling_llm(client, conn, monkeypatch):
    save_me(conn, ME)
    doc = extracted(conn, _bilingual_contract(), filename="applecare.pdf")
    resolve_all(conn)
    apple = conn.execute("select id from entities where name = 'Apple'").fetchone()["id"]

    calls = []
    monkeypatch.setattr(translate, "_openrouter_complete", lambda body: calls.append(body))

    # Overview EN & FR: zero LLM calls, internal `translations` never leaked.
    ov_en = client.get("/api/overview?lang=en").json()["upcoming"][0]
    assert (ov_en["title"], ov_en["description"]) == (
        "AppleCare+ coverage ends", "Hardware coverage for 16-inch MacBook Pro expires.",
    )
    assert "translations" not in ov_en

    ov_fr = client.get("/api/overview?lang=fr").json()["upcoming"][0]
    assert (ov_fr["title"], ov_fr["description"], ov_fr["value"]) == (
        "Fin de la couverture AppleCare+",
        "La couverture matérielle du MacBook Pro 16 pouces prend fin.",
        "La couverture matérielle du MacBook Pro 16 pouces prend fin.",
    )
    assert "translations" not in ov_fr

    # Entity page FR: upcoming & timeline both localized, zero LLM calls.
    ent_fr = client.get(f"/api/entities/{apple}?lang=fr").json()
    assert ent_fr["upcoming"][0]["title"] == "Fin de la couverture AppleCare+"
    assert ent_fr["timeline"][0]["title"] == "Fin de la couverture AppleCare+"
    assert "translations" not in ent_fr["upcoming"][0] and "translations" not in ent_fr["timeline"][0]

    # Document page ("What papertight read" / "Ce que papertight a lu"): zero LLM calls, `summary_i18n` stripped.
    doc_en = client.get(f"/api/documents/{doc}?lang=en").json()["records"][0]
    assert doc_en["fields"]["summary"] == "AppleCare+ coverage for 16-inch MacBook Pro."
    assert "summary_i18n" not in doc_en["fields"]

    doc_fr = client.get(f"/api/documents/{doc}?lang=fr").json()["records"][0]
    assert doc_fr["fields"]["summary"] == "Couverture AppleCare+ pour MacBook Pro 16 pouces."
    assert "summary_i18n" not in doc_fr["fields"]

    assert calls == []


def test_legacy_facts_translate_on_demand_with_document_context_cache_across_pages_and_survive_resolve(
    client, conn, monkeypatch
):
    save_me(conn, ME)
    doc = extracted(conn, _legacy_contract(), filename="applecare-plan.pdf")
    conn.execute("update elements set text = 'AppleCare+ for 16-inch MacBook Pro expires 12 May 2029' where document_id = %s and id = 3", [doc])
    resolve_all(conn)
    apple = conn.execute("select id from entities where name = 'Apple'").fetchone()["id"]

    calls = []

    def fake_complete(body):
        calls.append(body)
        user = json.loads(body["messages"][1]["content"])
        item = user["items"][0]
        assert item["document"] == "applecare-plan.pdf"
        assert item["document_summary"] == "AppleCare+ coverage for 16-inch MacBook Pro."
        assert "16-inch MacBook Pro" in item["source_passage"]
        if "French" in body["messages"][0]["content"]:
            return _reply({"items": [{"idx": 0, "title": "Fin de la garantie AppleCare+",
                                      "description": "Couverture du MacBook Pro 16 pouces jusqu'à expiration."}]})
        return _reply({"items": [{"idx": 0, "title": "AppleCare+ warranty ends",
                                  "description": "Coverage for 16-inch MacBook Pro expires."}]})

    monkeypatch.setattr(translate, "_openrouter_complete", fake_complete)

    # First French request translates and caches in DB.
    first_fr = client.get("/api/overview?lang=fr").json()["upcoming"][0]
    assert (first_fr["title"], first_fr["description"]) == (
        "Fin de la garantie AppleCare+", "Couverture du MacBook Pro 16 pouces jusqu'à expiration.",
    )
    assert len(calls) == 1

    # Second overview call + entity page call both hit Postgres cache (0 new LLM calls).
    second_fr = client.get("/api/overview?lang=fr").json()["upcoming"][0]
    ent_fr = client.get(f"/api/entities/{apple}?lang=fr").json()["upcoming"][0]
    assert second_fr["title"] == ent_fr["title"] == "Fin de la garantie AppleCare+"
    assert len(calls) == 1

    # Re-resolving changes fact/record IDs, but content-hash cache still hits with 0 LLM calls.
    resolve_all(conn)
    after_resolve = client.get("/api/overview?lang=fr").json()["upcoming"][0]
    assert after_resolve["title"] == "Fin de la garantie AppleCare+"
    assert len(calls) == 1

    # Requesting ?lang=en on the legacy bare-date fact generates a clean English title/description and caches it.
    first_en = client.get("/api/overview?lang=en").json()["upcoming"][0]
    assert (first_en["title"], first_en["description"]) == (
        "AppleCare+ warranty ends", "Coverage for 16-inch MacBook Pro expires.",
    )
    assert len(calls) == 2
    assert client.get("/api/overview?lang=en").json()["upcoming"][0]["title"] == "AppleCare+ warranty ends"
    assert len(calls) == 2


def test_duplicate_legacy_facts_under_two_predicates_collapse_after_localization(client, conn, monkeypatch):
    save_me(conn, ME)
    soon = (TODAY + timedelta(days=30)).isoformat()
    contract = {
        "type": "contract",
        "occurred_at": TODAY.isoformat(),
        "summary": "AppleCare+ coverage for 16-inch MacBook Pro.",
        "parties": [
            answer_party({"name": "Apple"}, "seller", 1),
            answer_party({"name": "Atelier Exemple SARL"}, "buyer", 2),
        ],
        "amounts": None,
        "fields": {},
        "links": [],
        "bank_lines": [],
        "facts": [
            {"subject": "Apple", "predicate": "warranty_ends", "object": "Atelier Exemple SARL",
             "value": "2029-05-12", "happens_at": soon, "ref": 3},
            {"subject": "Apple", "predicate": "coverage_ends", "object": "Atelier Exemple SARL",
             "value": "12 May 2029", "happens_at": soon, "ref": 4},
        ],
    }
    extracted(conn, contract, filename="applecare.pdf")
    resolve_all(conn)

    def fake_complete(body):
        items = json.loads(body["messages"][1]["content"])["items"]
        return _reply({"items": [
            {"idx": item["idx"], "title": "AppleCare+ plan ends",
             "description": "Coverage for 16-inch MacBook Pro ends."}
            for item in items
        ]})

    monkeypatch.setattr(translate, "_openrouter_complete", fake_complete)
    upcoming = client.get("/api/overview?lang=en").json()["upcoming"]
    assert [(u["title"], u["description"]) for u in upcoming] == [
        ("AppleCare+ plan ends", "Coverage for 16-inch MacBook Pro ends."),
    ]


def test_document_summary_and_custom_record_type_translate_and_cache(client, conn, monkeypatch):
    save_me(conn, ME)
    doc = extracted(conn, _legacy_contract(doc_type="warranty_certificate"), filename="applecare-cert.pdf")
    resolve_all(conn)

    calls = []

    def fake_complete(body):
        calls.append(body)
        user = json.loads(body["messages"][1]["content"])
        item = user["items"][0]
        assert item["type"] == "warranty_certificate" and item["need_type_label"] is True
        return _reply({"items": [{"idx": 0, "summary": "Certificat de couverture AppleCare+ pour MacBook Pro 16 pouces.",
                                  "type_label": "Certificat de garantie"}]})

    monkeypatch.setattr(translate, "_openrouter_complete", fake_complete)

    first = client.get(f"/api/documents/{doc}?lang=fr").json()["records"][0]
    assert first["fields"]["summary"] == "Certificat de couverture AppleCare+ pour MacBook Pro 16 pouces."
    assert first["fields"]["type_label"] == "Certificat de garantie"
    assert len(calls) == 1

    # Second read and read after resolve_all both hit cache.
    resolve_all(conn)
    second = client.get(f"/api/documents/{doc}?lang=fr").json()["records"][0]
    assert second["fields"]["summary"] == "Certificat de couverture AppleCare+ pour MacBook Pro 16 pouces."
    assert second["fields"]["type_label"] == "Certificat de garantie"
    assert len(calls) == 1


def test_translations_cache_is_isolated_between_teams(client, client2, conn, conn2, monkeypatch):
    for c in (conn, conn2):
        save_me(c, ME)
    doc1 = extracted(conn, _legacy_contract(), filename="shared-name.pdf")
    doc2 = extracted(conn2, _legacy_contract(), filename="shared-name.pdf")
    resolve_all(conn)
    resolve_all(conn2)

    calls = []

    def fake_complete(body):
        calls.append(len(calls) + 1)
        return _reply({"items": [{"idx": 0, "summary": f"Traduction équipe {len(calls)}.", "type_label": None}]})

    monkeypatch.setattr(translate, "_openrouter_complete", fake_complete)

    r1 = client.get(f"/api/documents/{doc1}?lang=fr").json()["records"][0]
    r2 = client2.get(f"/api/documents/{doc2}?lang=fr").json()["records"][0]
    assert r1["fields"]["summary"] == "Traduction équipe 1."
    assert r2["fields"]["summary"] == "Traduction équipe 2."
    assert len(calls) == 2
    assert conn.execute("select count(*) as n from translations").fetchone()["n"] == 1
    assert conn2.execute("select count(*) as n from translations").fetchone()["n"] == 1


def test_graceful_fallback_without_lang_without_key_or_on_llm_error(client, conn, monkeypatch):
    save_me(conn, ME)
    doc = extracted(conn, _legacy_contract(), filename="applecare.pdf")
    resolve_all(conn)

    # Without ?lang=: never calls LLM even if a fake responder exists.
    called = []
    monkeypatch.setattr(translate, "_openrouter_complete", lambda body: called.append(body))
    assert client.get(f"/api/documents/{doc}").json()["records"][0]["fields"]["summary"] == \
        "AppleCare+ coverage for 16-inch MacBook Pro."
    assert client.get("/api/overview").json()["upcoming"][0]["value"] == "2029-05-12"
    assert called == []

    # Without LLM_API_KEY / OPENROUTER_API_KEY: falls back silently to stored text.
    monkeypatch.undo()
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    assert client.get(f"/api/documents/{doc}?lang=fr").json()["records"][0]["fields"]["summary"] == \
        "AppleCare+ coverage for 16-inch MacBook Pro."
    assert client.get("/api/overview?lang=fr").json()["upcoming"][0]["value"] == "2029-05-12"

    # When OpenRouter raises: returns 200 with original stored text.
    def boom(_body):
        raise RuntimeError("provider down")

    monkeypatch.setattr(translate, "_openrouter_complete", boom)
    assert client.get(f"/api/documents/{doc}?lang=fr").status_code == 200
    assert client.get("/api/overview?lang=fr").status_code == 200


def test_known_record_types_stay_aligned_with_frontend_copy():
    copy_ts = (Path(__file__).resolve().parents[1] / "web" / "src" / "lib" / "copy-en.ts").read_text(encoding="utf-8")
    match = re.search(r"  types: \{\n(.*?)\n  \},", copy_ts, re.S)
    assert match is not None
    ts_keys = set(re.findall(r"([a-z_]+):", match.group(1)))
    assert ts_keys == translate.KNOWN_RECORD_TYPES
