"""OpenAI-compatible LLM configuration shared by chat, extraction, and translation.

Environment variables:
  LLM_BASE_URL       OpenAI-compatible API root (default: https://openrouter.ai/api/v1).
                     Point this at OpenAI, Ollama (http://host.docker.internal:11434/v1), or vLLM.
  LLM_API_KEY        Bearer token (falls back to OPENROUTER_API_KEY). Optional for local endpoints.
  CHAT_MODEL         Model id for chat (default on OpenRouter: deepseek/deepseek-v4.1-flash-1017).
  EXTRACT_MODEL      Model id for structured extraction (defaults to CHAT_MODEL).
  TRANSLATE_MODEL    Model id for on-demand translations (defaults to EXTRACT_MODEL).
  LLM_REASONING      on/off for chat reasoning (defaults to on on OpenRouter, off elsewhere).
  LLM_PROVIDER_JSON  Optional OpenRouter provider routing JSON object. Ignored off OpenRouter.
"""
from __future__ import annotations

import json
import os
from urllib.parse import urlsplit

OPENROUTER_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL_ID = "deepseek/deepseek-v4.1-flash-1017"


def base_url() -> str:
    raw = os.environ.get("LLM_BASE_URL", "").strip()
    return raw.rstrip("/") if raw else OPENROUTER_URL


def is_openrouter(url: str | None = None) -> bool:
    host = (urlsplit(url or base_url()).hostname or "").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def api_key() -> str:
    return (os.environ.get("LLM_API_KEY") or os.environ.get("OPENROUTER_API_KEY") or "").strip()


def ready() -> bool:
    """True when an API key is configured, or when an explicit non-OpenRouter LLM_BASE_URL is set (e.g. Ollama)."""
    if api_key():
        return True
    custom_url = os.environ.get("LLM_BASE_URL", "").strip()
    return bool(custom_url and not is_openrouter(custom_url))


def auth_header_key() -> str:
    return api_key() or "not-needed"


def chat_model_override() -> str:
    return os.environ.get("CHAT_MODEL", "").strip()


def extract_model() -> str:
    return (
        os.environ.get("EXTRACT_MODEL", "").strip()
        or chat_model_override()
        or DEFAULT_MODEL_ID
    )


def translate_model() -> str:
    return os.environ.get("TRANSLATE_MODEL", "").strip() or extract_model()


def provider_routing(default: dict) -> dict | None:
    """Returns OpenRouter provider routing metadata, or None when talking to a non-OpenRouter endpoint."""
    if not is_openrouter():
        return None
    raw = os.environ.get("LLM_PROVIDER_JSON", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return default


def reasoning_default() -> bool:
    raw = os.environ.get("LLM_REASONING", "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    return is_openrouter()
