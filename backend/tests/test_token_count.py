"""What a turn used is counted completely, because the daily limit is only as good as the count."""

from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from app.core.callbacks import UsageCallbackHandler, spent
from app.core.execution_profile import profile_scope
from app.core.llm_registry import llm_registry


def result(text="", usage=None, output=None):
    return LLMResult(generations=[[ChatGeneration(message=AIMessage(text, usage_metadata=usage))]], llm_output=output)


async def test_all_calls_of_a_turn_count():
    first, second = UsageCallbackHandler(), UsageCallbackHandler()
    await first.on_llm_end(result(usage={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}), run_id=uuid4())
    await first.on_llm_end(result(output={"token_usage": {"prompt_tokens": 200, "completion_tokens": 20}}), run_id=uuid4())
    await second.on_llm_end(result(usage={"input_tokens": 5, "output_tokens": 1, "total_tokens": 6}), run_id=uuid4())
    assert (first.input_used, first.tokens_used) == (300, 330)
    assert spent([first, second], 9) == {"total_tokens": 336, "input_tokens": 305}
    assert spent([], 9) == {"total_tokens": None, "input_tokens": 9}


async def test_a_provider_that_says_nothing_is_estimated():
    count, run, failed = UsageCallbackHandler(), uuid4(), uuid4()
    tools = [{"name": "x" * 400}]
    for r in (run, failed):
        await count.on_chat_model_start({}, [[HumanMessage("a" * 400)]], run_id=r, invocation_params={"tools": tools})
    await count.on_llm_error(ValueError(), run_id=failed)
    await count.on_llm_end(result("b" * 400), run_id=run)
    assert 200 <= count.input_used <= 210 and count.tokens_used == count.input_used + 100 and not count._asked


@pytest.mark.parametrize("provider", ["openrouter", "nvidia_nim"])
def test_streams_are_asked_for_their_count(monkeypatch, provider):
    monkeypatch.setattr(llm_registry, "_get_api_key", lambda *a: "key")
    with profile_scope(False):
        assert llm_registry.get_chat_model(provider, "m").stream_usage is True
