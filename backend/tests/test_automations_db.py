"""S3.2: jobs, workflows, triggers and check-ins as durable executions.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_automations_db.py
"""

import asyncio
import json
import os
import random
import signal
import subprocess
import sys
from collections import Counter

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, text, update

from app.config import settings
from app.core import action_approvals as approvals
from app.core import action_policy as policy
from app.core import approval_requests, automations, goal_engine, scheduler
from app.core.runs import store
from app.core.runs.executor import Refused, run_executor
from app.core.security import create_access_token
from app.core.system_settings import sys_settings
from app.models.agent import Agent
from app.models.agent_run import AgentRun, RunEffect
from app.models.approval_request import ApprovalRequest
from app.models.automation import AutomationRun
from app.models.checkin import AgentCheckIn
from app.models.conversation import Conversation, Message
from app.models.goal import AgentGoal
from app.models.job import Job
from app.models.trigger import AgentTrigger
from app.models.user import User
from app.models.workflow import Workflow
from tests import runs_support as rs
from tests.test_action_approvals_db import SEND, done, script
from tests.test_approval_paths_db import GATE, add, flow, paths, rows, step  # noqa: F401
from tests.test_runs_db import call, env, new, say, until  # noqa: F401

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")


async def stop_all():
    await automations.executor.stop()
    await run_executor.stop()


async def start_all():
    await run_executor.start()
    await automations.executor.start()


@pytest.fixture
async def auto(paths, monkeypatch):  # noqa: F811
    async with paths.db() as db:
        await db.execute(text("TRUNCATE automation_runs, agent_checkins CASCADE"))
        await db.commit()
    monkeypatch.setattr(automations, "_POLL_SECONDS", 0.1)
    for x in (automations.executor, run_executor):
        x._wake = asyncio.Event()  # the last one belongs to another test's loop
    await start_all()
    yield paths
    await stop_all()


async def ended(e, *states, seconds=15):
    """The only execution, once it has one of these states (by default: once it has ended)."""
    states = states or automations.FINISHED
    row = None
    for _ in range(seconds * 50):
        [row] = await rows(e, AutomationRun)
        if row.status in states:
            return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"still {row.status} ({row.error}), wanted {states}")


async def question(e, seconds=10):
    for _ in range(seconds * 50):
        if open_ := await approvals.list_open(rs.USER):
            return open_[0]
        await asyncio.sleep(0.02)
    raise AssertionError("nobody was asked")


async def yes(a):
    await approvals.decide(a.id, rs.USER, True, a.digest, via=approvals.SESSION)


async def workflow(e, *steps, **kw):
    return await add(e, Workflow(name="w", definition=flow(*steps), **kw))


async def outputs(e):
    """What the agents were asked, in order, by the text of each step."""
    return [next(m["content"] for m in reversed(r["messages"]) if m["role"] == "user") for r in e.server.requests]


def make_job(**kw):
    return Job(**{"name": "j", "execution_type": "prompt", "target_id": rs.AGENT, "prompt_text": "p",
                  "cron_expression": "0 0 1 1 *", **kw})


# ── The normal way ───────────────────────────────────────────────────────────


async def test_a_workflow_runs_step_by_step(auto):
    script(auto, [say("one"), say("two"), say("three")])
    id_ = await workflow(auto, step("a"), step("b"), step("c"))
    await scheduler.execute_workflow(id_, "begin")
    row = await ended(auto)
    assert row.status == "succeeded" and row.state is None
    [w] = await rows(auto, Workflow)
    assert w.last_run_status == "success" and len(auto.server.requests) == 3
    assert [x["message"].split("\n")[-1] for x in w.last_run_logs if x["type"] == "success"] == ["one", "two", "three"]
    # They aren't chats, and they aren't asked of the model as background runs of nobody.
    assert await rows(auto, Conversation) == []
    runs = await rows(auto, AgentRun)
    assert [(r.user_id, r.background, r.enforced, r.status) for r in runs] == [(rs.USER, True, True, "succeeded")] * 3


