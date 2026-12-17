"""Tentative runs: answers begun before it is certain that the person has finished speaking.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_tentative_runs_db.py
"""

import asyncio
import random

import pytest
from sqlalchemy import select

from app.core.runs import store
from app.core.runs.conversation import confirm
from app.core.system_settings import sys_settings
from app.models.agent_run import FINISHED
from app.models.conversation import Message
from tests import runs_support as rs
from tests.test_model_guards import text as say
from tests.test_runs_db import (  # noqa: F401  (env and http are fixtures)
    call,
    done,
    effects,
    env,
    events,
    http,
    new,
    start,
    until,
    wait_for,
)

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")
SEND = call("send_note", {"text": "x"}, "c9")


async def messages(env, run):  # noqa: F811
    async with env.db() as db:
        rows = await db.execute(select(Message.role, Message.content).where(
            Message.conversation_id == run.conversation_id).order_by(Message.created_at))
        return [tuple(r) for r in rows]


def offered(env):  # noqa: F811
    return [len(r.get("tools", [])) for r in env.server.requests]


@pytest.mark.parametrize("input_mode", ["voice", "text"])
async def test_a_tentative_run_never_has_tools(env, input_mode):  # noqa: F811
    env.mp.setitem(sys_settings._overrides, "read_only_tools", "send_note")  # even one that counts as reading
    env.server.script = [[say("One moment. "), SEND, call("list_tasks", id_="c8")]]
    run = await new(tentative=True, input_mode=input_mode)
    await env.executor()
    await until(run, *FINISHED)
    await confirm(run.id, run.user_id)
    assert offered(env) == [0] and done(env) == [] and await effects(env, run) == []


async def test_confirming_early_does_not_give_tools(env):  # noqa: F811
    run = await new(tentative=True)
    await confirm(run.id, run.user_id)
    env.server.script = [[say("No."), SEND]]
    await env.executor()
    await until(run, "succeeded")
    assert offered(env) == [0] and done(env) == []
    assert await messages(env, run) == [("user", "hi"), ("assistant", "No.")]


async def test_tools_and_tentative_together_are_refused(env, http):  # noqa: F811
    assert (await start(http, "key-tent-1", tentative=True, tool_allowlist=["list_tasks"])).status_code == 422
    assert (await start(http, "key-tent-2", tentative=True, background=True)).status_code == 422
    assert (await start(http, "key-tent-3", tentative=True, tool_allowlist=[])).status_code == 201
    assert (await start(http, "key-tent-3", tentative=False, tool_allowlist=[])).status_code == 422
    assert (await http.client.get("/capabilities")).json()["tentative"] is True


@pytest.mark.parametrize("when", ["queued", "running", "ended"])
async def test_withdrawn_at_any_time_it_leaves_nothing(env, when):  # noqa: F811
    env.server.script = [[say("half"), "hang"]] if when == "running" else [[say("whole")]]
    run = await new("Remember that my cat is", tentative=True)
    facts = []

    async def fact(db, agent, text, conversation_id=None):
        facts.append(text)

    env.mp.setattr("app.core.memory_extraction.save_explicit_fact", fact)
    if when != "queued":
        await env.executor()
        if when == "running":
            await wait_for(lambda: not env.server.requests)
        else:
            await until(run, "succeeded")
    assert await messages(env, run) == []
    await store.request_stop(run.id, run.user_id, "cancel")
    row = await until(run, "cancelled")
    for _ in range(50):
        if not any(e.content for e in await events(run)):
            break
        await asyncio.sleep(0.02)
    assert (row.result, row.request["message"]) == (None, "")
    assert await messages(env, run) == [] and facts == []
    assert not any(e.content for e in await events(run))
    with pytest.raises(store.RunConflict, match="withdrawn"):
        await confirm(run.id, run.user_id)


