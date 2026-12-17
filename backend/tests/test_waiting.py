"""Nobody waits for a busy provider while another model can answer."""

from types import SimpleNamespace

import httpx
import openai
import pytest

from app.core import orchestrator as orch
from app.core.execution_profile import profile_scope
from app.core.llm_registry import llm_registry
from app.core.model_errors import is_retriable

SLOTS = [{"provider": p, "model": m} for p, m in (("groq", "a"), ("nvidia_nim", "b"), ("qwen-local", "c"))]
A, B, C = (("groq", "a"), ("nvidia_nim", "b"), ("qwen-local", "c"))


class Db:
    async def get(self, *_a):
        return SimpleNamespace(get_slots=lambda: SLOTS)


@pytest.mark.parametrize("chosen,failed,private,expected", [
    (A, (), False, True), (B, (A,), False, True), (C, (A, B), False, False), (A, (B, C), False, False),
    (C, (), True, False), (("x", "gone"), (), False, False),
])
async def test_whether_another_can_answer(monkeypatch, chosen, failed, private, expected):
    monkeypatch.setattr(orch, "model_is_local", lambda p, m: p == "qwen-local")
    with profile_scope(private):
        assert await orch.others_can_answer("p", chosen, failed, Db()) is expected


async def test_not_when_switching_is_off(monkeypatch):
    monkeypatch.setattr(orch, "may_switch", lambda: False)
    assert not await orch.others_can_answer("p", A, (), Db())


@pytest.mark.parametrize("provider", ["groq", "openai", "openrouter", "nvidia_nim", "google", "anthropic"])
def test_the_client_gives_up_at_once(monkeypatch, provider):
    monkeypatch.setattr(llm_registry, "_get_api_key", lambda *a: "key")
    with profile_scope(False):
        assert llm_registry.get_chat_model(provider, "m", patient=False).max_retries == 0
        assert llm_registry.get_chat_model(provider, "m").max_retries != 0


@pytest.mark.parametrize("status,body,expected", [
    (410, {}, True), (500, {}, True), (404, {}, True), (500, {"message": "context size exceeded"}, False),
    (400, {"code": "tool_use_failed"}, True), (400, {"code": "invalid_request"}, False), (401, {}, True), (403, {}, False),
])
def test_when_another_model_is_asked(status, body, expected):
    response = httpx.Response(status, request=httpx.Request("POST", "http://x"))
    assert is_retriable(openai.APIStatusError(body.get("message", "x"), response=response, body=body)) is expected
