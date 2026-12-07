"""Tests for open-source self-hosted configuration defaults and provider flexibility.

Covers:
- classeur.llm OpenAI-compatible routing (OpenRouter vs OpenAI/Ollama/vLLM), model overrides, reasoning defaults
- classeur.mail_out transport selection (SMTP vs Resend vs unconfigured) and configurable From/Reply-To
- classeur.emails dynamic _site(), _logo(), and message_id_host()
- classeur.readers.office local_ocr_enabled() toggle
- classeur.app /api/auth/config and CHAT_MODEL override in /api/session and ChatRequest
"""
from __future__ import annotations

import pytest

from classeur import emails, llm, mail_out
from classeur.agent import DEFAULT_MODEL, request_kwargs, resolve_model_id
from classeur.app import ChatRequest, _chat_models
from classeur.readers import office


def test_llm_defaults_and_non_openrouter_endpoint(monkeypatch):
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "OPENROUTER_API_KEY", "CHAT_MODEL", "EXTRACT_MODEL",
                "TRANSLATE_MODEL", "LLM_REASONING", "LLM_PROVIDER_JSON"):
        monkeypatch.delenv(var, raising=False)

    assert llm.base_url() == llm.OPENROUTER_URL
    assert llm.is_openrouter() is True
    assert llm.ready() is False
    assert llm.reasoning_default() is True
    assert llm.provider_routing({"zdr": True}) == {"zdr": True}

    # Ollama / local OpenAI-compatible server needs no API key and omits OpenRouter-only fields.
    monkeypatch.setenv("LLM_BASE_URL", "http://host.docker.internal:11434/v1/")
    monkeypatch.setenv("CHAT_MODEL", "qwen2.5:14b")
    assert llm.base_url() == "http://host.docker.internal:11434/v1"
    assert llm.is_openrouter() is False
    assert llm.ready() is True
    assert llm.auth_header_key() == "not-needed"
    assert llm.extract_model() == "qwen2.5:14b"
    assert llm.translate_model() == "qwen2.5:14b"
    assert llm.provider_routing({"zdr": True}) is None
    assert llm.reasoning_default() is False

    kwargs = request_kwargs("qwen2.5:14b", [{"role": "user", "content": "hi"}], tools=None)
    assert kwargs["model"] == "qwen2.5:14b"
    assert "extra_body" not in kwargs

    # Explicit overrides take precedence.
    monkeypatch.setenv("EXTRACT_MODEL", "llama3.3")
    monkeypatch.setenv("TRANSLATE_MODEL", "mistral")
    monkeypatch.setenv("LLM_REASONING", "on")
    assert llm.extract_model() == "llama3.3"
    assert llm.translate_model() == "mistral"
    assert llm.reasoning_default() is True


def test_openrouter_key_is_never_sent_to_another_endpoint(monkeypatch):
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "CHAT_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-secret")
    assert llm.api_key() == "sk-or-secret" and llm.ready() is True

    monkeypatch.setenv("LLM_BASE_URL", "http://vllm.internal:8000/v1")
    monkeypatch.setenv("CHAT_MODEL", "qwen3:14b")
    assert llm.api_key() == "" and llm.auth_header_key() == "not-needed"
    monkeypatch.setenv("LLM_API_KEY", "local-token")
    assert llm.auth_header_key() == "local-token"


