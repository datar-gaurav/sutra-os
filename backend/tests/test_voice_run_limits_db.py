"""S2A and S2B together: a durable run never has more tools than the spoken request allowed.

Not after a crash, a pause, a changed setting, a retry or a switch of model, and
a run is never quietly turned into something without these limits.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_voice_run_limits_db.py
"""

from types import SimpleNamespace

import pytest

from app.api.routes import chat
from app.api.schemas import ChatRequest
from app.core import execution_profile as ep
from app.core.agent_manager import agent_manager
from app.core.runs import store
from app.core.system_settings import sys_settings
from tests import runs_support as rs
from tests.test_model_guards import text as say
from tests.test_runs_db import (  # noqa: F401  (env and http are fixtures)
    call,
    crash,
    done,
    effects,
    env,
    http,
    new,
    paused_after_tool,
    start,
    until,
    wait_for,
)

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")

SEND = [call("send_note", {"text": "x"}, "c9")]  # the model asks for a tool that it wasn't offered
VOICE = {"input_mode": "voice", "tool_allowlist": ["list_tasks", "send_note"]}


def offered(env):  # noqa: F811
    return [[t["function"]["name"] for t in r.get("tools", [])] for r in env.server.requests]


async def only_read(env, run, requests):  # noqa: F811
    assert offered(env) == [["list_tasks"]] * requests
    assert not any(line.startswith("send_note") for line in done(env))
    assert all(e.tool == "list_tasks" for e in await effects(env, run))


@pytest.mark.parametrize("background", [False, True])
async def test_a_spoken_run_is_limited(env, background):  # noqa: F811
    env.server.script = [SEND, [say("I can't.")]]
    run = await new(background=background, **VOICE)
    await env.executor()
    assert (await until(run, "succeeded")).result == "I can't."
    await only_read(env, run, 2)


@pytest.mark.parametrize("mode", ["during_read", "after_record"])
async def test_after_a_crash(env, mode):  # noqa: F811
    run = await new(**VOICE)
    await crash(env, mode, [[call("list_tasks")], SEND, [say("no")]], run)
    assert (await until(run, "succeeded")).crashes == 1
    await only_read(env, run, 3)


async def test_after_pause_and_resume(env):  # noqa: F811
    env.server.script = [[call("list_tasks")], [say("half"), "hang"], SEND, [say("no")]]
    run = await new(**VOICE)
    await env.executor()
    await wait_for(lambda: len(env.server.requests) < 2)
    await store.request_stop(run.id, run.user_id, "pause")
    await until(run, "paused")
    await store.resume(run.id, run.user_id)
    await until(run, "succeeded")
    await only_read(env, run, 4)


async def test_after_the_agent_gained_tools_and_permissions(env):  # noqa: F811
    env.server.script = [[say("x"), "hang"], SEND, [say("no")]]
    run = await new(**VOICE)
    await env.executor()
    await wait_for(lambda: not env.server.requests)
    await store.request_stop(run.id, run.user_id, "pause")
    await until(run, "paused")
    await rs.start_agent(env.server.url, capabilities={})
    await store.resume(run.id, run.user_id)
    await until(run, "succeeded")
    await only_read(env, run, 3)


async def test_a_tool_no_longer_listed_as_read_only_is_withdrawn(env):  # noqa: F811
    env.mp.setitem(sys_settings._overrides, "read_only_tools", "send_note")
    env.server.script = [[say("x"), "hang"], SEND, [say("no")]]
    run = await new(**VOICE)
    await env.executor()
    await wait_for(lambda: not env.server.requests)
    await store.request_stop(run.id, run.user_id, "pause")
    await until(run, "paused")
    env.mp.setitem(sys_settings._overrides, "read_only_tools", "")
    await store.resume(run.id, run.user_id)
    await until(run, "succeeded")
    assert [sorted(o) for o in offered(env)] == [["list_tasks", "send_note"], ["list_tasks"], ["list_tasks"]]
    assert done(env) == []


