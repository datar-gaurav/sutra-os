"""What the benchmark through Dash on 17 December found: agents that don't exist, a request too large
for Groq, a stand-in note naming the wrong model, and a one-off request remembered as a preference."""

import pytest

from app.core import model_choice, usage_tracker
from app.tools import agent_tools

pytestmark = pytest.mark.asyncio


class Manager:
    _running_agents = {
        "c": {"config": {"name": "Claude Haiku", "description": "Only answers: quick questions"}},
        "d": {"config": {"name": "Dash", "description": None}},
    }

    def get_running_agents(self):
        return list(self._running_agents)


@pytest.fixture
def agents(monkeypatch):
    import app.core.agent_manager as am

    monkeypatch.setattr(am, "agent_manager", Manager())


async def test_it_learns_which_agents_exist(agents):
    listed = await agent_tools.ask_agent_async.ainvoke({"agent_name": "?", "message": ""})
    assert "- Claude Haiku: Only answers: quick questions" in listed and "- Dash" in listed


async def test_an_unknown_agent_gets_the_list(agents):
    for tool, args in ((agent_tools.ask_agent_async, {"message": "hi"}),
                       (agent_tools.discuss_with_agent_async, {"initial_message": "hi", "max_turns": 1})):
        answer = await tool.ainvoke({"agent_name": "CoderAgent", **args})
        assert "not running" in answer and "Claude Haiku" in answer


def test_a_line_copied_from_the_list_finds_the_agent():
    assert agent_tools._name("- Claude Haiku: Only answers: quick questions") == "claude haiku"
    assert agent_tools._name(" Claude Haiku ") == "claude haiku"


def test_no_made_up_agent_is_named_as_an_example():
    for tool in (agent_tools.ask_agent_async, agent_tools.discuss_with_agent_async, agent_tools.control_agent_async):
        text = tool.description + str(tool.args)
        assert "James" not in text and "CoderAgent" not in text


def test_a_request_asks_for_no_more_output_than_the_provider_allows(monkeypatch):
    from app.core.llm_registry import llm_registry

    monkeypatch.setattr(usage_tracker, "_rate_limit_cache", {"groq:capped": {"max_output": 1000}})
    monkeypatch.setattr(llm_registry, "_get_api_key", lambda *_a: "k", raising=False)
    monkeypatch.setattr(llm_registry, "provider_type", lambda _p: "openai")
    assert llm_registry.get_chat_model("groq", "capped", max_tokens=4096).max_tokens == 1000
    assert llm_registry.get_chat_model("groq", "capped", max_tokens=600).max_tokens == 600
    assert llm_registry.get_chat_model("groq", "free", max_tokens=4096).max_tokens == 4096


async def test_without_a_session_the_purpose_still_names_the_first_choice(monkeypatch):
    """Another agent asks: route_message gets no session, and the note must not name the agent's old model."""
    import app.db.session as session

    class Purpose:
        def get_slots(self):
            return [{"provider": "claude_code", "model": "haiku"}]

    class Db:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, *_a):
            return Purpose()

    monkeypatch.setattr(session, "async_session_factory", Db)
    info = {"llm_provider": "ollama", "llm_model": "kev:4b-mlx-bf16"}
    assert await model_choice.first_choice(info, "p", None) == ("claude_code", "haiku")
    assert await model_choice.first_choice(info, None, None) == ("ollama", "kev:4b-mlx-bf16")
