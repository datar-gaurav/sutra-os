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
    assert result["model"]["reason"] == model_choice.FULL
    events = [e async for e in orchestrator.stream_message("a", "q", turn=world["_run"])]
    models = [e for e in events if e["type"] == "model"]
    assert [m["model"] for m in models] == ["one", "two"]
    assert "instead_of" not in models[0] and models[1]["instead_of"]["model"] == "one"
    assert model_choice.switch_note(models[1]) == "[Answered by two instead of one: its limit is reached.]"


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
    assert model_choice.describe(("openrouter", "two"), wanted, {})["reason"] == model_choice.FULL
    world["_values"]["model_fallback"] = "off"
    with pytest.raises(smart_router.SmartRouterError):
        await smart_router.resolve_model("p", 1, Db())


async def test_hidden_fallbacks_are_gone():
    import inspect

    from app.agents import factory

    assert "with_fallbacks(" not in inspect.getsource(factory)


async def test_voice_agent_must_be_private_until_cloud_is_allowed(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api.routes import assistant

    values = {"default_typed_agent": "", "default_voice_agent": "", "voice_cloud_allowed": False}
    monkeypatch.setattr(sys_settings, "get", values.get)

    async def update(_db, new):
        values.update(new)

    async def about(_db, id_):
        return {"agent_id": id_, "name": id_, "private": id_ == "mine"} if id_ in ("mine", "cloud") else None

    monkeypatch.setattr(sys_settings, "update", update)
    monkeypatch.setattr(assistant, "_about", about)
    person, key = SimpleNamespace(via="session"), SimpleNamespace(via="api_key")

    async def put(who=person, **kw):
        return await assistant.set_defaults(assistant.Defaults(**kw), db=None, caller=who)

    with pytest.raises(HTTPException) as no:
        await put(voice_agent_id="cloud")
    assert no.value.status_code == 422
    for who, kw, status in [(key, {"typed_agent_id": "cloud"}, 403), (person, {"typed_agent_id": "gone"}, 404)]:
        with pytest.raises(HTTPException) as no:
            await put(who, **kw)
        assert no.value.status_code == status
    assert (await put(voice_agent_id="mine", typed_agent_id="cloud"))["typed"]["name"] == "cloud"
    assert (await put(voice_agent_id="cloud", voice_cloud_allowed=True))["voice"]["name"] == "cloud"
    with pytest.raises(HTTPException):  # it can't be taken back under a cloud agent
        await put(voice_cloud_allowed=False)
    assert values["default_voice_agent"] == "cloud"


async def test_says_when_a_local_model_must_be_loaded(monkeypatch):
    import httpx

    from app.core import local_models

    urls = {"kept": "http://host.docker.internal:8090/qwen/v1", "plain": "http://127.0.0.1:8080/v1", "cloud": "https://api.example.com/qwen/v1"}
    monkeypatch.setattr(local_models.llm_registry, "base_url", urls.get)
    state, asked = ["stopped"], []

    def answer(request):
        asked.append(str(request.url))
        return httpx.Response(200, json={"models": {"qwen": {"state": state[0]}}})

    real = httpx.AsyncClient
    monkeypatch.setattr(local_models.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer)))
    assert await local_models.must_start("kept")
    state[0] = "ready"
    assert not await local_models.must_start("kept")
    assert not await local_models.must_start("plain") and not await local_models.must_start("cloud")
    assert asked == ["http://host.docker.internal:8090/status"] * 2


def test_the_reason_is_ours_and_not_the_providers_text():
    class Failed(Exception):
        def __init__(self, status):
            super().__init__("my key is sk-123")
            self.status_code = status

    assert [model_choice.why(Failed(s)) for s in (404, 401, 403, 429, 500, None, "invalid")] == [
        model_choice.GONE, model_choice.KEY, model_choice.KEY, model_choice.FULL, *[model_choice.FAILED] * 3]


