"""S2B: durable runs, against a real Postgres and real process crashes.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_runs_db.py
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text, update

import app.core.usage_tracker  # noqa: F401
from app import models  # noqa: F401
from app.config import settings
from app.core.agent_manager import agent_manager
from app.core.llm_registry import llm_registry
from app.core.runs import store
from app.core.runs.executor import RunExecutor
from app.core.system_settings import sys_settings
from app.models.agent import Agent
from app.models.agent_run import AgentRun, RunCheckpoint, RunEffect, RunEvent
from app.models.base import Base
from app.models.conversation import Conversation, Message
from app.models.user import User
from tests import runs_support as rs
from tests.test_model_guards import _serve
from tests.test_model_guards import text as say

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")


def call(name, args=None, id_="c1"):
    return {"tool_calls": [{"index": 0, "id": id_, "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args or {})}}]}


@pytest.fixture
async def env(monkeypatch, tmp_path):
    log, hooks = tmp_path / "actions.log", {}
    log.touch()
    engine, sessions = rs.patch(monkeypatch.setattr, log, hooks)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("TRUNCATE agent_runs, messages, conversations, agents, users, memories CASCADE"))
    for key, value in {"runs_lease_seconds": 2, "runs_cancel_grace_seconds": 1, "llm_retry_base_delay": 0.01,
                       "llm_retry_max_retries": 0, "memory_extraction_mode": "off"}.items():
        monkeypatch.setitem(sys_settings._overrides, key, value)
    server, web = await _serve()
    async with sessions() as db:
        db.add(Agent(id=rs.AGENT, name="Runner", llm_provider="run-model", llm_model="m"))
        db.add(Agent(id="other-agent", name="Other", llm_provider="run-model", llm_model="m"))
        for i in (1, 2):
            db.add(User(id=f"user-{i}", email=f"u{i}@example.test", username=f"u{i}", hashed_password="x", is_active=True))
        await db.commit()
    await rs.start_agent(server.url)
    executors, children = [], []

    async def executor():
        e = RunExecutor()
        executors.append(e)
        await e.start()
        return e

    def child(mode):
        p = subprocess.Popen([sys.executable, "-m", "tests.runs_support", mode, server.url, str(log)],
                             stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "RUN_SETTINGS": json.dumps(sys_settings._overrides),
                                  "ENCRYPTION_KEY": settings.encryption_key})
        children.append(p)
        return p

    e = SimpleNamespace(db=sessions, server=server, log=log, hooks=hooks, executor=executor, child=child, mp=monkeypatch)
    yield e
    for p in children:
        if p.poll() is None:
            p.kill()
        p.wait()
    for x in executors:
        await x.stop()
    await agent_manager.stop_agent(rs.AGENT)
    llm_registry.unregister_provider("run-model")
    await web.cleanup()
    await engine.dispose()


_n = iter(range(10**6))


async def new(message="hi", user=rs.USER, key=None, caps=None, **extra):
    request = {"agent_id": rs.AGENT, "message": message, "input_mode": "text", "conversation_id": None, **extra}
    from app.core.execution_profile import held_capabilities

    held = held_capabilities(agent_manager.get_info(rs.AGENT)) if caps is None else caps
    run, _ = await store.create(user, key or f"key-{next(_n)}-{os.getpid()}", request, private=False, capabilities=held)
    return run


async def until(run, *states, seconds=15):
    for _ in range(int(seconds * 50)):
        row = await store.get(run.id, run.user_id)
        if row.status in states:
            return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"still {row.status} ({row.error}), wanted {states}")


async def wait_for(busy, seconds=15):
    """Wait while ``busy()`` is true."""
    async with asyncio.timeout(seconds):
        while busy():
            await asyncio.sleep(0.02)


async def events(run):
    return await store.events_after(run.id, 0)


async def effects(env, run):
    async with env.db() as db:
        return await store.effects_of(db, run.id)


def done(env):
    return env.log.read_text().splitlines()


def replay(evts):
    """What a client shows after handling these events."""
    parts = []
    for e in evts:
        if e.type == "token":
            parts.append((e.seq, e.content))
        elif e.type in ("resumed", "text_reset"):
            parts = [p for p in parts if p[0] <= e.data["keep_text_through_seq"]]
    return "".join(t for _, t in parts)


# ── The normal path ──────────────────────────────────────────────────────────


async def test_a_run_with_a_tool(env):
    env.server.script = [[say("Sending. "), call("send_note", {"text": "x"})], [say("All "), say("done.")]]
    run = await new("send it")
    await env.executor()
    row = await until(run, "succeeded")
    evts = await events(run)
    assert [e.seq for e in evts] == list(range(1, len(evts) + 1))
    assert [e.type for e in evts if e.type != "token"] == ["queued", "started", "model", "tool_start", "tool_end", "succeeded"]
    assert row.result == replay(evts) == "Sending. All done."
    assert done(env) == ["send_note:x"]
    assert [(e.tool, e.status) for e in await effects(env, run)] == [("send_note", "returned")]
    async with env.db() as db:
        msgs = (await db.execute(select(Message).order_by(Message.created_at))).scalars().all()
        assert [(m.role, m.content) for m in msgs] == [("user", "send it"), ("assistant", row.result)]
        assert msgs[1].tool_calls["model"]["model"] and msgs[1].tool_calls["steps"]
        assert (await db.execute(select(func.count()).select_from(RunCheckpoint))).scalar() == 0


async def test_runs_of_one_conversation_take_turns(env):
    env.server.script = [[say("first reply")], [say("second reply")]]
    a = await new("one")
    b = await new("two", conversation_id=a.conversation_id)
    await env.executor()
    await env.executor()
    await until(b, "succeeded")
    second = [m["content"] for m in env.server.requests[1]["messages"]]
    assert "first reply" in second and second[-1].endswith("two")


# ── Idempotency and ownership ────────────────────────────────────────────────


async def test_idempotency_key_belongs_to_the_user_and_the_request(env):
    results = await asyncio.gather(*(new("same", key="key-fixed") for _ in range(8)))
    assert len({r.id for r in results}) == 1
    other = await new("same", user="user-2", key="key-fixed")
    assert other.id != results[0].id
    with pytest.raises(store.RunConflict) as e:
        await new("different", key="key-fixed")
    assert e.value.status == 422
    async with env.db() as db:
        assert (await db.execute(select(func.count()).select_from(Conversation))).scalar() == 2
    assert await store.get(results[0].id, "user-2") is None
    with pytest.raises(store.RunConflict) as e:
        await store.request_stop(results[0].id, "user-2", "cancel")
    assert e.value.status == 404


async def test_a_conversation_of_another_agent_is_refused(env):
    async with env.db() as db:
        db.add(Conversation(id="conv-other", agent_id="other-agent"))
        await db.commit()
    with pytest.raises(store.RunConflict) as e:
        await new(conversation_id="conv-other")
    assert e.value.status == 404
    async with env.db() as db:
        assert (await db.execute(select(func.count()).select_from(AgentRun))).scalar() == 0


# ── Crashes: the process is killed, and another one carries on ───────────────


async def crash(env, mode, script, run):
    env.server.script = script
    child = env.child(mode)
    await asyncio.to_thread(child.wait, 30)
    assert child.returncode == -signal.SIGKILL
    assert (await store.get(run.id, run.user_id)).status == "running"
    await env.executor()


async def test_crash_before_the_tool_is_recorded_runs_it_once(env):
    run = await new()
    await crash(env, "before_intent", [[call("send_note", {"text": "x"})], [say("ok")]], run)
    assert (await until(run, "succeeded")).crashes == 1
    assert done(env) == ["send_note:x"]


@pytest.mark.parametrize("mode, acted", [("after_intent", []), ("during_send", ["send_note:x"])])
async def test_crash_around_an_action_never_repeats_it(env, mode, acted):
    run = await new()
    await crash(env, mode, [[call("send_note", {"text": "x"})], [say("should not be asked")]], run)
    row = await until(run, "outcome_unknown")
    assert "send_note" in row.error
    assert done(env) == acted
    assert [e.status for e in await effects(env, run)] == ["unknown"]
    assert len(env.server.requests) == 1


@pytest.mark.parametrize("layer", ["classifier", "start_over", "tool_call"])
async def test_no_retry_path_repeats_an_interrupted_action(env, layer):
    """A tool id containing "413" once made the stop look like "payload too large", and the turn started over."""
    from app.core import orchestrator as orch
    from app.core.runs import turn

    env.mp.setattr(turn.OutcomeUnknown, "__str__", lambda self: "'mcp_0bd413a4_send_note' was interrupted")
    if layer != "classifier":  # each guard has to hold without the ones before it

        async def yes(*_):
            return True

        env.mp.setattr(orch, "is_too_large", lambda e: True)
        env.mp.setattr(turn.DurableTurn, "may_start_over", yes)
    if layer == "tool_call":
        def start_over(self, **extra):
            self.problem = None  # as if the stop had been forgotten altogether
            self._thread = self.lease.run_id + "/again"
            return self.config(**extra)

        env.mp.setattr(turn.DurableTurn, "start_over", start_over)
    run = await new()
    again = [say("I'll send it. "), call("send_note", {"text": "x, again"})]
    await crash(env, "during_send", [[say("I'll send it. "), call("send_note", {"text": "x"})], again, [say("Done")]], run)
    row = await until(run, "outcome_unknown")
    assert done(env) == ["send_note:x"]
    assert [e.status for e in await effects(env, run)] == ["unknown"]
    assert row.result.count("Done") == 0


async def test_an_action_that_was_never_sent_isnt_an_unknown_outcome(env):
    """Its tool server was down, and it gave up before sending anything. The model may try again."""
    from app.core.turn_run import NotStarted

    async def down():
        del env.hooks["before_send_note"]
        raise NotStarted("its server isn't reachable")

    env.hooks["before_send_note"] = down
    env.server.script = [[call("send_note", {"text": "x"})], [call("send_note", {"text": "x"}, "c2")], [say("Sent.")]]
    run = await new()
    await env.executor()
    await until(run, "succeeded")
    assert done(env) == ["send_note:x"]
    assert [e.status for e in await effects(env, run)] == ["failed", "returned"]


async def test_text_cut_off_by_a_crash_is_made_whole(env):
    """The last words before a tool were streamed but not yet stored when the process died."""
    run = await new()
    env.mp.setenv("LOSE_TEXT_AFTER", "I")
    await crash(env, "during_send", [[say("I"), say("'ll send it. "), call("send_note", {"text": "x"})],
                                     [say("Done.")]], run)
    row = await until(run, "outcome_unknown")
    shown = replay(await events(run))
    assert shown == row.result == "I'll send it. "
    effect = (await effects(env, run))[0]
    await store.resolve_effect(run.id, effect.id, run.user_id, "applied", None, True)
    row = await until(run, "succeeded")
    assert row.result == replay(await events(run)) == "I'll send it. Done."
    assert done(env) == ["send_note:x"]


async def test_text_before_a_slow_tool_is_not_held_back(env):
    gate = asyncio.Event()
    env.hooks["during_send_note"] = gate.wait
    env.server.script = [[say("I"), say("'ll send it. "), call("send_note", {"text": "x"})], [say("Done.")]]
    run = await new()
    await env.executor()
    async with asyncio.timeout(10):
        while replay(await events(run)) != "I'll send it. ":
            await asyncio.sleep(0.02)
    gate.set()
    assert (await until(run, "succeeded")).result == "I'll send it. Done."


async def test_crash_after_the_result_is_recorded_replays_it(env):
    run = await new()
    await crash(env, "after_record", [[say("Working. "), call("send_note", {"text": "x"})], [say("ok")]], run)
    row = await until(run, "succeeded")
    assert done(env) == ["send_note:x"]
    assert env.server.requests[1]["messages"][-1]["content"] == "send_note done"
    assert row.result == replay(await events(run)) == "Working. ok"


async def test_crash_during_a_read_only_tool_reads_again(env):
    run = await new()
    await crash(env, "during_read", [[call("list_tasks")], [say("two tasks")]], run)
    assert (await until(run, "succeeded")).result == "two tasks"
    assert done(env) == ["list_tasks:", "list_tasks:"]


async def test_crash_during_the_model_call_repeats_only_that_call(env):
    run = await new()
    env.server.script = [[call("send_note", {"text": "x"})], [say("half an ans"), "hang"], [say("whole answer")]]
    child = env.child("none")
    for _ in range(500):
        if any(e.content == "half an ans" for e in await events(run)):
            break
        await asyncio.sleep(0.02)
    child.kill()
    await env.executor()
    row = await until(run, "succeeded")
    assert row.result == replay(await events(run)) == "whole answer"
    assert done(env) == ["send_note:x"]


async def test_a_run_that_keeps_crashing_is_given_up(env):
    run = await new()
    async with env.db() as db:
        await db.execute(update(AgentRun).values(crashes=3, status="running", lease_expires_at=func.now()))
        await db.commit()
    await env.executor()
    assert (await until(run, "failed")).error_code == "too_many_crashes"


async def test_orderly_shutdown_hands_the_run_over(env):
    env.server.script = [[call("send_note", {"text": "x"})], [say("par"), "hang"], [say("finished")]]
    run = await new()
    first = await env.executor()
    await wait_for(lambda: len(env.server.requests) < 2)
    await first.stop()
    assert (await store.get(run.id, run.user_id)).status == "queued"
    await env.executor()
    row = await until(run, "succeeded")
    assert (row.result, row.crashes, done(env)) == ("finished", 0, ["send_note:x"])


# ── Leases: a stalled executor comes back ────────────────────────────────────


@pytest.mark.parametrize("mode", ["freeze_after_intent", "freeze_during_send"])
async def test_a_stalled_executor_is_fenced_off(env, mode):
    """SIGSTOP stands in for an executor that slept past its lease while another took over."""
    run = await new()
    env.server.script = [[call("send_note", {"text": "x"}), ], [say("never")]]
    child = env.child(mode)
    async with asyncio.timeout(15):
        while not await effects(env, run):
            await asyncio.sleep(0.02)
    await env.executor()
    row = await until(run, "outcome_unknown")
    before = [(e.seq, e.type) for e in await events(run)]
    os.kill(child.pid, signal.SIGCONT)
    await asyncio.sleep(2.5)
    assert child.poll() is None  # alive, but shut out
    assert [(e.seq, e.type) for e in await events(run)] == before
    assert (await store.get(run.id, run.user_id)).lease_token == row.lease_token
    assert len(done(env)) <= 1 and len(env.server.requests) == 1


async def test_sleep_longer_than_the_lease_without_a_rival_just_continues(env):
    """Everything on a sleeping Mac stops together, so the same executor wakes up with its run."""
    run = await new()
    env.server.script = [[call("send_note", {"text": "x"})], [say("back")]]
    child = env.child("freeze_during_send")
    await asyncio.to_thread(rs.wait_line, env.log, "send_note:x")
    await asyncio.sleep(3)  # the lease is 2 s
    os.kill(child.pid, signal.SIGCONT)
    row = await until(run, "succeeded")
    assert (row.result, row.lease_token, row.crashes) == ("back", 1, 0)
    assert done(env) == ["send_note:x"]


async def test_waking_up_an_executor_does_not_take_its_own_run_for_crashed(env):
    """Right after a wake the claim loop may run before the lease is renewed."""
    release = asyncio.Event()

    async def hold():
        await release.wait()

    env.hooks["during_send_note"] = hold
    env.server.script = [[call("send_note", {"text": "x"})], [say("back")]]
    executor, run = await env.executor(), await new()
    await asyncio.to_thread(rs.wait_line, env.log, "send_note:x")
    for _ in range(5):
        async with env.db() as db:
            await db.execute(update(AgentRun).values(lease_expires_at=func.now() - timedelta(seconds=60)))
            await db.commit()
        assert not await executor.claim_one()
    release.set()
    row = await until(run, "succeeded")
    assert (row.lease_token, row.crashes, done(env)) == (1, 0, ["send_note:x"])


async def test_stale_lease_cannot_write_or_start_a_tool(env):
    run = await new()
    old = await store.claim("a")
    async with env.db() as db:
        await db.execute(update(AgentRun).values(lease_expires_at=func.now()))
        await db.commit()
    fresh = await store.claim("b")
    assert (old.lease_token, fresh.lease_token) == (1, 2)
    stale = store.Lease(run.id, old.lease_token)
    assert await store.renew(stale) is None
    with pytest.raises(store.LeaseLost):
        async with store.fenced(stale):
            pass
    from app.core.runs.turn import DurableTurn

    ran = []

    async def execute(_request):
        ran.append(1)

    request = SimpleNamespace(tool=object(), state={"messages": []},
                              tool_call={"id": "c", "name": "send_note", "args": {}})
    with pytest.raises(store.LeaseLost):
        await DurableTurn(stale).tool_call(request, execute)
    assert ran == [] and await effects(env, run) == []


async def test_many_executors_claim_each_run_once(env):
    runs = [await new(f"m{i}") for i in range(12)]
    claimed = await asyncio.gather(*(store.claim(f"x{i}") for i in range(30)))
    ids = [r.id for r in claimed if r]
    assert len(ids) == len(set(ids)) and set(ids) <= {r.id for r in runs}


# ── Cancel, pause, resume, deadline ──────────────────────────────────────────


async def test_cancel_during_the_model_call_frees_the_model(env):
    env.server.script = [[say("long"), "hang"]]
    run = await new()
    await env.executor()
    await wait_for(lambda: not env.server.requests)
    await store.request_stop(run.id, run.user_id, "cancel")
    row = await until(run, "cancelled", seconds=2)
    for _ in range(50):
        if env.server.closed:
            break
        await asyncio.sleep(0.02)
    assert env.server.closed == 1 and row.finished_at
    assert (await store.request_stop(run.id, run.user_id, "cancel")).status == "cancelled"  # repeatable


async def test_cancel_waits_briefly_for_an_action_and_starts_no_other(env):
    started, release = asyncio.Event(), asyncio.Event()

    async def hold():
        started.set()
        await release.wait()

    env.hooks["during_send_note"] = hold
    env.server.script = [[call("send_note", {"text": "x"})], [call("send_note", {"text": "y"})]]
    run = await new()
    await env.executor()
    await asyncio.wait_for(started.wait(), 15)
    await store.request_stop(run.id, run.user_id, "cancel")
    await asyncio.sleep(0.3)
    release.set()
    await until(run, "cancelled", "outcome_unknown")
    assert (await store.get(run.id, run.user_id)).status == "cancelled"
    assert [e.status for e in await effects(env, run)] == ["returned"]
    assert done(env) == ["send_note:x"]


async def test_cancel_of_an_action_that_never_returns_is_unknown(env):
    async def hold():
        await asyncio.sleep(60)

    env.hooks["during_send_note"] = hold
    env.server.script = [[call("send_note", {"text": "x"})]]
    run = await new()
    await env.executor()
    await asyncio.to_thread(rs.wait_line, env.log, "send_note:x")
    await store.request_stop(run.id, run.user_id, "cancel")
    await until(run, "outcome_unknown", seconds=5)
    assert [e.status for e in await effects(env, run)] == ["unknown"]


async def test_pause_and_resume_keep_the_finished_steps(env):
    env.server.script = [[call("send_note", {"text": "x"})], [say("half"), "hang"], [say("resumed answer")]]
    run = await new()
    await env.executor()
    await wait_for(lambda: len(env.server.requests) < 2)
    await store.request_stop(run.id, run.user_id, "pause")
    await until(run, "paused")
    await asyncio.sleep(0.3)
    assert len(env.server.requests) == 2
    await store.resume(run.id, run.user_id)
    row = await until(run, "succeeded")
    assert (row.result, done(env)) == ("resumed answer", ["send_note:x"])
    with pytest.raises(store.RunConflict):
        await store.resume(run.id, run.user_id)


async def test_cancel_outranks_pause(env):
    run = await new()
    await store.claim("gone")
    await store.request_stop(run.id, run.user_id, "cancel")
    assert (await store.request_stop(run.id, run.user_id, "pause")).stop_requested == "cancel"


async def test_deadline(env):
    env.server.script = [[say("slow"), "hang"]]
    run = await new(deadline_seconds=1)
    await env.executor()
    assert (await until(run, "failed", seconds=6)).error_code == "deadline"


# ── Uncertain actions ────────────────────────────────────────────────────────


async def test_an_action_that_fails_part_way_is_not_retried(env):
    async def fail():
        raise TimeoutError("timed out")  # a text the orchestrator would normally retry on

    env.hooks["during_send_note"] = fail
    env.server.script = [[call("send_note", {"text": "x"})], [say("no")]]
    run = await new()
    await env.executor()
    await until(run, "outcome_unknown")
    assert done(env) == ["send_note:x"] and len(env.server.requests) == 1


@pytest.mark.parametrize("outcome, words", [("applied", "DID take effect"), ("not_applied", "did NOT take effect")])
async def test_a_person_settles_an_unknown_action_and_the_run_continues(env, outcome, words):
    run = await new()
    await crash(env, "during_send", [[call("send_note", {"text": "x"})], [say("understood")]], run)
    await until(run, "outcome_unknown")
    effect = (await effects(env, run))[0]
    row = await store.resolve_effect(run.id, effect.id, run.user_id, outcome, "checked the outbox", True)
    assert row.status in ("queued", "running")
    row = await until(run, "succeeded")
    assert row.result == "understood"
    assert words in env.server.requests[-1]["messages"][-1]["content"]
    assert done(env) == ["send_note:x"]


async def test_bad_arguments_are_not_an_unknown_action(env):
    env.server.script = [[call("send_note", {"text": {"a": 1}})], [say("sorry")]]
    run = await new()
    await env.executor()
    await until(run, "succeeded")
    assert [e.status for e in await effects(env, run)] == ["failed"] and done(env) == []


async def test_call_ids_reused_by_the_server_are_separate_actions(env):
    env.server.script = [[call("send_note", {"text": "x"})], [call("send_note", {"text": "x"})], [say("twice")]]
    run = await new()
    await env.executor()
    await until(run, "succeeded")
    assert done(env) == ["send_note:x"] * 2


# ── Permissions on recovery ──────────────────────────────────────────────────


async def paused_after_tool(env, then):
    env.server.script = [[call("list_tasks")], [say("x"), "hang"], *then]
    before = len(env.server.requests)
    run = await new()
    await env.executor()
    await wait_for(lambda: len(env.server.requests) < before + 2)
    await store.request_stop(run.id, run.user_id, "pause")
    await until(run, "paused")
    return run


async def test_a_run_becomes_private_with_its_agent(env):
    run = await paused_after_tool(env, [[call("send_note", {"text": "x"})], [say("ok")]])
    await rs.start_agent(env.server.url, execution_profile="private_local")
    await store.resume(run.id, run.user_id)
    row = await until(run, "succeeded")
    assert row.private and done(env) == ["list_tasks:"]  # send_note isn't allowed privately


async def test_a_private_run_stays_private_when_its_agent_is_opened_up(env):
    run = await paused_after_tool(env, [[say("must not run")]])
    async with env.db() as db:
        await db.execute(update(AgentRun).values(private=True))
        await db.commit()
    from app.core.execution_profile import blocked_counts

    llm_registry.register_provider("run-model", "openai_compatible", base_url="https://models.example.test/v1")
    await store.resume(run.id, run.user_id)
    row = await until(run, "failed")
    assert "not a local model" in row.error and blocked_counts.get("model")


async def test_withdrawn_permissions_apply_and_new_ones_do_not(env):
    run = await paused_after_tool(env, [[call("send_note", {"text": "x"})], [say("ok")]])
    async with env.db() as db:  # as if the agent had fewer permissions when the run began
        await db.execute(update(AgentRun).values(capabilities=["local_search", "memory_read"]))
        await db.commit()
    await store.resume(run.id, run.user_id)
    await until(run, "succeeded")
    assert done(env) == ["list_tasks:"]
    again = await paused_after_tool(env, [[say("no")]])
    await rs.start_agent(env.server.url, capabilities={"memory_read": False})
    await store.resume(again.id, again.user_id)
    assert (await until(again, "failed")).error_code == "permission_withdrawn"


async def test_an_inactive_user_or_stopped_agent_ends_the_run(env):
    a, b = await new(user="user-2"), await new()
    async with env.db() as db:
        await db.execute(update(User).where(User.id == "user-2").values(is_active=False))
        await db.commit()
    await agent_manager.stop_agent(rs.AGENT)
    await env.executor()
    assert (await until(a, "failed")).error_code == "user_inactive"
    assert (await until(b, "failed")).error_code == "agent_not_running"
    assert env.server.requests == []


async def test_a_command_line_agent_is_refused_not_downgraded(env):
    from app.core import orchestrator as orch

    class Cli:
        acts_outside_graph = True

        def astream_events(self, *a, **k):
            raise AssertionError("must not run")

    async def resolve(self, *a, **k):
        return Cli(), None, None, 24

    env.mp.setattr(orch.Orchestrator, "_resolve_executor_for_request", resolve)
    run = await new()
    await env.executor()
    assert (await until(run, "failed")).error_code == "not_durable"


# ── Retention ────────────────────────────────────────────────────────────────


async def test_retention(env):
    env.server.script = [[call("send_note", {"text": "secret"})], [say("secret reply")]]
    ended = await new("secret question")
    await env.executor()
    await until(ended, "succeeded")
    open_run = await new("other secret")
    async with env.db() as db:
        await db.execute(update(AgentRun).where(AgentRun.id == open_run.id).values(
            status="outcome_unknown", finished_at=func.now()))
        db.add(RunEffect(run_id=open_run.id, call_key="k", tool="send_note", status="unknown",
                         arguments={"text": "keep me"}, lease_token=1))
        await db.commit()

    async def age(days):
        when = datetime.now(timezone.utc) - timedelta(days=days)
        async with env.db() as db:
            await db.execute(update(AgentRun).values(finished_at=when))
            await db.execute(update(RunEvent).values(created_at=when))
            await db.commit()
        return await store.purge()

    async def dump():
        async with env.db() as db:
            tables = [(await db.execute(text(f"SELECT * FROM {t}"))).all()
                      for t in ("agent_runs", "run_events", "run_effects")]
        return str(tables)

    await age(6)
    assert "secret question" in await dump()
    await age(8)
    left = await dump()
    assert "secret" not in left and "keep me" in left
    assert [e.type for e in await events(ended)]  # metadata stays
    await age(31)
    assert await store.get(ended.id, ended.user_id) is None
    assert await store.get(open_run.id, open_run.user_id)  # its action still needs an answer
    effect = (await effects(env, open_run))[0]
    await store.resolve_effect(open_run.id, effect.id, rs.USER, "applied", None, False)
    await age(31)
    assert await store.get(open_run.id, open_run.user_id) is None


# ── HTTP ─────────────────────────────────────────────────────────────────────


@pytest.fixture
async def http(env, monkeypatch):
    import httpx
    from fastapi import FastAPI

    from app.api.routes import runs
    from app.config import settings
    from app.core.rate_limiter import limiter
    from app.core.security import get_current_user
    from app.db.session import get_db

    async def db():
        async with env.db() as session:
            yield session

    who = SimpleNamespace(id=rs.USER)
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(runs.router, prefix="/api")
    app.dependency_overrides = {get_db: db, get_current_user: lambda: who}
    monkeypatch.setattr(settings, "runs_api_enabled", True)
    monkeypatch.setattr(runs, "run_executor", await env.executor())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://t/api/runs") as client:
        yield SimpleNamespace(client=client, who=who, settings=settings)


def sse(body):
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


async def start(http, key, **extra):
    return await http.client.post("/", json={"agent_id": rs.AGENT, "message": "hi", **extra},
                                  headers={"Idempotency-Key": key})


async def test_http_create_repeat_and_mismatch(env, http):
    first = await start(http, "key-http-1")
    assert first.status_code == 201
    again = await start(http, "key-http-1")
    assert (again.status_code, again.json()["id"]) == (200, first.json()["id"])
    assert (await start(http, "key-http-1", message="other")).status_code == 422
    assert (await http.client.post("/", json={"agent_id": rs.AGENT, "message": "hi"})).status_code == 422  # no key
    assert (await start(http, "key-http-x", unknown_limit=[])).status_code == 422
    await until(SimpleNamespace(id=first.json()["id"], user_id=rs.USER), "succeeded")
    await agent_manager.stop_agent(rs.AGENT)
    assert (await start(http, "key-http-1")).json()["status"] == "succeeded"  # a late retry still gets its answer
    http.who.id = "user-2"
    for path in ("", "/events"):
        assert (await http.client.get(f"/{first.json()['id']}{path}")).status_code == 404


async def test_http_reconnecting_at_any_event_sees_each_once(env, http):
    env.server.script = [[say("Sending. "), call("send_note", {"text": "x"})], [say("All "), say("done.")]]
    run_id = (await start(http, "key-http-2")).json()["id"]
    whole = sse((await http.client.get(f"/{run_id}/events")).text)  # ends by itself with the run
    seqs = [e["seq"] for e in whole]
    assert seqs == list(range(1, len(seqs) + 1)) and whole[-1]["type"] == "succeeded"
    assert whole[-1]["content"] == "Sending. All done."
    for cut in seqs:
        rest = sse((await http.client.get(f"/{run_id}/events", headers={"Last-Event-ID": str(cut)})).text)
        assert whole[:cut] + rest == whole
    assert (await http.client.get(f"/{run_id}/events?after=2&stream=false")).json() == whole[2:]


async def test_http_off_and_not_running(env, http):
    assert (await http.client.get("/capabilities")).json()["enabled"] is True
    http.settings.runs_api_enabled = False
    assert (await http.client.get("/capabilities")).json()["enabled"] is False
    assert (await start(http, "key-http-3")).status_code == 404
    http.settings.runs_api_enabled = True
    from app.api.routes import runs

    await runs.run_executor.stop()
    assert (await http.client.get("/capabilities")).json()["enabled"] is False
    assert (await start(http, "key-http-3")).status_code == 503


async def test_http_cancel_and_resolve_errors(env, http):
    env.server.script = [[say("x"), "hang"]]
    run_id = (await start(http, "key-http-4")).json()["id"]
    assert (await http.client.post(f"/{run_id}/resume")).status_code in (200, 409)
    assert (await http.client.post(f"/{run_id}/cancel")).status_code == 200
    await until(SimpleNamespace(id=run_id, user_id=rs.USER), "cancelled")
    assert (await http.client.post(f"/{run_id}/pause")).status_code == 409
    missing = await http.client.post(f"/{run_id}/effects/nope/resolve", json={"outcome": "applied"})
    assert missing.status_code == 404
