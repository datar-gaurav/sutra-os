"""Memories are written even when the model the agent chats with is gone, and a private agent's stay here."""

from types import SimpleNamespace

import pytest

from app.core import memory_extraction as me, smart_router, usage_tracker
from app.core.system_settings import sys_settings

SLOTS = {"memory": [("groq", "small"), ("nvidia_nim", "other")], "chat": [("groq", "chat")]}


class Db:
    async def commit(self):
        pass


@pytest.fixture
def world(monkeypatch):
    asked, values = [], {"memory_purpose": "memory", "model_fallback": "say"}

    async def resolve(purpose_id, _tokens, _db, exclude=None):
        asked.append(purpose_id)
        for slot in SLOTS[purpose_id]:
            if slot not in exclude:
                return slot
        raise smart_router.SmartRouterError(purpose_id, ["full"])

    async def record(*a):
        pass

    real = sys_settings.get
    monkeypatch.setattr(sys_settings, "get", lambda k: values.get(k, real(k)))
    monkeypatch.setattr(smart_router, "resolve_model", resolve)
    monkeypatch.setattr(usage_tracker, "record_usage", record)
    return SimpleNamespace(asked=asked, values=values)


def agent(profile="standard", purpose="chat"):
    return SimpleNamespace(id="a", purpose_id=purpose, llm_provider="qwen-local", llm_model="local", execution_profile=profile,
                           capabilities=None)


async def run(who, broken=()):
    used = []

    async def work(provider, model):
        used.append((provider, model))
        if broken == "all" or (provider, model) in broken:
            raise RuntimeError("gone")
        return "ok"

    try:
        return await me._with_a_model(Db(), who, work), used
    except RuntimeError as e:
        return str(e), used


async def test_its_own_purpose_comes_first(world):
    assert await run(agent()) == ("ok", [("groq", "small")])


async def test_the_next_one_takes_over_then_the_agents_own(world):
    broken = {("groq", "small"), ("nvidia_nim", "other")}
    assert await run(agent(), broken) == ("ok", [("groq", "small"), ("nvidia_nim", "other"), ("groq", "chat")])


async def test_it_ends_with_the_real_reason(world):
    result, used = await run(agent(), "all")
    assert result == "gone" and len(used) == 3


async def test_no_switch_when_switched_off(world):
    world.values["model_fallback"] = "off"
    assert (await run(agent(), "all"))[1] == [("groq", "small")]


async def test_a_private_agent_only_uses_its_own(world):
    assert await run(agent("private_local", None), "all") == ("gone", [("qwen-local", "local")])
    assert world.asked == []


async def test_a_deleted_purpose_doesnt_matter(world):
    world.values["memory_purpose"] = ""
    assert await run(agent()) == ("ok", [("groq", "chat")])


def test_memories_wait_for_about_two_days():
    from datetime import timedelta

    from app.core.job_runner import _LONGEST_WAIT, KINDS

    n = KINDS["memory_extract"].attempts
    waited = sum((min(timedelta(seconds=30 * 2**i), _LONGEST_WAIT) for i in range(1, n)), timedelta())
    assert timedelta(days=1) < waited < timedelta(days=4)
