"""S2A: a voice turn may only call listed tools that just read."""

import pytest

from app.api.routes import chat
from app.api.schemas import ChatRequest
from app.config import settings
from app.core import execution_profile as ep
from app.core.agent_manager import agent_manager
from app.core.read_only_tools import is_read_only
from app.core.system_settings import sys_settings
from tests.test_model_guards import TOOL_CALL, env, said, stream, text  # noqa: F401  (env is a fixture)


def offered(request):
    return [t["function"]["name"] for t in request.get("tools", [])]


@pytest.mark.parametrize("allowlist", [[], ["list_tasks"], ["send_note"]])
async def test_a_tool_with_effects_is_never_offered_or_run(env, allowlist):  # noqa: F811
    agent = await env.agent()
    env.main.script = [[TOOL_CALL], [text("I can't do that here")]]  # the model asks for it anyway
    with ep.tool_limit(allowlist):
        chunks = await stream(agent)
    assert "send_note" not in offered(env.main.requests[0])
    assert env.sent == [], chunks
    env.main.script = []
    await stream(agent)
    assert offered(env.main.requests[-1]) == ["send_note"]  # other turns keep their tools


async def test_the_user_can_list_more_tools_that_only_read(env):  # noqa: F811
    env.mp.setitem(sys_settings._overrides, "read_only_tools", "send_note, mcp_abc_events")
    agent = await env.agent()
    env.main.script = [[TOOL_CALL], [text("done")]]
    with ep.tool_limit(["send_note"]):
        assert said(await stream(agent)) == "done"
    assert env.sent == [1]


def test_limits_only_tighten():
    with ep.tool_limit(["list_tasks", "get_task"]):
        with ep.tool_limit(["list_tasks", "read_file"]):
            assert ep.allowed_tool_ids(["list_tasks", "get_task", "read_file"], {}) == ["list_tasks"]
        with ep.tool_limit(None):
            assert ep.allowed_tool_ids(["get_task", "read_file"], {}) == ["get_task"]
    assert ep.allowed_tool_ids(["send_email"], {}) == ["send_email"]


def test_reading_mail_marks_it_read_so_it_is_not_read_only():
    assert not is_read_only("read_emails")


async def test_the_request_limits_the_turn():
    with chat._turn_options(ChatRequest(agent_id="a", message="x", tool_allowlist=["list_tasks"])):
        assert ep.tools_limited()
    with chat._turn_options(ChatRequest(agent_id="a", message="x")):
        assert not ep.tools_limited()


async def test_capabilities(env):  # noqa: F811
    agent = await env.agent(execution_profile="private_local")
    found = await chat.chat_capabilities(agent, None)
    assert (found["tool_allowlist"], found["running"], found["private"]) == (True, True, True)
    await agent_manager.stop_agent(agent)
    assert (await chat.chat_capabilities(agent, None))["running"] is False


async def test_command_line_agents_are_refused(env, monkeypatch):  # noqa: F811
    async def acquire(*a, **k):
        return "codex", "gpt", 24

    monkeypatch.setattr("app.core.llm_queue.acquire_model", acquire)
    agent = await env.agent(purpose_id="p")
    from app.core.orchestrator import orchestrator

    monkeypatch.setattr(settings, "cli_agents_mode", "agent")
    with ep.tool_limit([]), pytest.raises(RuntimeError, match="command-line"):
        await orchestrator._resolve_executor_for_request(agent, 10, object())
    monkeypatch.setattr(settings, "cli_agents_mode", "chat")  # then it has no tools to misuse
    with ep.tool_limit([]):
        assert (await orchestrator._resolve_executor_for_request(agent, 10, object()))[1] == "codex"


async def test_the_model_is_told_about_the_limits(env):  # noqa: F811
    """A small model otherwise claims to have done what it has no tool for."""
    agent = await env.agent()
    last = lambda: env.main.requests[-1]["messages"][-1]["content"]  # noqa: E731
    with chat._turn_options(ChatRequest(agent_id="a", message="x", tool_allowlist=[], input_mode="voice")):
        await stream(agent)
    assert "Never say that you did it" in last() and "read aloud" in last()
    await stream(agent)
    assert "Never say that you did it" not in last() and "read aloud" not in last()
