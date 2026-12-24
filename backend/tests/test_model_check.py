"""Models that a provider no longer offers are found, and a provider that can't be asked isn't blamed."""

import httpx
import pytest

from app.core import model_check as mc


@pytest.mark.parametrize("answer,expected", [
    (httpx.Response(200, json={"data": [{"id": "qwen/a"}]}), ({"qwen/a"}, "")),
    (httpx.Response(200, json={"models": [{"name": "models/gemini"}]}), ({"gemini", "models/gemini"}, "")),
    (httpx.Response(401, json={"error": "key sk-123"}), (None, "it doesn't accept the key")),
    (httpx.Response(500), (None, "it couldn't be reached")),
])
async def test_lists(monkeypatch, answer, expected):
    sent = []

    def reply(request):
        sent.append(request)
        answer.request = request
        return answer

    real = httpx.AsyncClient
    monkeypatch.setattr(mc.llm_registry, "provider_type", lambda p: "groq")
    monkeypatch.setattr(mc.llm_registry, "_get_api_key", lambda p: "k")
    monkeypatch.setattr(mc.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(reply)))
    assert await mc._offered("Groq") == expected
    assert str(sent[0].url) == mc._LISTS["groq"] and not sent[0].content