async def test_the_limit_holds_even_if_the_model_is_offered_everything(env):  # noqa: F811
    """As if a cached agent or a later change had let the tool through."""
    for module in ("app.agents.factory", "app.core.orchestrator", "app.core.execution_profile"):
        env.mp.setattr(f"{module}.allowed_tool_ids", lambda ids, info: list(ids), raising=False)
    env.server.script = [SEND, [say("no")]]
    run = await new(**VOICE)
    await env.executor()
    await until(run, "succeeded")
    assert "send_note" in offered(env)[0]  # otherwise this proves nothing
    assert "isn't allowed" in env.server.requests[1]["messages"][-1]["content"]
    assert done(env) == [] and await effects(env, run) == []
    # The same in chat.
    env.server.requests.clear()
    env.server.script = [SEND, [say("no")]]
    from app.core.orchestrator import orchestrator

    with chat._turn_options(ChatRequest(agent_id=rs.AGENT, message="x", **VOICE)):
        [c async for c in orchestrator.stream_message(rs.AGENT, "x")]
    assert "send_note" in offered(env)[0] and done(env) == []


@pytest.mark.parametrize("durable", [True, False])
async def test_a_spoken_request_without_a_list_has_no_tools(env, durable):  # noqa: F811
    env.server.script = [[say("I can't."), *SEND]]
    if durable:
        run = await new(input_mode="voice")
        await env.executor()
        await until(run, "succeeded")
        assert await effects(env, run) == []
    else:
        from app.core.orchestrator import orchestrator

        with chat._turn_options(ChatRequest(agent_id=rs.AGENT, message="x", input_mode="voice")):
            [c async for c in orchestrator.stream_message(rs.AGENT, "x")]
    assert offered(env) == [[]] and done(env) == []


async def test_limits_do_not_leak_between_runs_at_the_same_time(env):  # noqa: F811
    spoken = [await new(message=f"s{i}", **VOICE) for i in range(3)]
    typed = [await new(message=f"t{i}") for i in range(3)]
    for _ in range(2):
        await env.executor()
    for run in spoken + typed:
        await until(run, "succeeded")
    for r in env.server.requests:
        names = sorted(t["function"]["name"] for t in r["tools"])
        said = next(m["content"] for m in reversed(r["messages"]) if m["role"] == "user")
        assert names == (["list_tasks"] if str(said).split()[-1].startswith("s") else ["list_tasks", "send_note"]), said


async def test_the_limit_is_part_of_the_request(env, http):  # noqa: F811
    """The same key can't be used again with fewer limits, and unknown limits are refused."""
    first = await start(http, "key-voice-1", **VOICE)
    run = SimpleNamespace(id=first.json()["id"], user_id=rs.USER)
    assert (await start(http, "key-voice-1", input_mode="voice", tool_allowlist=None)).status_code == 422
    assert (await start(http, "key-voice-1")).status_code == 422
    assert (await start(http, "key-voice-2", **VOICE, only_tools=["x"])).status_code == 422
    row = await until(run, "succeeded")
    assert row.request["tool_allowlist"] == VOICE["tool_allowlist"] and row.request["input_mode"] == "voice"


async def test_a_private_spoken_run_stays_private_and_limited(env):  # noqa: F811
    await rs.start_agent(env.server.url, execution_profile="private_local")
    env.server.script = [[say("x"), "hang"], SEND, [say("no")]]
    run, _ = await store.create(
        rs.USER, "key-private-voice", {"agent_id": rs.AGENT, "message": "hi", "conversation_id": None, **VOICE},
        private=True, capabilities=ep.held_capabilities(agent_manager.get_info(rs.AGENT)))
    await env.executor()
    await wait_for(lambda: not env.server.requests)
    await store.request_stop(run.id, run.user_id, "pause")
    await until(run, "paused")
    await rs.start_agent(env.server.url)  # the agent is opened up meanwhile
    seen = []
    real = ep.allowed_tool_ids
    env.mp.setattr("app.agents.factory.allowed_tool_ids", lambda ids, info: seen.append(ep.is_private()) or real(ids, info))
    await store.resume(run.id, run.user_id)
    row = await until(run, "succeeded")
    assert row.private and seen and all(seen)
    await only_read(env, run, 3)
