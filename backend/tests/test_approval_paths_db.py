"""S3: the ways around the gate — HTTP, workflow gates, automations, the model's own request, Telegram.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_approval_paths_db.py
"""

import asyncio
import os
import re
import sys
from types import SimpleNamespace

import bcrypt
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text

from app.core import action_approvals as approvals
from app.core import action_policy as policy
from app.core import approval_requests
from app.core.runs import store
from app.core.security import create_access_token
from app.core.system_settings import sys_settings
from app.core.workflow_engine import execute_workflow_enhanced
from app.models.agent_run import AgentRun
from app.models.api_key import ApiKey
from app.models.approval_request import ApprovalRequest
from app.models.goal import AgentGoal
from app.models.job import Job
from app.models.trigger import AgentTrigger
from app.models.workflow import Workflow
from tests import runs_support as rs
from tests.test_action_approvals_db import SEND, Mac, asked, done, script
from tests.test_runs_db import call, env, new, say, until  # noqa: F401

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")


@pytest.fixture
async def paths(env, monkeypatch):  # noqa: F811
    """Everything uses the test database. The gate is in audit mode, as after an update."""
    import app.core.goal_engine
    import app.core.scheduler
    import app.integrations.telegram_bot
    import app.tools.approval_tools
    import app.db.session  # noqa: F401

    for module in [m for n, m in list(sys.modules.items()) if n.startswith("app.") and hasattr(m, "async_session_factory")]:
        monkeypatch.setattr(module, "async_session_factory", env.db)
    async with env.db() as db:
        await db.execute(text("TRUNCATE action_approvals, approval_devices, approval_requests, workflows, jobs, "
                              "agent_triggers, agent_goals, api_keys CASCADE"))
        await db.commit()
    monkeypatch.setitem(sys_settings._overrides, "tool_gate_mode", "audit")
    monkeypatch.setitem(policy._LISTED, "send_note", policy.LOCAL)
    yield env


async def add(e, row):
    async with e.db() as db:
        db.add(row)
        await db.commit()
        return row.id


async def rows(e, model):
    async with e.db() as db:
        return list((await db.execute(select(model).order_by(model.created_at))).scalars())


async def settled():
    while approval_requests._tasks:
        await asyncio.gather(*approval_requests._tasks, return_exceptions=True)


# ── HTTP ─────────────────────────────────────────────────────────────────────


@pytest.fixture
async def http(paths, monkeypatch):
    from app.api.routes import action_approvals, auth, system_settings
    from app.api.routes import approvals as requests_
    from app.db.session import get_db

    async def db():
        async with paths.db() as session:
            yield session
            await session.commit()

    monkeypatch.setattr("app.core.security.settings.secret_key", "x" * 40)
    app = FastAPI()
    for module in (action_approvals, requests_, auth, system_settings):
        app.include_router(module.router, prefix="/api")
    app.dependency_overrides[get_db] = db
    keys = {}
    for name, can in (("key", False), ("screen", True)):
        raw = f"sk-sutra_{name:x<7}" + os.urandom(8).hex()
        await add(paths, ApiKey(user_id=rs.USER, name=name, key_prefix=raw[:16], can_approve=can,
                                key_hash=bcrypt.hashpw(raw.encode(), bcrypt.gensalt(4)).decode()))
        keys[name] = raw
    keys["session"] = create_access_token(rs.USER, "u1@example.test", "user")
    keys["stranger"] = create_access_token("user-2", "u2@example.test", "user")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        async def request(who, method, path, **body):
            return await client.request(method, f"/api{path}", json=body or None,
                                        headers={"Authorization": f"Bearer {keys[who]}"})
        paths.http = request
        yield paths


async def test_who_may_approve_over_http(http):
    script(http, [SEND, say("ok")] * 2)
    await http.executor()
    for who, status in (("screen", 200), ("session", 200)):
        run = await new(background=True)
        a = await asked(run)
        listed = (await http.http("key", "GET", f"/action-approvals/?run_id={run.id}")).json()
        assert listed[0]["digest"] == a.digest and listed[0]["arguments"] == {"text": "hello"}
        assert (await http.http("stranger", "GET", "/action-approvals/")).json() == []
        path = f"/action-approvals/{a.id}/decide"
        assert (await http.http("stranger", "POST", path, approve=True, digest=a.digest)).status_code == 404
        assert (await http.http("key", "POST", path, approve=True, digest=a.digest)).status_code == 403
        assert (await http.http(who, "POST", path, approve=True, digest="0" * 64)).status_code == 409
        assert (await http.http(who, "POST", path, approve=True, digest=a.digest, via="session")).status_code == 422
        assert (await http.http(who, "POST", path, approve=True, digest=a.digest)).status_code == status
        await until(run, "succeeded")
    assert len(done(http)) == 2


