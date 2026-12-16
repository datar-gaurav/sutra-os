"""Competing executors, cancel against everything else, and permissions withdrawn while a run is paused.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_runs_races_db.py
"""

import asyncio
import random
import signal
from collections import Counter
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, update

from app.core import action_policy as policy
from app.core.runs import store
from app.core.runs.executor import RunExecutor
from app.core.system_settings import sys_settings
from app.models.agent_run import FINISHED, AgentRun
from app.models.user import User
from tests import runs_support as rs
from tests.test_model_guards import text as say
from tests.test_runs_db import (  # noqa: F401  (env is a fixture)
    call,
    done,
    effects,
    env,
    events,
    new,
    until,
    wait_for,
)

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")
NOTE = [call("send_note", {"text": "x"})]


async def test_an_expired_lease_is_taken_by_one_executor(env):  # noqa: F811
    """Ten executors go for the same abandoned run at the same time, again and again."""
    run = await new()
    for round_ in range(15):
        async with env.db() as db:
            await db.execute(update(AgentRun).values(status="running", crashes=0, lease_expires_at=func.now()))
            await db.commit()
        won = [r for r in await asyncio.gather(*(store.claim(f"e{i}") for i in range(10))) if r]
        assert len(won) == 1
        stale = store.Lease(run.id, won[0].lease_token - 1)
        assert await store.renew(stale) is None
        with pytest.raises(store.LeaseLost):
            async with store.fenced(stale):
                pass
    assert (await store.get(run.id, run.user_id)).lease_token == 15


async def test_cancel_against_claim_pause_resume_and_end(env):  # noqa: F811
    """Whatever the order: no action twice, no action after the cancel was confirmed, events without gaps."""
    rng = random.Random(5)
    for _ in range(3):
        await env.executor()
    runs = []

    async def one(i):
        run = await new(f"m{i}")
        runs.append(run)

        async def at(operation, *args):
            await asyncio.sleep(rng.uniform(0, 0.4))
            try:
                return await operation(run.id, run.user_id, *args)
            except store.RunConflict:
                return None

        await asyncio.gather(at(store.request_stop, "pause"), at(store.resume), at(store.request_stop, "cancel"),
                             at(store.request_stop, "pause"), at(store.resume))
        row = await store.get(run.id, run.user_id)
        if row.status == "paused":
            await store.request_stop(run.id, run.user_id, "cancel")
        row = await until(run, *FINISHED)
        ended = len(done(env))
        seqs = [e.seq for e in await events(run)]
        assert seqs == list(range(1, len(seqs) + 1))
        assert [e.type for e in await events(run)][-1] == row.status
        return row.status, ended

    env.server.script = [NOTE if i % 2 else [say("ok")] for i in range(60)]
    results = Counter(s for s, _ in await asyncio.gather(*(one(i) for i in range(30))))
    assert results["cancelled"] >= 10, results
    total = len(done(env))
    await asyncio.sleep(0.5)
    assert len(done(env)) == total  # nothing acts after the end
    acted = [e for run in runs for e in await effects(env, run) if e.status in ("returned", "unknown")]
    assert len(done(env)) <= len(acted)  # every action is on record, and none was done twice


@pytest.mark.parametrize("automation, lasts", [("x", True), (None, False)])
async def test_waiting_in_the_queue_doesnt_use_up_a_steps_time(env, automation, lasts):  # noqa: F811
    run = await new(deadline_seconds=60, **({"automation": automation} if automation else {}))
    async with env.db() as db:
        an_hour = func.make_interval(0, 0, 0, 0, 1)
        await db.execute(update(AgentRun).values(
            created_at=AgentRun.created_at - an_hour, deadline_at=AgentRun.deadline_at - an_hour))
        await db.commit()
    run = await store.claim("e", background=True)
    assert (run.deadline_at > datetime.now(timezone.utc)) == lasts


@pytest.mark.parametrize("asked, wanted", [("cancel", "cancelled"), ("pause", "paused")])
@pytest.mark.parametrize("first", ["pause", "shutdown", "approval"])
async def test_a_stop_that_comes_while_the_run_is_stopping(env, first, asked, wanted):  # noqa: F811
    """The executor already decided how the run stops. A cancel it hasn't seen yet still counts."""
    settle = RunExecutor._settle

    async def slow(self, run, *rest):
        await store.request_stop(run.id, run.user_id, asked)
        await settle(self, run, *rest)

    env.mp.setattr(RunExecutor, "_settle", slow)
    if first == "approval":
        env.mp.setitem(sys_settings._overrides, "tool_gate_mode", "enforce")
        env.mp.setattr(policy, "classify", lambda *_: policy.LOCAL)
        env.server.script = [NOTE, NOTE, [say("ok")]]
    else:
        env.server.script = [[say("half"), "hang"], [say("ok")]]
    run = await new()
    executor = await env.executor()
    if first != "approval":
        await wait_for(lambda: not env.server.requests)
        if first == "pause":
            await store.request_stop(run.id, run.user_id, "pause")
        else:
            await executor.stop()
    await until(run, wanted)
    await env.executor()
    await asyncio.sleep(0.4)
    assert (await store.get(run.id, run.user_id)).status == wanted, "and it stays so"
    assert not done(env)


async def test_a_cancel_holds_when_its_executor_dies(env):  # noqa: F811
    env.server.script = [NOTE, [say("half"), "hang"], NOTE]
    run = await new()
    child = env.child("none")
    await wait_for(lambda: len(env.server.requests) < 2)
    child.send_signal(signal.SIGSTOP)
    await store.request_stop(run.id, run.user_id, "cancel")
    child.kill()
    await env.executor()
    await until(run, "cancelled")
    assert done(env) == ["send_note:x"] and len(env.server.requests) == 2


