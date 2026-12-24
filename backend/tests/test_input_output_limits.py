"""Providers that count input and output tokens a minute apart (Groq: ITPM and OTPM)."""

from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from app.core import usage_tracker
from app.core.callbacks import UsageCallbackHandler

pytestmark = pytest.mark.asyncio


class Redis:
    def __init__(self):
        self.values: dict[str, int] = {}

    def pipeline(self):
        return self

    def incrby(self, key, value):
        self.values[key] = self.values.get(key, 0) + value

    def expire(self, *_a):
        pass

    async def execute(self):
        pass

    async def get(self, key):
        return self.values.get(key)

    async def mget(self, *keys):
        return [self.values.get(k) for k in keys]


@pytest.fixture
def redis(monkeypatch):
    fake = Redis()

    async def get_redis():
        return fake

    monkeypatch.setattr(usage_tracker, "get_redis", get_redis)
    monkeypatch.setattr(usage_tracker, "_rate_limit_cache", {"groq:q": {"itpm": 7000, "otpm": 1000, "refresh_interval_hours": 24}})
    return fake


async def test_input_and_output_are_counted_and_checked_apart(redis):
    assert await usage_tracker.check_capacity("groq", "q", 3500) == (True, "")
    await usage_tracker.record_call("groq", "q", 3600, 120)
    room, why = await usage_tracker.check_capacity("groq", "q", 3500)
    assert not room and "input tokens a minute" in why
    assert (await usage_tracker.check_capacity("groq", "q", 3000))[0]
    await usage_tracker.record_call("groq", "q", 10, 900)
    room, why = await usage_tracker.check_capacity("groq", "q", 10)
    assert not room and "output tokens a minute" in why
    usage = await usage_tracker.get_current_usage("groq", "q")
    assert usage["itpm"] == 3610 and usage["otpm"] == 1020


async def test_a_model_without_separate_limits_is_unchanged(redis):
    await usage_tracker.record_call("groq", "other", 99999, 99999)
    assert await usage_tracker.check_capacity("groq", "other", 99999) == (True, "")


async def test_every_call_of_a_turn_counts_with_what_the_provider_reported(redis, monkeypatch):
    import app.core.callbacks as callbacks

    class Session:  # the daily request count isn't what this is about
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def execute(self, *_a, **_k):
            class R:
                def scalars(self):
                    return self

                def all(self):
                    return []

                def scalar_one_or_none(self):
                    return None

            return R()

        async def commit(self):
            pass

    monkeypatch.setattr(callbacks, "async_session_factory", Session)
    handler = UsageCallbackHandler()
    for given, made in ((3000, 40), (3400, 200)):  # a turn with a tool: two calls
        run = uuid4()
        await handler.on_chat_model_start({}, [[HumanMessage("x")]], run_id=run, tags=["provider:groq", "model:q"])
        message = AIMessage("ok", usage_metadata={"input_tokens": given, "output_tokens": made, "total_tokens": given + made})
        await handler.on_llm_end(LLMResult(generations=[[ChatGeneration(message=message)]]), run_id=run)
    usage = await usage_tracker.get_current_usage("groq", "q")
    assert usage["itpm"] == 6400 and usage["otpm"] == 240 and handler.calls == 2