async def test_touch_id_over_http(http, monkeypatch):
    monkeypatch.setitem(policy._LISTED, "send_note", policy.EXTERNAL)
    script(http, [SEND, say("ok")])
    await http.executor()
    run = await new(background=True)
    await asked(run)
    a = (await http.http("key", "GET", "/action-approvals/")).json()[0]
    path = f"/action-approvals/{a['id']}/decide"
    assert (await http.http("session", "POST", path, approve=True, digest=a["digest"])).status_code == 403
    mac = Mac()
    mac.id = (await http.http("key", "POST", "/action-approvals/devices", name="Mac", public_key=mac.public)).json()["id"]
    code = approvals.fingerprint(mac.public)
    assert (await http.http("screen", "POST", f"/action-approvals/devices/{mac.id}/confirm", code=code)).status_code == 403
    assert (await http.http("session", "POST", f"/action-approvals/devices/{mac.id}/confirm", code=code)).status_code == 200
    found = await approvals.get(a["id"], rs.USER)
    assert approvals.signed_text(found).decode() == a["to_sign"]
    answer = await http.http("key", "POST", path, approve=True, digest=a["digest"], **mac.sign(found))
    assert answer.status_code == 200, answer.text
    await until(run, "succeeded")
    assert len(done(http)) == 1


async def test_a_key_cant_give_itself_more_rights(http):
    assert (await http.http("screen", "POST", "/auth/api-keys", name="n", can_approve=True)).status_code == 403
    key = next(k for k in await rows(http, ApiKey) if k.name == "key")
    assert (await http.http("key", "PATCH", f"/auth/api-keys/{key.id}", can_approve=True)).status_code == 403
    for setting in ({"tool_gate_mode": "off"}, {"read_only_tools": "send_email"}):
        assert (await http.http("screen", "PATCH", "/settings/system/", updates=setting)).status_code == 403
    assert (await http.http("screen", "DELETE", "/settings/system/reset")).status_code == 403
    assert (await http.http("session", "PATCH", f"/auth/api-keys/{key.id}", can_approve=True)).json()["can_approve"]


async def test_old_requests_need_a_person_too(http):
    id_ = await add(http, ApprovalRequest(title="t", requester_agent_id=rs.AGENT))
    assert (await http.http("key", "POST", f"/approvals/{id_}/approve")).status_code == 403
    assert (await http.http("screen", "POST", f"/approvals/{id_}/approve")).status_code == 200
    again = await http.http("screen", "POST", f"/approvals/{id_}/approve")
    assert again.status_code == 400 and again.json()["detail"].startswith("Request is already")


async def test_a_paused_workflow_cant_be_made_up(http):
    made = await http.http("screen", "POST", "/approvals/", title="t", context={"execution": [{}], "why": "x"})
    assert made.json()["context"] == {"why": "x"}


# ── Workflow gates ───────────────────────────────────────────────────────────


def flow(*nodes):
    return {"nodes": [{"id": i, "type": t, "data": d} for i, t, d in nodes],
            "edges": [{"source": a[0], "target": b[0]} for a, b in zip(nodes, nodes[1:])]}


def step(id_):
    return (id_, "agent", {"agent_id": rs.AGENT, "prompt": id_ + " {input}"})


def steps(e):
    """The prompts the agent got, without what Sutra puts in front."""
    return [re.search(r"(?:^|\n)((?:first|last|a|b) .*)$", r["messages"][-1]["content"], re.S)[1].strip()
            for r in e.server.requests]


GATE = ("gate", "approval_gate", {"label": "Go on?"})


async def test_a_gate_serves_one_execution_and_repeats_nothing(paths):
    id_ = await add(paths, Workflow(name="w", definition=flow(step("first"), GATE, step("last"))))
    script(paths, [say("one"), say("two"), say("three")])
    assert (await execute_workflow_enhanced(id_, "in"))["status"] == "waiting_approval"
    req, = await rows(paths, ApprovalRequest)
    await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
    await settled()
    assert steps(paths) == ["first in", "last one"]
    flow_, = await rows(paths, Workflow)
    assert flow_.last_run_status == "success"
    assert (await execute_workflow_enhanced(id_, "in"))["status"] == "waiting_approval"  # its own approval
    assert [r.status for r in await rows(paths, ApprovalRequest)] == ["approved", "pending"]