def test_a_non_openrouter_endpoint_waits_for_chat_model(monkeypatch):
    for var in ("LLM_API_KEY", "OPENROUTER_API_KEY", "CHAT_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    assert llm.ready() is False and "CHAT_MODEL" in llm.not_ready_reason()
    monkeypatch.setenv("CHAT_MODEL", "gpt-4.1-mini")
    assert llm.ready() is True
    # Only the configured model: the built-in ids are OpenRouter ids.
    assert ChatRequest(question="Hi", model="gpt-4.1-mini").model == "gpt-4.1-mini"
    with pytest.raises(ValueError, match="gpt-4.1-mini"):
        ChatRequest(question="Hi", model=DEFAULT_MODEL)


def test_provider_json_is_merged_over_the_zero_retention_defaults(monkeypatch):
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    default = {"zdr": True, "data_collection": "deny", "sort": "latency"}
    monkeypatch.setenv("LLM_PROVIDER_JSON", '{"sort": "price"}')
    assert llm.provider_routing(default) == {"zdr": True, "data_collection": "deny", "sort": "price"}
    monkeypatch.setenv("LLM_PROVIDER_JSON", '{"zdr": false}')
    assert llm.provider_routing(default)["zdr"] is False  # an explicit choice is kept
    for bad in ("not json", "[1, 2]"):
        monkeypatch.setenv("LLM_PROVIDER_JSON", bad)
        assert llm.provider_routing(default) == default


def test_app_url_drives_invite_and_oauth_links(monkeypatch):
    from classeur import accounts
    monkeypatch.setenv("PUBLIC_HOSTS", "docs.example.test")
    monkeypatch.delenv("APP_URL", raising=False)
    assert accounts.invite_link("t") == "https://docs.example.test/invite/t"
    monkeypatch.setenv("APP_URL", "http://nas.local:8000/")
    assert accounts.invite_link("t") == "http://nas.local:8000/invite/t"
    assert accounts.public_url("/auth/google/callback") == "http://nas.local:8000/auth/google/callback"


def test_chat_model_override_accepted_in_session_and_request(monkeypatch):
    monkeypatch.delenv("CHAT_MODEL", raising=False)
    models, default = _chat_models()
    assert default == DEFAULT_MODEL and DEFAULT_MODEL in models

    monkeypatch.setenv("CHAT_MODEL", "gpt-4o-mini")
    models, default = _chat_models()
    assert models == {"gpt-4o-mini": "gpt-4o-mini"} and default == "gpt-4o-mini"
    assert resolve_model_id("gpt-4o-mini") == "gpt-4o-mini"
    assert resolve_model_id(DEFAULT_MODEL) == "gpt-4o-mini"
    req = ChatRequest(question="What is total spend?", model="gpt-4o-mini")
    assert req.model == "gpt-4o-mini"


def test_emails_dynamic_urls_and_message_id_host(monkeypatch):
    for var in ("APP_URL", "PUBLIC_HOSTS", "MAIL_IN_DOMAIN"):
        monkeypatch.delenv(var, raising=False)
    assert emails._site() == "http://localhost:8000"
    assert emails._logo() == "http://localhost:8000/email-logo.png"
    assert emails.message_id_host() == "papertight.local"

    monkeypatch.setenv("PUBLIC_HOSTS", "docs.example.test, alias.example.test")
    assert emails._site() == "https://docs.example.test"
    assert emails.message_id_host() == "docs.example.test"

    monkeypatch.setenv("APP_URL", "https://app.example.test/")
    assert emails._site() == "https://app.example.test"

    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.mail.example.test")
    assert emails.message_id_host() == "mail.example.test"

    monkeypatch.setenv("MAIL_IN_DOMAIN", "in.example")
    assert emails.message_id_host() == "in.example"


def test_local_ocr_env_toggle(monkeypatch):
    monkeypatch.delenv("LOCAL_OCR", raising=False)
    assert office.local_ocr_enabled() is False
    for val in ("on", "true", "1", "yes"):
        monkeypatch.setenv("LOCAL_OCR", val)
        assert office.local_ocr_enabled() is True
    for val in ("off", "false", "0", "no"):
        monkeypatch.setenv("LOCAL_OCR", val)
        assert office.local_ocr_enabled() is False


def test_auth_config_reflects_instance_environment(anon, monkeypatch):
    for var in ("ALLOW_SIGNUPS", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "RESEND_API_KEY", "SMTP_HOST"):
        monkeypatch.delenv(var, raising=False)
    r = anon.get("/api/auth/config")
    assert r.status_code == 200
    assert r.json() == {"signups_enabled": False, "google_enabled": False, "mail_out_enabled": False}
    assert r.headers.get("cache-control") == "no-store"

    monkeypatch.setenv("ALLOW_SIGNUPS", "on")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "sec")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    r2 = anon.get("/api/auth/config")
    assert r2.json() == {"signups_enabled": True, "google_enabled": True, "mail_out_enabled": True}


def test_mail_out_configured_checks_either_transport(monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    assert mail_out.configured() is False
    monkeypatch.setenv("SMTP_HOST", "localhost")
    assert mail_out.configured() is True
    monkeypatch.delenv("SMTP_HOST")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    assert mail_out.configured() is True
