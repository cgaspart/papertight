"""OpenAI-compatible LLM configuration shared by chat, extraction, and translation.

Environment variables:
  LLM_BASE_URL       OpenAI-compatible API root (default: https://openrouter.ai/api/v1).
                     Point this at OpenAI, Ollama (http://host.docker.internal:11434/v1), or vLLM.
  LLM_API_KEY        Bearer token. OPENROUTER_API_KEY is used only when LLM_BASE_URL is OpenRouter, so an
                     OpenRouter key is never sent to another host. Optional for local endpoints.
  CHAT_MODEL         Model id for chat (default on OpenRouter: deepseek/deepseek-v4.1-flash-1017). Required
                     off OpenRouter: the built-in model ids only exist there.
  EXTRACT_MODEL      Model id for structured extraction (defaults to CHAT_MODEL).
  TRANSLATE_MODEL    Model id for on-demand translations (defaults to EXTRACT_MODEL).
  LLM_REASONING      on/off for chat reasoning (defaults to on on OpenRouter, off elsewhere).
  LLM_PROVIDER_JSON  Optional OpenRouter provider routing JSON object, merged over the defaults (so zero data
                     retention stays on unless the object sets "zdr" or "data_collection" itself). Ignored
                     off OpenRouter.
"""
from __future__ import annotations

import json
import logging
import os
from urllib.parse import urlsplit

OPENROUTER_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL_ID = "deepseek/deepseek-v4.1-flash-1017"
log = logging.getLogger(__name__)
_warned: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        log.warning(message)


def base_url() -> str:
    raw = os.environ.get("LLM_BASE_URL", "").strip()
    if not raw:
        return OPENROUTER_URL
    scheme = urlsplit(raw).scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"LLM_BASE_URL must use http or https (got {raw!r})")
    return raw.rstrip("/")


def is_openrouter(url: str | None = None) -> bool:
    parts = urlsplit(url or base_url())
    host = (parts.hostname or "").lower()
    return parts.scheme.lower() == "https" and (host == "openrouter.ai" or host.endswith(".openrouter.ai"))


def api_key() -> str:
    key = os.environ.get("LLM_API_KEY", "").strip()
    if key:
        return key
    # The OpenRouter key only ever goes to OpenRouter: a later switch of LLM_BASE_URL must not leak it.
    return os.environ.get("OPENROUTER_API_KEY", "").strip() if is_openrouter() else ""


def ready() -> bool:
    """True when the configured endpoint can answer: OpenRouter with a key, or another endpoint with CHAT_MODEL.

    Off OpenRouter, CHAT_MODEL is required because the built-in model ids are OpenRouter ids, and sending them to
    OpenAI or Ollama fails every request. An API key is optional there (local servers need none).
    """
    if is_openrouter():
        return bool(api_key())
    if not chat_model_override():
        _warn_once("chat_model", f"LLM_BASE_URL is {base_url()} but CHAT_MODEL is not set: chat and extraction "
                                 "stay paused until CHAT_MODEL names a model that endpoint serves.")
        return False
    return True


def not_ready_reason() -> str:
    """What to set in .env when ready() is false."""
    if is_openrouter():
        return "LLM_API_KEY (or OPENROUTER_API_KEY) is not set in .env."
    return "CHAT_MODEL is not set in .env: name a model that LLM_BASE_URL serves."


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
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    if not isinstance(parsed, dict):
        _warn_once("provider_json", "LLM_PROVIDER_JSON is not a JSON object: it is ignored and the default "
                                    "provider routing (zero data retention) applies.")
        return default
    # Merged over the defaults, so an override such as {"sort": "price"} keeps zdr and data_collection.
    return {**default, **parsed}


def reasoning_default() -> bool:
    raw = os.environ.get("LLM_REASONING", "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    return is_openrouter()
