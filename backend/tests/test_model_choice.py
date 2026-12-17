"""A turn never moves to another model unnoticed."""

import pytest

from app.core import model_choice, orchestrator as orch
from app.core.agent_manager import agent_manager
from app.core.execution_profile import profile_scope
from app.core.orchestrator import orchestrator
from app.core.system_settings import sys_settings

pytestmark = pytest.mark.asyncio
AGENT = {"id": "a", "name": "A", "llm_provider": "groq", "llm_model": "one", "fallback_provider": "openrouter",
         "fallback_model": "two", "execution_profile": "standard"}


class Busy(Exception):
    status_code = 429


@pytest.fixture
def world(monkeypatch):
    """Model "one" is busy, "two" answers."""
    from app.core import circuit_breaker
    from app.core.llm_registry import llm_registry

    monkeypatch.setattr(llm_registry, "get_chat_model", lambda **kw: kw["model"])
    info = dict(AGENT)
    monkeypatch.setitem(agent_manager._running_agents, "a", {"shell": object(), "config": info})
    monkeypatch.setattr(model_choice, "model_is_local", lambda p, m: p == "local")
    monkeypatch.setattr(orch, "is_retriable", lambda e: isinstance(e, Busy))
    used = []

    class Executor:
        def __init__(self, model):
            self.model = model or info["llm_model"]

        async def ainvoke(self, given, **_k):
            from langchain_core.messages import AIMessage

            used.append(self.model)
            if self.model == "one":
                raise Busy("busy")
            return {"messages": [*given["messages"], AIMessage(f"from {self.model}")]}

        async def astream_events(self, *_a, **_k):
            from langchain_core.messages import AIMessageChunk

            used.append(self.model)
            if self.model == "one":
                raise Busy("busy")
            yield {"event": "on_chat_model_stream", "data": {"chunk": AIMessageChunk(f"from {self.model}")}}

    monkeypatch.setattr("app.agents.factory.build_executor_for_turn", lambda shell, llm_override=None, **kw: Executor(llm_override))
    values = {"model_fallback": "say", "llm_retry_max_retries": 0}
    real = sys_settings.get
    monkeypatch.setattr(sys_settings, "get", lambda k: values.get(k, real(k)))

    async def nothing(*a, **k):
        return None

    monkeypatch.setattr("app.core.usage_tracker.record_usage", nothing)
    monkeypatch.setattr(orch.prompt_cache, "get", nothing)
    monkeypatch.setattr(orch.prompt_cache, "set", nothing)
    circuit_breaker._breakers.clear() if hasattr(circuit_breaker, "_breakers") else None

    class Run:
        saver = tool_call = None

        def config(self, **kw):
            return kw

        async def next_input(self, _e, messages):
            return {"messages": messages}

        async def tools_done(self, *_a):
            return []

        async def may_start_over(self, *_a):
            return False

        async def starting_messages(self, m):
            return m

    info["_run"], info["_used"], info["_values"] = Run(), used, values
    return info


async def test_switch_is_said(world):
    result = await orchestrator.route_message("a", "q", turn=world["_run"])
    assert result["output"] == "from two" and world["_used"] == ["one", "two"]
    assert result["model"]["instead_of"] == {"provider": "groq", "model": "one"}
    assert result["model"]["reason"] == model_choice.FAILED
    events = [e async for e in orchestrator.stream_message("a", "q", turn=world["_run"])]
    models = [e for e in events if e["type"] == "model"]
    assert [m["model"] for m in models] == ["one", "two"]
    assert "instead_of" not in models[0] and models[1]["instead_of"]["model"] == "one"
    assert model_choice.switch_note(models[1]) == "[Answered by two instead of one: it didn't answer.]"


async def test_switch_can_be_turned_off(world):
    world["_values"]["model_fallback"] = "off"
    result = await orchestrator.route_message("a", "q", turn=world["_run"])
    assert result["error"] and world["_used"] == ["one"]


async def test_private_agent_never_moves(world):
    with profile_scope(True):
        assert model_choice.alternatives(world) == []


async def test_purpose_takes_only_its_first_choice_when_off(world, monkeypatch):
    from app.core import smart_router

    class Purpose:
        name = "Quick"

        def get_slots(self):
            return [{"provider": "groq", "model": "one"}, {"provider": "openrouter", "model": "two"}]

    class Db:
        async def get(self, *_a):
            return Purpose()

    async def capacity(provider, model, *_a, **_k):
        return model == "two", "limit"

    monkeypatch.setattr(smart_router, "check_capacity", capacity)
    assert await smart_router.resolve_model("p", 1, Db()) == ("openrouter", "two")
    wanted = await model_choice.first_choice(world, "p", Db())
    assert model_choice.describe(("openrouter", "two"), wanted, set())["reason"] == model_choice.FULL
    world["_values"]["model_fallback"] = "off"
    with pytest.raises(smart_router.SmartRouterError):
        await smart_router.resolve_model("p", 1, Db())


async def test_hidden_fallbacks_are_gone():
    import inspect

    from app.agents import factory

    assert "with_fallbacks(" not in inspect.getsource(factory)