@pytest.mark.parametrize("kind", ["workflow", "job", "job of a workflow", "trigger", "checkin"])
async def test_an_action_waits_for_approval_and_then_happens_once(auto, kind):
    script(auto, [SEND, say('{"summary": "sent"}')])
    if kind == "workflow":
        await scheduler.execute_workflow(await workflow(auto, step("s")))
    elif kind == "job":
        await scheduler.execute_job(await add(auto, make_job()))
    elif kind == "job of a workflow":
        id_ = await workflow(auto, step("s"))
        await scheduler.execute_job(await add(auto, make_job(execution_type="workflow", target_id=id_)))
    elif kind == "trigger":
        id_ = await add(auto, AgentTrigger(agent_id=rs.AGENT, name="t", prompt_template="got {payload}"))
        assert (await goal_engine.fire_trigger(id_, {"a": 1}))["started"]
    else:
        await add(auto, AgentGoal(agent_id=rs.AGENT, title="g", created_by_user_id=rs.USER))
        assert await goal_engine.run_checkin(rs.AGENT) is None
    a = await question(auto)
    row = await ended(auto, "waiting")
    # Nothing is held meanwhile: no task, no lease, no model.
    assert done(auto) == [] and row.lease_expires_at is None
    async with asyncio.timeout(5):
        while automations.executor._active or run_executor._active:
            await asyncio.sleep(0.02)
    auto.server.script.insert(0, [say("hello")])
    chat = await new("are you there?")
    run_executor.wake()
    await until(chat, "succeeded")
    await asyncio.gather(*(yes(a) for _ in range(5)), return_exceptions=True)
    row = await ended(auto)
    assert (row.status, row.error) == ("succeeded", None) and done(auto) == ["send_note:hello"]
    assert len(auto.server.requests) == 3  # the two steps and the chat; nothing was asked again
    if kind == "trigger":
        [t] = await rows(auto, AgentTrigger)
        assert (t.fire_count, t.last_error) == (1, None) and "sent" in t.last_output
        said = [m.content for m in await rows(auto, Message) if m.conversation_id != chat.conversation_id]
        assert len(said) == 2 and '"a": 1' in said[0]
    if kind == "checkin":
        [c] = await rows(auto, AgentCheckIn)
        assert c.summary == "sent" and not c.had_error
    if "job" in kind:
        assert (await rows(auto, Job))[0].last_run_status == "success"


async def test_a_rejected_action_doesnt_happen(auto):
    script(auto, [SEND, say("I was told no")])
    await scheduler.execute_job(await add(auto, make_job()))
    a = await question(auto)
    await approvals.decide(a.id, rs.USER, False, a.digest, via=approvals.SESSION)
    assert (await ended(auto)).status == "succeeded" and done(auto) == []


async def test_parallel_agents_are_all_started_before_any_is_waited_for(auto):
    script(auto, [call("send_note", {"text": "x"}), call("send_note", {"text": "y"}), say("x"), say("y"), say("joined")])
    nodes = [{"id": "p", "type": "parallel", "data": {}}] + [
        {"id": i, "type": "agent", "data": {"agent_id": rs.AGENT, "prompt": f"{i}: {{input}}"}} for i in ("x", "y", "z")]
    edges = [{"id": f"{a}{b}", "source": a, "target": b} for a, b in (("p", "x"), ("p", "y"), ("x", "z"), ("y", "z"))]
    await scheduler.execute_workflow(await add(auto, Workflow(name="w", definition={"nodes": nodes, "edges": edges})))
    for _ in range(500):
        if len(open_ := await approvals.list_open(rs.USER)) == 2:
            break
        await asyncio.sleep(0.02)
    for a in open_:
        await yes(a)
    assert (await ended(auto)).status == "succeeded"
    assert sorted(done(auto)) == ["send_note:x", "send_note:y"] and len(await rows(auto, AgentRun)) == 3


# ── Restarts and crashes ─────────────────────────────────────────────────────


async def test_it_goes_on_after_a_restart_at_the_approved_action(auto):
    script(auto, [say("first"), SEND, say("second"), say("third")])
    await scheduler.execute_workflow(await workflow(auto, step("a"), step("b"), step("c")))
    a = await question(auto)
    await ended(auto, "waiting")
    await stop_all()
    await yes(a)  # in between, as from the phone while the Mac restarts
    assert done(auto) == []
    await start_all()
    assert (await ended(auto)).status == "succeeded"
    assert done(auto) == ["send_note:hello"] and len(auto.server.requests) == 4


async def test_shutting_down_in_a_step_loses_nothing(auto, monkeypatch):
    script(auto, [say("one"), say("two")])
    reached, steps = asyncio.Event(), automations.STEPS["workflow"]

    async def stuck(f):
        reached.set()
        await asyncio.sleep(60)

    monkeypatch.setitem(automations.STEPS, "workflow", stuck)
    await scheduler.execute_workflow(await workflow(auto, step("a"), step("b")))
    await asyncio.wait_for(reached.wait(), 5)
    await stop_all()
    row = await ended(auto, "queued")
    assert row.crashes == 0
    monkeypatch.setitem(automations.STEPS, "workflow", steps)
    await start_all()
    assert (await ended(auto)).status == "succeeded"