@pytest.mark.parametrize("when", ["running", "ended"])
async def test_confirmed_it_is_like_any_other(env, when):  # noqa: F811
    facts = []

    async def fact(db, agent, text, conversation_id=None):
        facts.append(text)

    env.mp.setattr("app.core.memory_extraction.save_explicit_fact", fact)
    env.server.script = [[say("Miso, "), say("noted.")]]
    run = await new("Remember that my cat is called Miso", tentative=True)
    await env.executor()
    if when == "ended":
        await until(run, "succeeded")
    await confirm(run.id, run.user_id)
    await confirm(run.id, run.user_id)
    await until(run, "succeeded")
    await asyncio.sleep(0.1)
    assert await messages(env, run) == [("user", "Remember that my cat is called Miso"), ("assistant", "Miso, noted.")]
    assert facts == ["Remember that my cat is called Miso"]


async def test_the_next_run_sees_only_what_was_confirmed(env):  # noqa: F811
    env.server.script = [[say("first answer")], [say("second answer")], [say("third")]]
    await env.executor()
    gone = await new("Read my tasks", tentative=True)
    await until(gone, "succeeded")
    await store.request_stop(gone.id, gone.user_id, "cancel")
    whole = await new("Read my tasks for tomorrow", tentative=True, conversation_id=gone.conversation_id)
    await until(whole, "succeeded")
    await confirm(whole.id, whole.user_id)
    last = await new("And Friday?", tentative=True, conversation_id=gone.conversation_id)
    await until(last, "succeeded")
    seen = [[str(m["content"]).split("\n")[-1] for m in r["messages"] if m["role"] != "system"] for r in env.server.requests]
    assert seen[1] == ["Read my tasks for tomorrow"]
    assert seen[2] == ["Read my tasks for tomorrow", "second answer", "And Friday?"]


async def test_after_a_crash_it_is_still_tentative_and_without_tools(env):  # noqa: F811
    run = await new(tentative=True)
    env.server.script = [[say("half"), "hang"], [say("whole"), SEND]]
    child = env.child("none")
    await wait_for(lambda: not env.server.requests)
    child.kill()
    await env.executor()
    row = await until(run, "succeeded")
    assert row.tentative and row.crashes == 1 and offered(env) == [0, 0] and done(env) == []
    assert await messages(env, run) == []
    await confirm(run.id, run.user_id)
    assert await messages(env, run) == [("user", "hi"), ("assistant", "whole")]


async def test_a_project_switch_waits_for_the_confirmation(env):  # noqa: F811
    switched = []

    async def detect(db, message):
        return "atlas" if "atlas" in message else None

    async def active(db, agent_id):
        return switched[-1] if switched else None

    async def switch(db, agent_id, old, new):
        switched.append(new)
        return "Now on atlas"

    for name, f in (("detect_project_switch", detect), ("get_active_project", active), ("handle_project_switch", switch)):
        env.mp.setattr(f"app.core.project_memory_service.{name}", f)
    run = await new("switch to atlas", tentative=True)
    await env.executor()
    await until(run, "running")
    await asyncio.sleep(0.4)
    assert env.server.requests == [] and switched == []
    await confirm(run.id, run.user_id)
    await until(run, "succeeded")
    assert switched == ["atlas"] and "Now on atlas" in str(env.server.requests[0]["messages"][-1]["content"])
    assert [r for r, _ in await messages(env, run)] == ["user", "assistant"]


async def test_confirm_and_withdraw_at_the_same_moment(env):  # noqa: F811
    """One of them wins, and the conversation agrees with it."""
    rng = random.Random(11)
    for _ in range(2):
        await env.executor()

    async def one(i):
        run = await new(f"m{i}", tentative=True)

        async def later(operation):
            await asyncio.sleep(rng.uniform(0, 0.15))
            try:
                await operation
                return True
            except store.RunConflict:
                return False

        kept, _ = await asyncio.gather(later(confirm(run.id, run.user_id)), later(store.request_stop(run.id, run.user_id, "cancel")))
        row = await until(run, *FINISHED)
        await asyncio.sleep(0.1)
        row = await store.get(run.id, run.user_id)
        saved = [r for r, _ in await messages(env, run)]
        if not kept:
            assert row.status == "cancelled" and saved == []
        elif row.status == "succeeded":
            assert saved == ["user", "assistant"]
        else:  # confirmed, then cancelled like an ordinary run
            assert row.status == "cancelled" and saved in ([], ["user", "assistant"])
        return kept, row.status

    results = await asyncio.gather(*(one(i) for i in range(40)))
    assert len(set(results)) > 1, results
