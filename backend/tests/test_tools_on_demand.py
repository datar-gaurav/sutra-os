"""Agents with many tools describe only those a turn needs, and may still use all of them."""

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool

from app.agents import factory, tools_on_demand as tod
from app.core import execution_profile as ep
from app.core.action_policy import classify


def tool(name, text="Does it.", filler=0):
    async def run(query: str = "") -> str:
        return f"{name} ran"

    return StructuredTool.from_function(coroutine=run, name=name, description=text + " x" * filler)


NAMES = ["send_email", "read_emails", "gdrive_search_files", "create_task", "list_tasks", "list_workflows",
         "execute_workflow", "ask_agent", "save_memory", "search_memory", "feedhive_run_trigger"]
MANY = [tool(n, filler=600) for n in NAMES]


def described(tools, *messages):
    return {t.name for t in tod.choose(tools, messages)}


def test_few_tools_are_all_described():
    few = [tool(n) for n in NAMES]
    assert tod.offered("model", few) == ("model", few)


@pytest.mark.parametrize("question,expected", [
    ("Why is the sky blue?", set()),
    ("Send Sam an email about lunch", {"send_email", "read_emails"}),
    ("Look in my Drive", {"gdrive_search_files"}),
    ("Which tasks are open?", {"create_task", "list_tasks"}),
    ("run the Monday workflow", {"list_workflows", "execute_workflow"}),
])
def test_the_question_decides(question, expected):
    assert described([tool(n) for n in NAMES], HumanMessage(question)) == expected | {"ask_agent", "save_memory", "search_memory"}


def test_room_is_limited():
    tools = [tool(f"email_{i}", filler=600) for i in range(12)]
    chosen = tod.choose(tools, [HumanMessage("email")])
    assert 0 < sum(tod.size(t) for t in chosen) <= tod.ROOM


def test_opened_and_used_tools_stay():
    opened = AIMessage("", tool_calls=[{"name": "open_tools", "args": {"names": ["list_workflows", 7]}, "id": "1"}])
    used = AIMessage("", tool_calls=[{"name": "create_task", "args": {}, "id": "2"}])
    assert {"list_workflows", "create_task"} <= described(MANY, HumanMessage("hello"), opened, used)


class Model(GenericFakeChatModel):
    seen: list = []

    def bind_tools(self, tools, **_):
        self.seen.append({t.name for t in tools})
        return self


def agent(monkeypatch, tools, config=None, hook=None):
    monkeypatch.setattr(factory, "get_tools_by_ids", lambda ids, agent_id=None: [t for t in tools if t.name in ids])
    monkeypatch.setattr(factory.llm_registry, "provider_supports_tools", lambda p: True)
    replies = iter([
        AIMessage("", tool_calls=[{"name": "open_tools", "args": {"names": ["feedhive_run_trigger", "nothing"]}, "id": "1"}]),
        AIMessage("", tool_calls=[{"name": "feedhive_run_trigger", "args": {}, "id": "2"}]),
        AIMessage("done")])
    model = Model(messages=replies, seen=[])
    config = {"id": "a", "execution_profile": "standard", "capabilities": None, **(config or {})}
    shell = factory.AgentShell("a", config, "Be good.", [t.name for t in tools], llm=model, effective_provider="groq",
                               private=config["execution_profile"] == "private_local")
    return model, factory.build_executor_for_turn(shell, tool_hook=hook)


async def test_a_tool_can_be_opened_and_every_call_is_checked(monkeypatch):
    checked = []

    async def hook(request, execute):
        checked.append(request.tool_call["name"])
        return await execute(request)

    model, graph = agent(monkeypatch, MANY, hook=hook)
    out = (await graph.ainvoke({"messages": [HumanMessage("hello")]}))["messages"]
    assert "feedhive_run_trigger" not in model.seen[0] and "feedhive_run_trigger" in model.seen[1]
    assert checked == ["open_tools", "feedhive_run_trigger"]
    results = [m.content for m in out if isinstance(m, ToolMessage)]
    assert "no tool named nothing" in results[0] and results[1] == "feedhive_run_trigger ran"


async def test_a_private_agent_cannot_open_what_it_may_not_use(monkeypatch):
    local = [tool(n, filler=1600) for n in ("create_task", "list_tasks", "get_task", "update_task", "search_memory")]
    with ep.profile_scope(True):
        model, graph = agent(monkeypatch, [*MANY, *[t for t in local if t.name not in NAMES]], {"execution_profile": "private_local"})
        out = (await graph.ainvoke({"messages": [HumanMessage("hello")]}))["messages"]
    results = [m.content for m in out if isinstance(m, ToolMessage)]
    assert "feedhive_run_trigger" not in set().union(*model.seen)
    assert not any("ran" in r for r in results)


def test_opening_is_reading():
    assert classify("open_tools", {"names": ["send_email"]}) == "read"


def test_a_request_fits_into_the_providers_minute(monkeypatch):
    monkeypatch.setattr(factory, "tokens_per_minute", lambda p, m: 7000)
    kept = []
    real = factory._make_trimming_prompt
    monkeypatch.setattr(factory, "_make_trimming_prompt", lambda text, limit: kept.append(limit) or real(text, limit))
    agent(monkeypatch, MANY)
    assert 1000 <= kept[0] <= 5600 - tod.estimate(MANY)
    long = [HumanMessage("word " * 3000), AIMessage("yes"), HumanMessage("now?")]
    assert long[-1] in real("Be good.", kept[0])({"messages": long}) and len(real("Be good.", kept[0])({"messages": long})) < 4


def test_system_prompt_counts(monkeypatch):
    monkeypatch.setattr(factory, "get_tools_by_ids", lambda ids, agent_id=None: [t for t in MANY if t.name in ids])
    shell = factory.AgentShell("a", {"id": "a", "execution_profile": "standard"}, "x" * 4000, NAMES)
    assert 1000 + tod.estimate(MANY) <= factory.standing_tokens(shell) <= 1010 + tod.estimate(MANY)
    assert tod.estimate(MANY) < sum(tod.size(t) for t in MANY) and SystemMessage("x")