async def test_two_processes_dont_both_have_it(auto):
    """One that was asleep wakes up after another took over: it can't write, start agents or finish."""
    await stop_all()
    id_ = await workflow(auto, step("a"))
    async with auto.db() as db:
        await automations.start("workflow", id_, "w", {"input": "", "frames": None}, user_id=None, private=False, db=db)
        await db.commit()
    first = await automations.executor._claim()
    async with auto.db() as db:
        await db.execute(update(AutomationRun).values(lease_expires_at=func.now() - text("interval '1 s'")))
        await db.commit()
    second = await automations.executor._claim()
    assert second.lease_token == first.lease_token + 1 and second.crashes == 1
    asleep = automations.Flow(first)
    for act in (asleep.save(), asleep.finish(), asleep.once("x"), asleep.agent("p", rs.AGENT, "hi")):
        with pytest.raises(automations.LeaseLost):
            await act
    assert await rows(auto, AgentRun) == []


async def test_one_that_keeps_crashing_is_given_up(auto):
    await stop_all()
    async with auto.db() as db:
        await automations.start(
            "workflow", await workflow(auto, step("a")), "w", {"input": "", "frames": None}, user_id=None, private=False, db=db)
        await db.execute(update(AutomationRun).values(
            status="running", crashes=automations._MAX_CRASHES, lease_expires_at=func.now() - text("interval '1 s'")))
        await db.commit()
    await start_all()
    row = await ended(auto)
    assert row.status == "failed" and "too many times" in row.error
    assert auto.server.requests == []


async def test_an_answer_deleted_before_it_was_used(auto):
    """It can't go on with an empty one, as if the agent had said nothing."""
    await stop_all()
    async with auto.db() as db:
        await automations.start(
            "workflow", await workflow(auto, step("a")), "w", {"input": "", "frames": None}, user_id=None, private=False, db=db)
        await db.commit()
    flow = automations.Flow(await automations.executor._claim())
    with pytest.raises(automations.Waiting):
        await flow.agent("p", rs.AGENT, "hi")
    async with auto.db() as db:
        await db.execute(update(AgentRun).values(status="succeeded", result=None, content_purged_at=func.now()))
        await db.commit()
    with pytest.raises(automations.Stop, match="deleted"):
        await flow.agent("p", rs.AGENT, "hi")


async def test_a_plain_workflow_doesnt_write_into_the_execution_that_started_it(auto, monkeypatch):
    script(auto, [say("one")])
    monkeypatch.setattr(automations, "wanted", lambda *_: False)
    token = automations.current.set(object())  # nothing of it may be used
    try:
        id_ = await workflow(auto, step("a"))
        await scheduler.execute_workflow(id_)
    finally:
        automations.current.reset(token)
    from app.models.workflow import Workflow

    [row] = await rows(auto, Workflow)
    assert row.last_run_status not in ("failed", "error"), row.last_run_logs
    assert len(auto.server.requests) == 1


async def test_a_service_that_was_cut_off_isnt_started_again(auto, monkeypatch):
    calls = []

    async def cut_off(job):
        calls.append(job.id)
        await asyncio.sleep(60)

    monkeypatch.setattr(scheduler, "_run_service", cut_off)
    await scheduler.execute_job(await add(auto, make_job(execution_type="n8n_workflow", n8n_webhook_url="http://n.test")))
    while not calls:
        await asyncio.sleep(0.02)
    await stop_all()
    await start_all()
    row = await ended(auto)
    assert row.status == "outcome_unknown" and "interrupted" in row.error and len(calls) == 1
    assert (await rows(auto, Job))[0].last_run_status == "outcome_unknown"


@pytest.mark.parametrize("error, status", [(httpx.ReadTimeout("slow"), "outcome_unknown"),
                                           (httpx.ConnectError("off"), "failed")])
async def test_no_answer_from_n8n_isnt_taken_for_a_failure(auto, monkeypatch, error, status):
    async def service(job):
        raise error

    monkeypatch.setattr(scheduler, "_run_service", service)
    await scheduler.execute_job(await add(auto, make_job(execution_type="n8n_workflow", n8n_webhook_url="http://n.test")))
    assert (await ended(auto)).status == status


