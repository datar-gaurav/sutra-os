"""What kind of failure a model call had, for deciding whether to try again.

The decision rests on who raised the error and on its status or code. Text is
only read from errors that a model client raised, because any other text can hold
anything: a tool's random id once contained "413", was taken for "payload too
large", and the turn started over and repeated an action.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from app.core.chat_models import EmptyCompletionError
from app.core.cli_agent_executor import CliAgentError
from app.core.turn_run import UnsafeToRetry

_CLIENTS = {"openai", "anthropic", "groq", "ollama", "google", "httpx", "httpcore",
            "langchain_openai", "langchain_anthropic", "langchain_groq", "langchain_ollama", "langchain_google_genai"}
_BUSY = {402, 408, 429, 500, 502, 503, 504, 529}
_GONE_CODES = {"model_not_found", "model_decommissioned", "insufficient_quota", "billing_hard_limit_reached",
               "rate_limit_exceeded", "resource_exhausted", "overloaded_error", "rate_limit_error",
               "tool_use_failed"}  # the last: the model wrote a call that its provider refused
_LARGE_CODES = {"context_length_exceeded", "exceed_context_size_error", "request_too_large"}
# Wordings of providers that send no usable code. Whole phrases, never bare numbers.
_GONE_TEXT = re.compile(
    r"rate[ _]limit|\bquota\b|resource_exhausted|too many requests|model[ _]not[ _]found|model_decommissioned"
    r"|\bmodel\b.*(deprecated|does not exist|not available)|\bbilling\b|credit balance|\boverloaded\b|timed out"
    r"|api key not valid|connection error|\bat capacity\b|over capacity")
_LARGE_TEXT = re.compile(r"too large|context_length|context length|context size|maximum context|prompt is too long")


def _chain(error: BaseException | None) -> list[BaseException]:
    out: list[BaseException] = []
    while error is not None and error not in out:
        out.append(error)
        error = error.__cause__
    return out


def _model_error(error: BaseException) -> list[BaseException]:
    """The error and its causes if a model client raised it, else nothing."""
    chain = _chain(error)
    if any(isinstance(e, UnsafeToRetry) or hasattr(e, "sutra_tool") for e in chain):
        return []
    return chain if any(type(e).__module__.split(".")[0] in _CLIENTS for e in chain) else []


def status_of(error: BaseException) -> int | None:
    for value in (getattr(error, "status_code", None), getattr(getattr(error, "response", None), "status_code", None),
                  getattr(error, "code", None)):
        if isinstance(value, int) and 400 <= value < 600:  # google's codes are IntEnum members
            return int(value)
    return None


def _codes(error: BaseException) -> set[str]:
    found: set[Any] = {getattr(error, "code", None), getattr(error, "type", None), getattr(error, "status", None)}
    body = getattr(error, "body", None)
    if isinstance(body, dict):
        inner = body.get("error") if isinstance(body.get("error"), dict) else body
        found |= {inner.get("code"), inner.get("type"), inner.get("status")} if isinstance(inner, dict) else set()
    return {c.lower() for c in found if isinstance(c, str)}


def is_too_large(error: BaseException) -> bool:
    """The model refused the prompt for its length."""
    for e in _model_error(error):
        status = status_of(e)
        if status == 413 or _codes(e) & _LARGE_CODES:
            return True
        if status in (None, 400, 500) and _LARGE_TEXT.search(str(e).lower()):
            return True
    return False


def is_rate_limited(error: BaseException) -> bool:
    for e in _model_error(error):
        if status_of(e) == 429 or _codes(e) & {"rate_limit_exceeded", "rate_limit_error", "resource_exhausted"}:
            return True
        if status_of(e) is None and re.search(r"rate[ _]limit|too many requests|resource_exhausted", str(e).lower()):
            return True
    return False


def is_retriable(error: BaseException) -> bool:
    """Another model may succeed where this one failed."""
    chain = _chain(error)
    if any(isinstance(e, UnsafeToRetry) or hasattr(e, "sutra_tool") for e in chain):
        return False
    if isinstance(error, CliAgentError):
        return error.unavailable
    if isinstance(error, (EmptyCompletionError, TimeoutError, ConnectionError)):
        return True
    for e in _model_error(error):
        status = status_of(e)
        if status == 500 and is_too_large(error):
            return False  # shortened instead
        # 401: this provider's key is no longer valid; another provider has another key. Not 403, which can be a
        # provider's refusal of the question itself.
        if status in _BUSY or status in (401, 404, 410) or _codes(e) & _GONE_CODES:
            return True
        if isinstance(e, httpx.TransportError) or type(e).__name__ in ("APIConnectionError", "APITimeoutError"):
            return True
        if status in (None, 400, 403) and _GONE_TEXT.search(str(e).lower()):
            return True
    return False
