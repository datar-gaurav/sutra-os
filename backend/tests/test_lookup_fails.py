"""A lookup that fails is said, and the turn goes on. An action that fails still stops it."""

from types import SimpleNamespace

import pytest

from app.core.execution_profile import PrivacyViolation
from app.core.turn_run import TurnRun


def request(name):
    return SimpleNamespace(tool_call={"name": name, "args": {}, "id": "1"}, tool=object(), state={})


async def call(name, error):
    async def execute(_):
        raise error

    run = TurnRun()
    return run, await run.tool_call(request(name), execute)


async def test_a_lookup():
    run, answer = await call("runtime_scripts_list_tasks", ValueError("Bridge unreachable, api_key=sk-abcdefghijklmnopqrstuv"))
    assert answer.status == "error" and "couldn't look this up: Bridge unreachable" in answer.content
    assert "sk-abc" not in answer.content and not run.acted


@pytest.mark.parametrize("name,error", [("send_email", ValueError("x")), ("list_tasks", PrivacyViolation("x"))])
async def test_what_still_stops(name, error, monkeypatch):
    monkeypatch.setattr("app.core.action_policy.needs_approval", lambda a: False)
    with pytest.raises(type(error)):
        await call(name, error)