async def test_only_a_turn_on_a_local_model_holds_local_work_back(world, monkeypatch):
    from app.core.priority import PriorityGate, background_scope

    gate = PriorityGate()
    monkeypatch.setattr(orch, "priority_gate", gate)
    held = []
    original = orch.switch_note
    monkeypatch.setattr(orch, "switch_note", lambda e: held.append(gate.active) or original(e))

    async def at_each_model():
        held.clear()
        async for e in orchestrator.stream_message("a", "q", turn=world["_run"]):
            if e["type"] == "token":
                held.append(gate.active)
        assert gate.active == 0
        return held[-1]

    assert await at_each_model() == 0
    world["fallback_provider"] = "local"  # moved from a hosted model to one here
    assert await at_each_model() == 1
    await orchestrator.route_message("a", "q", turn=world["_run"])
    assert gate.active == 0 and gate.idle_seconds() < 5

    with gate.turn(local=None) as turn:
        turn.uses(True), turn.uses(True)
        assert gate.active == 1
        turn.uses(False), turn.uses(False)
        assert gate.active == 0
    turn.uses(True)  # over
    assert gate.active == 0
    with background_scope(), gate.turn(local=None) as turn:
        turn.uses(True)
        assert (gate.active, gate.background_runs) == (0, 1)
    assert gate.background_runs == 0


async def test_this_mac_or_the_cloud_in_one_step(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api.routes import assistant
    agents = {"here": True, "there": False}
    values = {"default_typed_agent": "there", "default_voice_agent": "here"}

    async def about(_db, agent_id):
        return {"agent_id": agent_id, "name": agent_id, "private": agents[agent_id]} if agent_id in agents else None

    async def update(_db, given):
        values.update(given)

    monkeypatch.setattr(assistant, "_about", about)
    monkeypatch.setattr(sys_settings, "get", values.get)
    monkeypatch.setattr(sys_settings, "update", update)
    caller = SimpleNamespace(via="session")

    async def put(**given):
        return await assistant.set_defaults(assistant.Defaults(**given), None, caller)

    assert (await put(typed_where="local"))["typed"]["agent_id"] == "here"
    assert (await put(typed_where="cloud"))["typed"]["agent_id"] == "there"  # remembered
    with pytest.raises(HTTPException) as refused:
        await put(voice_where="cloud")
    assert refused.value.status_code == 422 and values["default_voice_agent"] == "here"
    assert (await put(voice_where="cloud", voice_cloud_allowed=True))["voice"]["agent_id"] == "there"
    agents.pop("here")
    with pytest.raises(HTTPException) as refused:
        await put(typed_where="local")
    assert refused.value.status_code == 404


async def test_a_local_model_is_loaded_while_somebody_speaks_and_no_other(monkeypatch):
    import httpx

    from app.core import local_models

    urls = {"kept": "http://host.docker.internal:8090/qwen/v1", "cloud": "https://api.example.com/qwen/v1"}
    monkeypatch.setattr(local_models.llm_registry, "base_url", urls.get)
    monkeypatch.setattr(local_models.llm_registry, "_get_api_key", lambda p: "k")
    state, asked = ["stopped"], []

    def answer(request):
        asked.append((request.method, str(request.url), request.headers.get("Authorization"), request.content))
        return httpx.Response(202 if request.method == "POST" else 200, json={"models": {"qwen": {"state": state[0]}}})

    real = httpx.AsyncClient
    monkeypatch.setattr(local_models.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer)))
    assert await local_models.start_early("kept")
    assert asked[-1] == ("POST", "http://host.docker.internal:8090/qwen/prewarm", "Bearer k", b"")
    state[0] = "ready"
    assert not await local_models.start_early("kept") and not await local_models.start_early("cloud")
    assert [a[0] for a in asked] == ["GET", "POST", "GET"]

    started = []

    async def agent(db, agent_id):
        return {"mine": {"private": True, "provider": "kept"}, "cloud": {"private": False, "provider": "cloud"}}.get(agent_id)

    async def start(provider):
        started.append(provider)
        return True

    from app.api.routes import assistant

    monkeypatch.setattr(assistant, "_about", agent)
    monkeypatch.setattr(assistant.local_models, "start_early", start)
    assert [await assistant.soon(assistant.Soon(agent_id=i), db=None) for i in ("mine", "cloud", "gone")] == [
        {"starting": True}, {"starting": False}, {"starting": False}]
    assert started == ["kept"]