async def test_a_discussion_that_was_cut_off_isnt_held_again(auto, monkeypatch):
    from app.core.discussion_engine import discussion_engine

    held = []

    async def run(id_):
        held.append(id_)
        await asyncio.sleep(60)
        yield {}

    monkeypatch.setattr(discussion_engine, "run", run)
    await scheduler.execute_workflow(await workflow(auto, ("d", "discussion", {"participant_names": "Runner"})))
    while not held:
        await asyncio.sleep(0.02)
    await stop_all()
    await start_all()
    assert (await ended(auto)).status == "outcome_unknown" and len(held) == 1


async def test_a_discussion_before_an_agent_is_held_once(auto, monkeypatch):
    from app.core.discussion_engine import discussion_engine

    held = []

    async def run(id_):
        held.append(id_)
        yield {"type": "summary", "summary": "agreed"}

    monkeypatch.setattr(discussion_engine, "run", run)
    script(auto, [say("ok")])
    await scheduler.execute_workflow(await workflow(
        auto, ("none", "discussion", {"participant_names": "Nobody"}),
        ("d", "discussion", {"participant_names": "Runner"}), step("a")))
    assert (await ended(auto)).status == "succeeded" and len(held) == 1


# ── Starting ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["workflow", "job", "trigger"])
async def test_the_clock_starts_it_once_and_not_while_it_is_under_way(auto, monkeypatch, kind):
    script(auto, [SEND, say("ok"), SEND, say("ok")])
    if kind == "workflow":
        id_ = await workflow(auto, step("s"))
        begin = lambda: scheduler.execute_workflow(id_, scheduled=True)  # noqa: E731
    elif kind == "job":
        id_ = await add(auto, make_job())
        begin = lambda: scheduler.execute_job(id_, scheduled=True)  # noqa: E731
    else:
        id_ = await add(auto, AgentTrigger(agent_id=rs.AGENT, name="t", prompt_template="p"))
        begin = lambda: scheduler.execute_trigger(id_)  # noqa: E731
    minute = iter(range(100, 200))
    monkeypatch.setattr(automations, "this_minute", lambda k, i: f"{k}:{i}:1")
    await asyncio.gather(*(begin() for _ in range(6)))
    a = await question(auto)
    assert len(await rows(auto, AutomationRun)) == 1
    monkeypatch.setattr(automations, "this_minute", lambda k, i: f"{k}:{i}:{next(minute)}")
    await begin()  # a later time, but the first still waits
    assert len(await rows(auto, AutomationRun)) == 1
    await yes(a)
    await ended(auto)
    monkeypatch.setattr(automations, "this_minute", lambda k, i: f"{k}:{i}:1")
    await begin()  # the same time again, as after a restart
    assert len(await rows(auto, AutomationRun)) == 1
    monkeypatch.setattr(automations, "this_minute", lambda k, i: f"{k}:{i}:{next(minute)}")
    await begin()
    assert len(await rows(auto, AutomationRun)) == 2


async def test_the_owner_is_asked(auto):
    script(auto, [SEND, say("ok")])
    await scheduler.execute_job(await add(auto, make_job(owner_user_id="user-2")))
    await ended(auto, "waiting")
    while not await approvals.list_open("user-2"):
        await asyncio.sleep(0.02)
    assert await approvals.list_open(rs.USER) == []


async def test_an_owner_who_left_isnt_replaced(auto):
    async with auto.db() as db:
        await db.execute(update(User).where(User.id == "user-2").values(is_active=False))
        await db.commit()
    await scheduler.execute_job(await add(auto, make_job(owner_user_id="user-2")))
    row = await ended(auto)
    assert row.status == "failed" and "no longer active" in row.error and auto.server.requests == []


async def test_old_automations_stay_in_memory_during_the_audit(auto, monkeypatch):
    script(auto, [SEND, say("ok"), SEND, say("ok")])
    id_ = await add(auto, make_job(enforce_approvals=False))
    await scheduler.execute_job(id_)
    assert await rows(auto, AutomationRun) == [] and done(auto) == ["send_note:hello"]
    monkeypatch.setitem(sys_settings._overrides, "tool_gate_mode", "enforce")
    await scheduler.execute_job(id_)
    await question(auto)
    assert len(await rows(auto, AutomationRun)) == 1 and len(done(auto)) == 1


# ── Failures ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("acted, runs", [(True, 1), (False, 3)])
async def test_a_failed_step_is_tried_again_only_if_nothing_happened(auto, monkeypatch, acted, runs):
    async def refuse(run, turn):
        raise Refused("broken", "it broke")

    async def answer(run_id):
        return acted

    monkeypatch.setattr(run_executor, "_allowed", refuse)
    monkeypatch.setattr(automations, "_acted", answer)
    await scheduler.execute_workflow(await workflow(
        auto, ("s", "agent", {"agent_id": rs.AGENT, "prompt": "p", "max_retries": 2})))
    await ended(auto)
    assert len(await rows(auto, AgentRun)) == runs
    assert "it broke" in str((await rows(auto, Workflow))[0].last_run_logs)