async def test_a_frozen_executor_cannot_keep_a_run_locked(env):  # noqa: F811
    """It stopped in the middle of a transaction. Others can still cancel the run, and it can't write any more."""
    run = await new()
    held = await store.claim("frozen")
    with pytest.raises(Exception):  # its connection is gone
        async with store.fenced(store.Lease(run.id, held.lease_token)) as (db, locked):
            locked.result = "too late"
            await db.flush()
            async with asyncio.timeout(10):
                await store.request_stop(run.id, run.user_id, "cancel")
    await env.executor()
    row = await until(run, "cancelled")
    assert row.result != "too late" and env.server.requests == []


async def paused_before_action(env):  # noqa: F811
    """Paused after a read; on resume the model asks for an action."""
    before = len(env.server.requests)
    env.server.script = [[call("list_tasks")], [say("x"), "hang"], NOTE, [say("end")]]
    run = await new()
    await env.executor()
    await wait_for(lambda: len(env.server.requests) < before + 2)
    await store.request_stop(run.id, run.user_id, "pause")
    await until(run, "paused")
    return run


async def test_a_tool_taken_from_the_agent_while_paused(env):  # noqa: F811
    run = await paused_before_action(env)
    await rs.start_agent(env.server.url, enabled_tools=["list_tasks"])
    await store.resume(run.id, run.user_id)
    await until(run, "succeeded")
    assert done(env) == ["list_tasks:"]
    assert [t["function"]["name"] for t in env.server.requests[2]["tools"]] == ["list_tasks"]


async def test_a_permission_withdrawn_while_paused_also_stops_an_action_already_asked_for(env):  # noqa: F811
    """The model had asked for the action before the pause; its permission is gone when the run goes on."""
    held = asyncio.Event()
    env.server.script = [[call("list_tasks"), {"tool_calls": [{**call("send_note", {"text": "x"}, "c2")["tool_calls"][0], "index": 1}]}],
                         [say("end")]]
    from app.core.runs import turn as turn_module

    begin = turn_module.DurableTurn._begin

    async def _begin(self, key, asked, read_only):
        if asked["name"] == "send_note" and not held.is_set():
            held.set()
            await asyncio.sleep(30)  # paused before the action is recorded as started
        return await begin(self, key, asked, read_only)

    env.mp.setattr(turn_module.DurableTurn, "_begin", _begin)
    run = await new()
    await env.executor()
    async with asyncio.timeout(10):
        await held.wait()
    await store.request_stop(run.id, run.user_id, "pause")
    await until(run, "paused")
    await rs.start_agent(env.server.url, enabled_tools=["list_tasks"])
    await store.resume(run.id, run.user_id)
    row = await until(run, *FINISHED)
    assert not any(x.startswith("send_note") for x in done(env)), row.status


@pytest.mark.parametrize("change, code", [("user", "user_inactive"), ("agent", "agent_not_running"), ("memory", "permission_withdrawn")])
async def test_access_withdrawn_while_paused_ends_the_run(env, change, code):  # noqa: F811
    from app.core.agent_manager import agent_manager

    run = await paused_before_action(env)
    if change == "user":
        async with env.db() as db:
            await db.execute(update(User).where(User.id == run.user_id).values(is_active=False))
            await db.commit()
    elif change == "agent":
        await agent_manager.stop_agent(rs.AGENT)
    else:
        await rs.start_agent(env.server.url, capabilities={"memory_read": False})
    requests = len(env.server.requests)
    await store.resume(run.id, run.user_id)
    assert (await until(run, "failed")).error_code == code
    assert done(env) == ["list_tasks:"] and len(env.server.requests) == requests


async def test_a_spoken_list_tightened_while_paused(env):  # noqa: F811
    env.mp.setitem(sys_settings._overrides, "read_only_tools", "send_note")
    env.server.script = [[say("x"), "hang"], NOTE, [say("end")]]
    run = await new(input_mode="voice", tool_allowlist=["send_note"])
    await env.executor()
    await wait_for(lambda: not env.server.requests)
    await store.request_stop(run.id, run.user_id, "pause")
    await until(run, "paused")
    env.mp.setitem(sys_settings._overrides, "read_only_tools", "")
    await store.resume(run.id, run.user_id)
    await until(run, *FINISHED)
    assert done(env) == []


async def test_stopping_at_the_moment_something_happens(env):  # noqa: F811
    """A cancel and a wake-up that arrive together: the loop once went on for ever."""
    for _ in range(20):
        executor = await env.executor()
        await asyncio.sleep(0.02)
        executor.wake()
        await asyncio.sleep(0)
        await asyncio.wait_for(executor.stop(), 10)


async def test_a_lease_keeper_ends_when_its_run_changes_at_that_moment(env):  # noqa: F811
    from app.core.runs.executor import RunExecutor
    from app.core.runs.turn import DurableTurn

    run = await new()
    claimed = await store.claim("x")
    assert claimed.id == run.id
    turn = DurableTurn(store.Lease(run.id, claimed.lease_token))
    for _ in range(20):
        drive = asyncio.create_task(asyncio.sleep(60))
        watch = asyncio.create_task(RunExecutor()._watch(turn, drive))
        await asyncio.sleep(0.05)
        store.notify(store.control(run.id))
        await asyncio.sleep(0)
        watch.cancel()
        done, _ = await asyncio.wait([watch], timeout=5)
        drive.cancel()
        assert done