async def test_a_gate_in_a_sub_workflow(paths):
    sub = await add(paths, Workflow(name="sub", definition=flow(step("a"), GATE, step("b"))))
    top = await add(paths, Workflow(name="top", definition=flow(
        step("first"), ("sub", "sub_workflow", {"workflow_id": sub}), step("last"))))
    script(paths, [say(str(i)) for i in range(4)])
    assert (await execute_workflow_enhanced(top))["status"] == "waiting_approval"
    req, = await rows(paths, ApprovalRequest)
    await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
    await settled()
    assert [s.split()[0] for s in steps(paths)] == ["first", "a", "b", "last"]


async def test_a_workflow_changed_while_it_waited(paths):
    id_ = await add(paths, Workflow(name="w", definition=flow(GATE, step("last"))))
    await execute_workflow_enhanced(id_)
    async with paths.db() as db:
        (await db.get(Workflow, id_)).definition = flow(GATE, step("other"))
        await db.commit()
    req, = await rows(paths, ApprovalRequest)
    await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
    await settled()
    assert paths.server.requests == [] and (await rows(paths, Workflow))[0].last_run_status == "failed"


async def test_a_gate_after_a_parallel_node_isnt_skipped(paths):
    id_ = await add(paths, Workflow(name="w", definition=flow(("p", "parallel", {}), GATE, step("last"))))
    assert (await execute_workflow_enhanced(id_, "x"))["status"] == "failed"
    assert paths.server.requests == []


async def test_twenty_answers_to_one_gate(paths):
    id_ = await add(paths, Workflow(name="w", definition=flow(GATE, step("last"))))
    await execute_workflow_enhanced(id_)
    req, = await rows(paths, ApprovalRequest)
    answers = await asyncio.gather(*(approval_requests.decide(
        req.id, True, via=approvals.SESSION, user_id=rs.USER) for _ in range(20)), return_exceptions=True)
    await settled()
    assert sum(isinstance(a, ApprovalRequest) for a in answers) == 1 and len(paths.server.requests) == 1


# ── Automations ──────────────────────────────────────────────────────────────


async def run_automation(e, kind, **flags):
    from app.core.goal_engine import fire_trigger, run_checkin
    from app.core.scheduler import execute_job

    if kind == "workflow":
        await execute_workflow_enhanced(await add(e, Workflow(name="w", definition=flow(step("s")), **flags)))
    elif kind == "job":
        await execute_job(await add(e, Job(
            name="j", execution_type="prompt", target_id=rs.AGENT, prompt_text="p", cron_expression="0 0 1 1 *", **flags)))
    elif kind == "trigger":
        await fire_trigger(await add(e, AgentTrigger(agent_id=rs.AGENT, name="t", prompt_template="p", **flags)))
    else:
        await add(e, AgentGoal(agent_id=rs.AGENT, title="g", **flags))
        await run_checkin(rs.AGENT)


@pytest.mark.parametrize("kind", ["workflow", "job", "trigger", "goal"])
async def test_new_automations_are_enforced_and_old_ones_go_on(paths, kind):
    script(paths, [SEND, say("{}"), SEND, say("{}")])
    await run_automation(paths, kind)
    assert done(paths) == [] and "NOT run" in str(paths.server.requests[1])
    await run_automation(paths, kind, **({"enforce_approvals": False}))
    if kind == "goal":  # one new goal is enough
        assert done(paths) == []
    else:
        assert done(paths) == ["send_note:hello"]


async def test_chat_cant_act_when_enforced(paths):
    from app.core.orchestrator import orchestrator

    script(paths, [SEND, say("I couldn't")])
    with policy.enforced_scope(), policy.origin_scope(policy.TYPED):
        out = await orchestrator.route_message(agent_id=rs.AGENT, message="send", chat_history=[])
    assert out["output"] == "I couldn't" and done(paths) == []


# ── The model's own request ──────────────────────────────────────────────────


async def request_by_model(e, **kw):
    from app.models.agent import Agent
    from app.tools.approval_tools import create_approval_tools

    async with e.db() as db:
        (await db.get(Agent, rs.AGENT)).auto_approve_below = "medium"
        await db.commit()
    tool, = create_approval_tools(rs.AGENT)
    await tool.ainvoke({"title": "t", "description": "d", "risk_level": "low", **kw})
    return (await rows(e, ApprovalRequest))[-1]