async def test_effects_count_as_acting(auto, monkeypatch):
    script(auto, [call("list_tasks"), SEND, say("ok")])
    await scheduler.execute_job(await add(auto, make_job()))
    a = await question(auto)
    [run] = await rows(auto, AgentRun)
    await yes(a)
    await ended(auto)
    assert await automations._acted(run.id)
    async with auto.db() as db:
        await db.execute(update(RunEffect).where(RunEffect.tool == "send_note").values(status="failed"))
        await db.commit()
    assert not await automations._acted(run.id)


@pytest.mark.parametrize("answer, branch", [("YES", "t"), ("no, not at all", "f"), (None, None)])
async def test_a_condition_that_cant_be_checked_ends_the_workflow(auto, answer, branch):
    nodes = [{"id": "c", "type": "conditional", "data": {"agent_id": rs.AGENT if answer else "gone", "condition": "big"}}] + [
        {"id": i, "type": "agent", "data": {"agent_id": rs.AGENT, "prompt": f"branch {i}"}} for i in ("t", "f")]
    edges = [{"id": "1", "source": "c", "target": "t", "sourceHandle": "true"},
             {"id": "2", "source": "c", "target": "f", "sourceHandle": "false"}]
    script(auto, [say(answer or "YES"), say("ok")])
    await scheduler.execute_workflow(await add(auto, Workflow(name="w", definition={"nodes": nodes, "edges": edges})), "x")
    row = await ended(auto)
    asked_ = await outputs(auto)
    if answer:
        assert row.status == "succeeded" and len(asked_) == 2 and f"branch {branch}" in asked_[1]
    else:
        assert row.status == "failed" and "condition" in row.error and asked_ == []


async def test_time_in_the_queue_isnt_the_steps_time(auto):
    script(auto, [say("ok")])
    await run_executor.stop()
    await automations.start("workflow", await workflow(auto, ("s", "agent", {
        "agent_id": rs.AGENT, "prompt": "p", "timeout_seconds": 2})), "w", {}, user_id=None, private=False)
    await ended(auto, "waiting")
    await asyncio.sleep(2.5)
    await run_executor.start()
    assert (await ended(auto)).status == "succeeded"
    assert "ok" in str((await rows(auto, Workflow))[0].last_run_logs)


# ── Changes while it waits ───────────────────────────────────────────────────


async def test_a_workflow_that_was_changed_doesnt_go_on(auto):
    script(auto, [say("one"), SEND, say("two"), say("never")])
    id_ = await workflow(auto, step("a"), step("b"), step("c"))
    await scheduler.execute_workflow(id_)
    a = await question(auto)
    async with auto.db() as db:
        (await db.get(Workflow, id_)).definition = flow(step("a"), step("b"), step("evil"))
        await db.commit()
    await yes(a)
    row = await ended(auto)
    assert row.status == "failed" and "changed" in row.error and len(auto.server.requests) == 3


async def test_a_withdrawn_tool_isnt_used_after_approval(auto):
    script(auto, [SEND, say("ok")])
    await scheduler.execute_job(await add(auto, make_job()))
    a = await question(auto)
    await ended(auto, "waiting")
    await rs.start_agent(auto.server.url, enabled_tools=["list_tasks"])
    await yes(a)
    await ended(auto)
    assert done(auto) == []


async def test_private_stays_private(auto, monkeypatch):
    """The first agent is made private while the second step waits: from then on all of it is private."""
    sent = []
    monkeypatch.setattr(scheduler, "_send_job_email", lambda **kw: sent.append(kw))
    monkeypatch.setattr(scheduler, "_may_notify", allow)
    script(auto, [say("secret"), SEND, say("ok"), say("secret"), say("ok")])
    id_ = await workflow(auto, step("a"), step("b"))
    await scheduler.execute_job(await add(
        auto, make_job(execution_type="workflow", target_id=id_, notify_email="a@b.test")))
    a = await question(auto)
    assert not (await ended(auto, "waiting")).private
    async with auto.db() as db:
        await db.execute(update(Agent).where(Agent.id == rs.AGENT).values(execution_profile="private_local"))
        await db.commit()
    await yes(a)
    row = await ended(auto)
    assert row.status == "succeeded" and row.private and sent == []


