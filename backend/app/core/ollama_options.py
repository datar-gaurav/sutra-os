"""Per-model Ollama runtime options and context-length discovery.

Ollama runs every model with the server's default context length and unloads it
after ``keep_alive``. That suits small models. Large local models (e.g. Inkling 2
Mini at ~11 GB) need a bigger ``num_ctx`` and a longer ``keep_alive`` to avoid
silent prompt truncation and a cold start on most requests.

Overrides come from ``settings.ollama_model_options``, a JSON object keyed by
Ollama model name. A key without a tag (``name``) matches every tag
(``name:IQ3_S``); an exact ``name:tag`` key wins over it.

    {"hf.co/ISTA-DASLab/Inkling-2-Mini-GSQ-RCO-GGUF": {"num_ctx": 32768, "keep_alive": "30m"}}
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

DEFAULT_KEEP_ALIVE = "1m"
_NATIVE_CTX_TTL_SECONDS = 600.0
_SHOW_TIMEOUT_SECONDS = 2.0

_parsed_raw: str | None = None
_parsed: dict[str, dict[str, Any]] = {}
# model -> (fetched_at, native context length or None if unknown)
_native_ctx_cache: dict[str, tuple[float, int | None]] = {}


def ollama_base_url() -> str:
    return os.environ.get("OLLAMA_BASE_URL") or settings.ollama_base_url


def _overrides() -> dict[str, dict[str, Any]]:
    global _parsed_raw, _parsed
    raw = settings.ollama_model_options or ""
    if raw == _parsed_raw:
        return _parsed
    _parsed_raw = raw
    _parsed = {}
    if not raw.strip():
        return _parsed
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.warning("OLLAMA_MODEL_OPTIONS is not valid JSON, ignoring it: %s", e)
        return _parsed
    if not isinstance(data, dict):
        logger.warning("OLLAMA_MODEL_OPTIONS must be a JSON object, ignoring it")
        return _parsed
    _parsed = {str(k): v for k, v in data.items() if isinstance(v, dict)}
    return _parsed


def model_options(model: str) -> dict[str, Any]:
    """Return ``{"num_ctx": int | None, "keep_alive": str | int}`` for an Ollama model."""
    overrides = _overrides()
    base = model.split(":", 1)[0] if ":" in model.rsplit("/", 1)[-1] else model
    merged: dict[str, Any] = {**overrides.get(base, {}), **overrides.get(model, {})}

    num_ctx = merged.get("num_ctx")
    if num_ctx is not None:
        try:
            num_ctx = int(num_ctx)
        except (TypeError, ValueError):
            logger.warning("Ignoring non-integer num_ctx %r for Ollama model %s", num_ctx, model)
            num_ctx = None
        else:
            if num_ctx <= 0:
                num_ctx = None

    keep_alive = merged.get("keep_alive", DEFAULT_KEEP_ALIVE)
    return {"num_ctx": num_ctx, "keep_alive": keep_alive}


def _context_length_from_show(payload: dict[str, Any]) -> int | None:
    info = payload.get("model_info") or {}
    for key, value in info.items():
        if key.endswith(".context_length") and isinstance(value, int) and value > 0:
            return value
    return None


def native_context_length(model: str) -> int | None:
    """Model's trained context length from Ollama ``/api/show``; None if unknown.

    Results (including failures) are cached for ten minutes so a down Ollama
    costs at most one short timeout per model per window.
    """
    now = time.monotonic()
    cached = _native_ctx_cache.get(model)
    if cached and now - cached[0] < _NATIVE_CTX_TTL_SECONDS:
        return cached[1]

    length: int | None = None
    try:
        resp = httpx.post(
            f"{ollama_base_url()}/api/show",
            json={"model": model},
            timeout=_SHOW_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        length = _context_length_from_show(resp.json())
    except Exception as e:  # noqa: BLE001 — discovery is best effort
        logger.debug("Could not read context length for Ollama model %s: %s", model, e)

    _native_ctx_cache[model] = (now, length)
    return length


def effective_context_window(model: str, default: int) -> int:
    """Context window the model actually runs with in Sutra.

    The configured ``num_ctx`` if set, otherwise ``default``; capped at the
    model's native context length when Ollama reports one.
    """
    window = model_options(model)["num_ctx"] or default
    native = native_context_length(model)
    if native:
        window = min(window, native)
    return window