async def test_a_low_risk_request_doesnt_approve_itself(paths):
    req = await request_by_model(paths, action_payload='{"type": "run_prompt", "prompt": "send"}')
    await settled()
    assert req.status == "pending" and paths.server.requests == []


async def test_an_approved_prompt_still_asks_for_each_action(paths, monkeypatch):
    from app.core.runs import executor as module

    req = await request_by_model(
        paths, action_payload='{"type": "run_prompt", "prompt": "send", "agent_id": "other-agent"}')
    script(paths, [SEND, say("ok")])
    monkeypatch.setattr(module, "run_executor", await paths.executor())
    await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
    await settled()
    run, = await rows(paths, AgentRun)
    assert run.enforced and run.agent_id == rs.AGENT
    a = await asked(run)
    assert done(paths) == []
    await approvals.decide(a.id, rs.USER, True, a.digest, via=approvals.SESSION)
    await until(run, "succeeded")
    assert done(paths) == ["send_note:hello"]


# ── Telegram ─────────────────────────────────────────────────────────────────


def press(data, chat="42"):
    seen = []

    async def edit(text_, **_kw):
        seen.append(text_)

    async def answer():
        pass

    update = SimpleNamespace(callback_query=SimpleNamespace(data=data, answer=answer, edit_message_text=edit),
                             effective_user=SimpleNamespace(full_name="T"), effective_chat=SimpleNamespace(id=chat))
    return update, seen


async def test_telegram_rejects_but_never_approves(paths, monkeypatch):
    from app.integrations import telegram_bot as bot

    monkeypatch.setattr(bot.settings, "telegram_default_chat_id", "42")
    script(paths, [SEND, say("ok")])
    await paths.executor()
    run = await new(background=True)
    a = await asked(run)
    gate = await add(paths, ApprovalRequest(title="t", requester_agent_id=rs.AGENT))
    for data in (f"action_{a.id}_approve", f"approval_{gate}_approve"):
        update, seen = press(data)
        await bot.approval_callback_handler(update, None)
        assert "only reject" in seen[0]
    update, seen = press(f"action_{a.id}_reject", chat="666")  # someone else's chat
    await bot.approval_callback_handler(update, None)
    assert seen == []
    assert (await approvals.get(a.id, rs.USER)).status == "pending"
    assert (await rows(paths, ApprovalRequest))[0].status == "pending"
    for data in (f"action_{a.id}_reject", f"approval_{gate}_reject"):
        update, seen = press(data)
        await bot.approval_callback_handler(update, None)
        assert "Rejected" in seen[0]
    await until(run, "succeeded")
    assert done(paths) == []
    with pytest.raises(approvals.Denied):
        await approval_requests.decide(
            await add(paths, ApprovalRequest(title="t")), True, via=approvals.TELEGRAM, user_id=rs.USER)


def test_telegram_has_no_approve_button():
    from pathlib import Path

    source = (Path(__file__).parent.parent / "app/integrations/telegram_bot.py").read_text()
    assert not re.search(r"callback_data=f?\"[^\"]*_approve", source)


# ── An existing database ─────────────────────────────────────────────────────


async def test_what_existed_keeps_working_after_the_update(paths):
    """Rows from before S3 aren't enforced, new ones are, and gates approved before can't be used."""
    from app.core.db_migrations import MIGRATIONS

    ours = [sql for _, sql in MIGRATIONS[:8]]
    assert MIGRATIONS[0][0] == "agent_runs.enforced" and MIGRATIONS[7][0] == "approval_requests.retire_old_gates"
    workflow = await add(paths, Workflow(name="old", definition={}))
    await add(paths, ApprovalRequest(title="old gate", workflow_id=workflow, node_id="g", status="approved"))
    async with paths.db() as db:
        for table in ("workflows", "jobs", "agent_triggers", "agent_goals"):
            await db.execute(text(f"ALTER TABLE {table} DROP COLUMN enforce_approvals"))
        await db.execute(text("ALTER TABLE agent_runs DROP COLUMN enforced"))
        await db.execute(text("ALTER TABLE api_keys DROP COLUMN can_approve"))
        await db.execute(text("ALTER TABLE approval_requests DROP COLUMN used_at"))
        for _ in range(2):
            for sql in ours:
                await db.execute(text(sql))
        await db.commit()
    await add(paths, Workflow(name="new", definition={}))
    assert [w.enforce_approvals for w in await rows(paths, Workflow)] == [False, True]
    assert (await rows(paths, ApprovalRequest))[0].used_at is not None


assert call and func and store
