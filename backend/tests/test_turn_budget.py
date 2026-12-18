"""What one request may spend (app/core/turn_budget.py)."""

from types import SimpleNamespace

import pytest

from app.core import turn_budget
from app.core.system_settings import sys_settings
from app.core.turn_run import TurnRun

pytestmark = pytest.mark.asyncio


async def run_tool(name="list_tasks"):
    ran = []

    async def execute(request):
        ran.append(name)
        return "result"

    request = SimpleNamespace(tool_call={"name": name, "args": {}, "id": "1"}, tool=object(), state={"messages": []})
    return await TurnRun().tool_call(request, execute), ran


async def test_tools_beyond_the_budget_are_declined_with_a_way_to_answer():
    with turn_budget.begin({"max_tool_calls_per_run": 2}):
        assert (await run_tool())[0] == "result"
        assert (await run_tool())[0] == "result"
        declined, ran = await run_tool()
    assert ran == [] and "used its 2 tool calls" in declined.content and "Answer now" in declined.content


async def test_tokens_beyond_the_budget_decline_tools_and_twice_as_many_stop(monkeypatch):
    with turn_budget.begin({"max_tokens_per_run": 10000}) as budget:
        turn_budget.spend(9000)
        assert (await run_tool())[0] == "result"
        turn_budget.spend(2000)
        declined, ran = await run_tool()
        assert ran == [] and "10,000 tokens" in declined.content
        turn_budget.check_hard()  # it may still answer
        turn_budget.spend(9000)
        with pytest.raises(turn_budget.BudgetExceeded):
            turn_budget.check_hard()
    assert budget.used_tokens == 20000


async def test_the_agent_takes_the_defaults_from_settings_and_zero_is_no_limit(monkeypatch):
    monkeypatch.setitem(sys_settings._overrides, "turn_token_budget", 5000)
    monkeypatch.setitem(sys_settings._overrides, "turn_tool_call_budget", 0)
    budget = turn_budget.for_agent({"max_tokens_per_run": 0, "max_tool_calls_per_run": 0})
    assert (budget.tokens, budget.tools) == (5000, 0)
    assert turn_budget.for_agent({"max_tokens_per_run": 800}).tokens == 800
    with turn_budget.begin({}):
        for _ in range(40):
            assert (await run_tool())[0] == "result"


async def test_what_an_asked_agent_spends_counts_for_the_asking_request_too():
    with turn_budget.begin({"max_tokens_per_run": 10000}) as outer:
        with turn_budget.begin({"max_tokens_per_run": 50000}) as inner:
            turn_budget.spend(12000)
        assert inner.used_tokens == outer.used_tokens == 12000
        declined, _ = await run_tool()
        assert "Not run" in declined.content


async def test_outside_a_request_nothing_is_limited():
    assert turn_budget.current() is None
    assert (await run_tool())[0] == "result"
