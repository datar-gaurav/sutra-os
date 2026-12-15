"""Whether a model may "think" before answering, per model and kind of request.

A reasoning model can spend seconds, or its whole token budget, on hidden
reasoning. That helps on hard questions and hurts where the user is waiting.

``settings.model_thinking`` is a JSON object keyed by model name, or "*" for all:

    {"*": {"chat": "on"}, "qwen4-local": {"tool_selection": "default"}}

Request kinds: voice, tool_selection, memory_extraction, chat, background.
Modes: "off", "on", or "default" (send nothing; the model decides).
A model entry may also set "control", how the server is told:
  auto                   Ollama's "think", or chat_template_kwargs on a local
                         OpenAI-compatible server; nothing for cloud APIs
  chat_template_kwargs   llama.cpp, vLLM, SGLang
  none                   never send anything
"""

from __future__ import annotations

import contextvars
import json
import logging
from contextlib import contextmanager
from typing import Any


logger = logging.getLogger(__name__)

VOICE, TOOL_SELECTION, MEMORY_EXTRACTION = "voice", "tool_selection", "memory_extraction"
CHAT, BACKGROUND = "chat", "background"
KINDS = (VOICE, TOOL_SELECTION, MEMORY_EXTRACTION, CHAT, BACKGROUND)
MODES = ("on", "off", "default")
DEFAULTS = {VOICE: "off", TOOL_SELECTION: "off", MEMORY_EXTRACTION: "off", CHAT: "default", BACKGROUND: "default"}

_kind: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_kind", default=None)
_parsed: tuple[str, dict[str, dict]] = ("", {})

# model -> counters; shown by GET /monitor/runtime
stats: dict[str, dict[str, int]] = {}


@contextmanager
def request_kind(kind: str):
    """Mark model calls in this block, including delegated agents', as ``kind``."""
    token = _kind.set(kind)
    try:
        yield
    finally:
        try:
            _kind.reset(token)
        except ValueError:
            pass  # an abandoned stream closed from another task


def current_kind(has_tools: bool) -> str:
    from app.core.priority import is_background

    kind = _kind.get()
    if kind:
        return kind
    if has_tools:
        return TOOL_SELECTION
    return BACKGROUND if is_background() else CHAT


def parse_policy(raw: str) -> dict[str, dict]:
    """Parse and check the setting. Raises ValueError naming what is wrong."""
    data = json.loads(raw) if raw.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("must be a JSON object keyed by model name")
    for model, entry in data.items():
        if not isinstance(entry, dict):
            raise ValueError(f"{model}: must be an object")
        for key, value in entry.items():
            if key == "control":
                if value not in ("auto", "chat_template_kwargs", "none"):
                    raise ValueError(f"{model}: unknown control {value!r}")
            elif key not in KINDS:
                raise ValueError(f"{model}: unknown request kind {key!r}")
            elif value not in MODES:
                raise ValueError(f"{model}: {key} must be one of {', '.join(MODES)}")
    return data


def _policy(model: str) -> dict[str, str]:
    global _parsed
    from app.core.system_settings import sys_settings

    raw = sys_settings.get("model_thinking") or ""
    if raw != _parsed[0]:
        try:
            _parsed = (raw, parse_policy(raw))
        except ValueError as e:
            logger.warning("MODEL_THINKING ignored: %s", e)
            _parsed = (raw, {})
    data = _parsed[1]
    return {**DEFAULTS, "control": "auto", **data.get("*", {}), **data.get(model, {})}


def mode_for(model: str, has_tools: bool) -> str:
    return _policy(model)[current_kind(has_tools)]


def control_for(provider: str, model: str) -> str:
    """How to tell this server: "ollama", "chat_template_kwargs" or "none"."""
    from app.core.execution_profile import is_local_url
    from app.core.llm_registry import llm_registry

    ptype, control = llm_registry.provider_type(provider), _policy(model)["control"]
    if control == "none":
        return "none"
    if ptype == "ollama":
        return "ollama"
    if control == "chat_template_kwargs":
        return control
    # A strict cloud API may reject a field it doesn't know.
    local = ptype == "openai_compatible" and is_local_url(llm_registry.base_url(provider))
    return "chat_template_kwargs" if local else "none"


def count(model: str, event: str) -> None:
    entry = stats.setdefault(model, {})
    entry[event] = entry.get(event, 0) + 1


def observe(model: str, mode: str, reasoned: bool) -> None:
    """Record whether a request to switch thinking off was obeyed."""
    if mode != "off":
        return
    count(model, "off_ignored" if reasoned else "off_honored")
    if reasoned and stats[model]["off_ignored"] == 1:
        logger.warning("%s still reasons with thinking switched off; its server ignores the setting", model)


async def verify(provider: str, model: str) -> dict[str, Any]:
    """Ask a local server the same question with thinking off and on, and compare."""
    import httpx

    from app.core.execution_profile import is_local_url
    from app.core.llm_registry import llm_registry

    control, base = control_for(provider, model), llm_registry.base_url(provider).rstrip("/")
    if control == "none" or not is_local_url(base):
        return {"control": control, "honored": None, "detail": "thinking is not controlled for this model"}
    key = (llm_registry.resolve(provider) or {}).get("api_key")
    result: dict[str, Any] = {"control": control}
    messages = [{"role": "user", "content": "A pen and a pad cost 11. The pad costs 10 more than the pen. What is the pen's price?"}]
    async with httpx.AsyncClient(timeout=120.0, headers={"Authorization": f"Bearer {key}"} if key else {}) as client:
        for mode in ("off", "on"):
            on = mode == "on"
            if control == "ollama":
                url = f"{base}/api/chat"
                body = {"model": model, "messages": messages, "stream": False, "think": on, "options": {"num_predict": 200}}
            else:
                url = f"{base}/chat/completions"
                body = {"model": model, "messages": messages, "max_tokens": 200, "chat_template_kwargs": {"enable_thinking": on}}
            resp = await client.post(url, json=body)
            if resp.is_error:
                result[mode] = {"error": f"HTTP {resp.status_code}"}
                continue
            data = resp.json()
            message = data["message"] if control == "ollama" else data["choices"][0]["message"]
            text = message.get("content") or ""
            thoughts = message.get("reasoning_content") or message.get("reasoning") or message.get("thinking") or ""
            result[mode] = {"reasoning_chars": len(thoughts) + (len(text) if "<think>" in text else 0), "answer": text[:200]}
    off = result["off"]
    result["honored"] = not off.get("error") and off["reasoning_chars"] == 0 and bool(off["answer"].strip())
    result["model_can_think"] = bool(result["on"].get("reasoning_chars"))
    return result