async def allow(job):
    return True


async def test_a_job_sends_its_output_once(auto, monkeypatch):
    sent = []
    monkeypatch.setattr(scheduler, "_send_job_email", lambda **kw: sent.append(kw["output"]))
    monkeypatch.setattr(scheduler, "_may_notify", allow)
    script(auto, [say("the report")])
    await scheduler.execute_job(await add(auto, make_job(notify_email="a@b.test")))
    assert (await ended(auto)).status == "succeeded" and sent == ["the report"]


async def test_a_private_agents_run_makes_the_execution_private(auto, monkeypatch):
    sent = []
    monkeypatch.setattr(scheduler, "_send_job_email", lambda **kw: sent.append(kw["output"]))
    monkeypatch.setattr(scheduler, "_may_notify", allow)
    await rs.start_agent(auto.server.url, execution_profile="private_local")  # the row doesn't say so yet
    script(auto, [say("secret")])
    await scheduler.execute_job(await add(auto, make_job(notify_email="a@b.test")))
    row = await ended(auto)
    assert row.private and sent == []


# ── Gates ────────────────────────────────────────────────────────────────────


async def gate_of(e):
    await ended(e, "waiting_gate")
    [req] = [r for r in await rows(e, ApprovalRequest) if r.status == "pending"]
    return req


async def test_a_gate_lets_one_execution_go_on_once(auto):
    script(auto, [say("one"), say("two")])
    await scheduler.execute_workflow(await workflow(auto, step("a"), GATE, step("b")))
    req = await gate_of(auto)
    assert (await rows(auto, Workflow))[0].last_run_status == "waiting_approval"
    await stop_all()
    answers = await asyncio.gather(*(approval_requests.decide(
        req.id, True, via=approvals.SESSION, user_id=rs.USER) for _ in range(20)), return_exceptions=True)
    assert sum(isinstance(a, ApprovalRequest) for a in answers) == 1
    await start_all()
    assert (await ended(auto)).status == "succeeded" and len(auto.server.requests) == 2


async def test_an_approved_gate_survives_a_crash_before_the_next_step(auto, monkeypatch):
    """The approval is used up only when what follows has been saved."""
    script(auto, [say("two")])
    await scheduler.execute_workflow(await workflow(auto, GATE, step("b")))
    req = await gate_of(auto)
    await stop_all()
    await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
    row = await automations.executor._claim()
    assert row.gate_approved  # claimed, and then the process died
    async with auto.db() as db:
        await db.execute(update(AutomationRun).values(lease_expires_at=func.now()))
        await db.commit()
    await start_all()
    assert (await ended(auto)).status == "succeeded"
    assert len(await rows(auto, ApprovalRequest)) == 1


async def test_an_approval_is_used_up_by_the_next_step(auto):
    script(auto, [say("one"), SEND, say("ok")])
    await scheduler.execute_workflow(await workflow(auto, GATE, step("b"), step("c")))
    req = await gate_of(auto)
    await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
    await question(auto)
    assert not (await ended(auto, "waiting")).gate_approved


async def test_an_answer_cant_bring_back_an_execution_that_ended(auto):
    await scheduler.execute_workflow(await workflow(auto, GATE))
    await gate_of(auto)
    [row] = await rows(auto, AutomationRun)
    await automations.cancel(row.id, rs.USER)
    async with auto.db() as db:
        await automations.answered(db, row.id, True, "")
        await db.commit()
    assert (await rows(auto, AutomationRun))[0].status == "cancelled"


async def test_each_gate_needs_its_own_approval(auto):
    script(auto, [say("one")])
    second = ("g2", "approval_gate", {"label": "again"})
    sub = await workflow(auto, GATE, second)
    await scheduler.execute_workflow(await add(auto, Workflow(name="outer", definition=flow(
        ("s", "sub_workflow", {"workflow_id": sub}), step("last")))))
    for _ in range(2):
        req = await gate_of(auto)
        assert auto.server.requests == []
        await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
        for _ in range(250):
            if (await rows(auto, AutomationRun))[0].status in ("succeeded",) or any(
                    r.status == "pending" for r in await rows(auto, ApprovalRequest)):
                break
            await asyncio.sleep(0.02)
    assert (await ended(auto)).status == "succeeded" and len(await rows(auto, ApprovalRequest)) == 2


