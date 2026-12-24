"""S1.2: several endpoints per provider type."""

import httpx
import pytest

from app.core.llm_registry import LLMRegistry


@pytest.fixture
def reg(monkeypatch):
    monkeypatch.delenv("OPENAI_COMPATIBLE_API_KEY", raising=False)
    r = LLMRegistry()
    r.register_provider("local-fast", "openai_compatible", "key-a", "http://localhost:8080/v1",
                        context_window=8192)
    r.register_provider("local-reasoning", "openai_compatible", "key-b", "http://localhost:8090/v1")
    return r


def _target(llm):
    return str(llm.openai_api_base), llm.openai_api_key.get_secret_value()


def test_endpoints_keep_their_own_url_and_key(reg):
    assert _target(reg.get_chat_model("local-fast", "m")) == ("http://localhost:8080/v1", "key-a")
    assert _target(reg.get_chat_model("local-reasoning", "m")) == ("http://localhost:8090/v1", "key-b")


def test_type_resolves_to_first_then_to_default_never_last(reg):
    assert reg.resolve("openai_compatible")["name"] == "local-fast"
    reg.register_provider("third", "openai_compatible", "k", "http://localhost:1/v1")
    assert reg.resolve("openai_compatible")["name"] == "local-fast"
    reg.register_provider("local-reasoning", "openai_compatible", "key-b",
                          "http://localhost:8090/v1", is_default=True)
    assert reg.resolve("openai_compatible")["name"] == "local-reasoning"


def test_named_endpoint_never_borrows_a_key(reg, monkeypatch):
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "other-server")
    reg.register_provider("keyless", "openai_compatible", "", "http://localhost:1/v1")
    assert _target(reg.get_chat_model("keyless", "m"))[1] == "not-needed"


def test_usage_is_tagged_per_endpoint(reg):
    assert "provider:local-fast" in reg.get_chat_model("local-fast", "m").tags


def test_context_limit_uses_endpoint_size(reg, monkeypatch):
    from app.core import llm_registry as mod
    from app.core.token_guard import get_context_limit

    monkeypatch.setattr(mod, "llm_registry", reg)
    assert get_context_limit("local-fast", "m") == int(8192 * 0.8)
    assert get_context_limit("local-reasoning", "m") == int(32768 * 0.8)


def test_legacy_type_view(reg):
    assert reg._providers["openai_compatible"]["api_key"] == "key-a"


def test_unknown_provider_is_an_error(reg):
    with pytest.raises(ValueError):
        reg.get_chat_model("nope", "m")


@pytest.mark.parametrize("code,expected", [(200, "up"), (401, "unauthorized"), (503, "down")])
async def test_health_is_per_endpoint(reg, monkeypatch, code, expected):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(code, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        "app.core.llm_registry.httpx.AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    assert (await reg.check_health("local-reasoning"))["status"] == expected
    assert seen["auth"] == "Bearer key-b"
    assert reg.resolve("local-fast")["health"] is None