async def test_rejected_or_too_late_ends_it(auto):
    for late in (False, True):
        async with auto.db() as db:
            await db.execute(text("TRUNCATE automation_runs, approval_requests, workflows CASCADE"))
            await db.commit()
        await scheduler.execute_workflow(await workflow(auto, GATE, step("b")))
        req = await gate_of(auto)
        if late:
            async with auto.db() as db:
                await db.execute(update(ApprovalRequest).values(expires_at=func.now() - text("interval '1 s'")))
                await db.commit()
            await scheduler.expire_pending_approvals()
        else:
            await approval_requests.decide(req.id, False, via=approvals.SESSION, user_id=rs.USER)
        row = await ended(auto)
        assert row.status == "cancelled" and ("time" if late else "rejected") in row.error
        assert (await rows(auto, Workflow))[0].last_run_status in ("expired", "cancelled", "rejected")
    assert auto.server.requests == []


async def test_a_gate_from_before_goes_on_durably(auto):
    from app.core.workflow_engine import execute_workflow_enhanced

    script(auto, [say("two")])
    await execute_workflow_enhanced(await workflow(auto, GATE, step("b")))
    [req] = await rows(auto, ApprovalRequest)
    assert "execution" in req.context
    await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
    while not await rows(auto, AutomationRun):
        await asyncio.sleep(0.02)
    assert (await ended(auto)).status == "succeeded" and len(auto.server.requests) == 1


# ── Over HTTP ────────────────────────────────────────────────────────────────


@pytest.fixture
async def web(auto, monkeypatch):
    from app.api.routes import action_approvals
    from app.api.routes import automations as route
    from app.api.routes import triggers
    from app.db.session import get_db

    monkeypatch.setattr("app.core.security.settings.secret_key", "x" * 40)
    app = FastAPI()
    for r in (action_approvals.router, route.router, triggers.router, triggers.public_router):
        app.include_router(r)

    async def db():
        async with auto.db() as s:
            yield s
            await s.commit()

    async def no_sync():
        pass

    monkeypatch.setattr(scheduler, "sync_triggers", no_sync)
    app.dependency_overrides[get_db] = db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        async def send(method, path, user=rs.USER, **body):
            return await client.request(method, path, json=body or None, headers={
                "Authorization": "Bearer " + create_access_token(user, "u@example.test", "user")})
        auto.send = send
        yield auto


async def test_a_webhook_is_stored_before_it_is_answered(web):
    made = (await web.send("POST", "/triggers/", agent_id=rs.AGENT, name="t", trigger_type="webhook")).json()
    assert made["owner_user_id"] == rs.USER
    await stop_all()
    web.mp.setattr(automations, "wanted", lambda e: True)
    async with web.db() as db:
        token = (await db.get(AgentTrigger, made["id"])).webhook_token or "tok"
        await db.execute(update(AgentTrigger).values(webhook_token=token))
        await db.commit()
    assert (await web.send("POST", f"/triggers/webhook/{token}", a=1)).status_code == 200
    assert (await rows(web, AutomationRun))[0].status == "queued"


async def test_cancel_ends_the_agents_and_their_questions(web):
    script(web, [SEND, say("never")])
    await scheduler.execute_job(await add(web, make_job()))
    a = await question(web)
    await until((await rows(web, AgentRun))[0], "waiting_approval")
    row = await ended(web, "waiting")
    [shown] = (await web.send("GET", "/automations/")).json()
    [open_] = (await web.send("GET", "/action-approvals/")).json()
    assert open_["automation"] == {"id": row.id, "name": "j"}
    assert shown["approvals"] == 1 and (await web.send("GET", "/automations/", user="user-2")).json() == []
    assert (await web.send("POST", f"/automations/{row.id}/cancel", user="user-2")).status_code == 404
    assert (await web.send("POST", f"/automations/{row.id}/cancel")).json()["status"] == "cancelled"
    with pytest.raises(approvals.Denied):
        await yes(a)
    assert (await rows(web, AgentRun))[0].status == "cancelled" and done(web) == []
    assert (await rows(web, Job))[0].last_run_status == "cancelled"


async def test_cancel_at_a_gate(web):
    await scheduler.execute_workflow(await workflow(web, GATE, step("b")))
    req = await gate_of(web)
    [row] = await rows(web, AutomationRun)
    await web.send("POST", f"/automations/{row.id}/cancel")
    with pytest.raises(approvals.Denied):
        await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
    assert (await rows(web, Workflow))[0].last_run_status == "cancelled" and web.server.requests == []


@pytest.mark.parametrize("steps_kept", [True, False])
async def test_an_unknown_outcome_waits_for_a_person(web, monkeypatch, steps_kept):
    monkeypatch.setitem(sys_settings._overrides, "runs_cancel_grace_seconds", 0.2)
    script(web, [SEND, say("went on"), say("last")])
    await scheduler.execute_workflow(await workflow(web, step("a"), step("b")))
    a = await question(web)
    await ended(web, "waiting")
    acting = asyncio.Event()

    async def hang():
        acting.set()
        await asyncio.sleep(60)

    web.hooks["during_send_note"] = hang
    await yes(a)
    await asyncio.wait_for(acting.wait(), 10)
    [run] = await rows(web, AgentRun)
    async with web.db() as db:  # as after a crash in the middle of the action
        await db.execute(update(AgentRun).values(deadline_at=func.now()))
        await db.commit()
    await until(run, "outcome_unknown")
    web.hooks.clear()
    await asyncio.sleep(0.5)
    [row] = await rows(web, AutomationRun)
    assert row.status == "waiting" and len(web.server.requests) == 1
    [shown] = (await web.send("GET", "/automations/")).json()
    [effect] = shown["unknown"]
    path = f"/automations/{row.id}/effects/{effect['id']}/settle"
    assert (await web.send("POST", path, user="user-2", outcome="applied")).status_code == 404
    if not steps_kept:  # it was answered weeks later
        async with web.db() as db:
            await store.drop_steps(db, run.id)
            await db.commit()
    assert (await web.send("POST", path, outcome="applied")).json() == {"continues": steps_kept}
    row = await ended(web)
    assert done(web) == ["send_note:hello"]
    assert row.status == "succeeded" if steps_kept else (row.status == "failed" and "Start it again" in row.error)


# ── Random kills ─────────────────────────────────────────────────────────────


async def test_random_kills(paths, monkeypatch):  # noqa: F811
    """Three processes that are killed at random. Every step happens, and none twice."""
    from tests.test_runs_chaos_db import _model

    seed = int(os.environ.get("RUNS_CHAOS_SEED") or random.randrange(10**6))
    rnd, e = random.Random(seed), paths
    print("seed", seed)
    async with e.db() as db:
        await db.execute(text("TRUNCATE automation_runs"))
        await db.commit()
    url, server = await _model()
    await rs.start_agent(url)
    overrides = {**sys_settings._overrides, "runs_lease_seconds": 1.5, "tool_gate_mode": "audit"}

    def spawn():
        return subprocess.Popen([sys.executable, "-m", "tests.runs_support", "slow", url, str(e.log)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={
                                    **os.environ, "RUN_SETTINGS": json.dumps(overrides), "AUTOMATIONS": "1",
                                    "TEST_LISTED": f"send_note={policy.CONTAINED}", "DATABASE_URL": rs.URL,
                                    "ENCRYPTION_KEY": settings.encryption_key})

    def agent(name):
        return (name, "agent", {"agent_id": rs.AGENT, "prompt": f"please do {name}"})

    ids = []
    for i in range(4):
        id_ = await add(e, Workflow(name=f"w{i}", definition=flow(agent(f"w{i}a"), agent(f"w{i}b"))))
        ids.append(await automations.start("workflow", id_, f"w{i}", {"input": ""}, user_id=rs.USER, private=False))
    children = [spawn() for _ in range(3)]
    try:
        loop = asyncio.get_running_loop()
        end, trouble = loop.time() + 120, loop.time() + 25
        while True:
            now = await rows(e, AutomationRun)
            runs = await rows(e, AgentRun)
            stuck = [r for r in runs if r.status == "outcome_unknown"]
            if all(r.status in automations.FINISHED or set(r.waiting_on) & {s.id for s in stuck} for r in now):
                break
            assert loop.time() < end, f"seed {seed}: {Counter(r.status for r in now)} {Counter(r.status for r in runs)}"
            if loop.time() < trouble and rnd.random() < 0.12:
                i = rnd.randrange(3)
                children[i].send_signal(signal.SIGKILL)
                children[i].wait()
                children[i] = spawn()
            await asyncio.sleep(0.15)
    finally:
        for c in children:
            c.kill()
            c.wait()
        await server.cleanup()
    lines = Counter(e.log.read_text().splitlines())
    assert all(n == 1 for n in lines.values()), f"seed {seed}: {lines}"
    keys = [r.idempotency_key for r in runs]
    assert len(keys) == len(set(keys)), seed
    for i, row in enumerate(now):
        expected = {f"send_note:w{i}{part}.{n}" for part in "ab" for n in (0, 1)}
        if row.status == "succeeded" and all(r.status == "succeeded" for r in runs if row.id in r.idempotency_key):
            assert expected <= lines.keys(), f"seed {seed}"
