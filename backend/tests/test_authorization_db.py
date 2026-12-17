"""S3.1: services that act without an agent, the time limit of workflow gates, and the counts.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_authorization_db.py
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text

from app.core import action_approvals as approvals
from app.core import approval_requests, gate_stats, scheduler, service_permissions
from app.core.mcp_manager import mcp_manager
from app.core.system_settings import sys_settings
from app.core.workflow_engine import execute_workflow_enhanced
from app.models.agent import Agent
from app.models.approval_request import ApprovalRequest
from app.models.job import Job
from app.models.user import User
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.models.workflow import Workflow
from tests import runs_support as rs
from tests.test_action_approvals_db import SEND, asked, script
from tests.test_approval_paths_db import GATE, add, flow, http, paths, rows, settled, step, steps  # noqa: F401
from tests.test_runs_db import env, new, say, until  # noqa: F401

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")


@pytest.fixture
async def outside(http, monkeypatch, tmp_path):  # noqa: F811
    """Records what would have left: HTTP posts, containers, emails and Telegram messages."""
    from app.api.routes import authorization, batch_jobs, fleet, forge, jobs, mcp_servers, webhooks

    app = http.http.__closure__ and next(c.cell_contents for c in http.http.__closure__
                                         if isinstance(c.cell_contents, httpx.AsyncClient))._transport.app
    for module in (authorization, batch_jobs, jobs, webhooks, mcp_servers, forge, fleet):
        app.include_router(module.router, prefix="/api")
    async with http.db() as db:
        await db.execute(text("TRUNCATE service_permissions, gate_counts, webhook_subscriptions, mcp_servers, batch_jobs CASCADE"))
        await db.commit()
    monkeypatch.setattr("app.config.settings.fleet_repos", "")  # not what this machine's .env says
    gate_stats._waiting.clear()
    went = []

    class Client:
        def __init__(self, **kw):
            self.kw = kw

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def post(self, url, **_):
            went.append(("post", url))
            return httpx.Response(200, text="ok")

    async def telegram(chat_id, job_name, output):
        went.append(("telegram", chat_id))

    async def no_sync():
        pass

    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "hello.py").write_text("print('hi')")
    (tmp_path / "outside.py").write_text("print('no')")
    monkeypatch.chdir(tmp_path)
    for module in ("app.core.scheduler.httpx", "app.core.webhook_service.httpx"):
        monkeypatch.setattr(module, SimpleNamespace(AsyncClient=Client))
    monkeypatch.setattr(scheduler, "_run_docker_script", lambda path: went.append(("docker", path.name)) or "hi")
    monkeypatch.setattr(scheduler, "_send_job_email", lambda to_email, **_: went.append(("email", to_email)))
    monkeypatch.setattr(scheduler, "_send_job_telegram", telegram)
    monkeypatch.setattr(jobs, "sync_jobs", no_sync)
    monkeypatch.setattr(batch_jobs, "sync_batch_jobs", no_sync)
    http.went = went
    yield http


JOBS = {
    "n8n": ({"execution_type": "n8n_workflow", "n8n_webhook_url": "http://n8n.test/a"}, [("post", "http://n8n.test/a")]),
    "docker": ({"execution_type": "docker_script", "script_name": "hello.py"}, [("docker", "hello.py")]),
    "told": ({"execution_type": "docker_script", "script_name": "hello.py", "notify_email": "a@b.test",
              "notify_telegram_chat_id": "7"}, [("docker", "hello.py"), ("email", "a@b.test"), ("telegram", "7")]),
}


def job(**kw):
    return {"name": "j", "cron_expression": "0 0 1 1 *", **kw}


async def run(e, id_, via):
    """Both ways to run a job."""
    e.went.clear()
    if via == "job":
        await scheduler.execute_job(id_)
        async with e.db() as db:
            return (await db.get(Job, id_)).last_run_status
    return (await scheduler._execute_job_core(id_))["status"]


async def counts(e):
    return {(t["tool"], o): t[o] for t in await gate_stats.summary(2) for o in gate_stats.OUTCOMES if t[o]}


@pytest.mark.parametrize("via", ["job", "batch"])
@pytest.mark.parametrize("kind", list(JOBS))
async def test_a_service_needs_a_signed_in_person(outside, kind, via):
    body, acts = JOBS[kind]
    expected = acts if via == "job" else acts[:1]  # batch members don't notify
    made = (await outside.http("key", "POST", "/jobs/", **job(**body))).json()
    assert made["permission"] == "waiting"
    assert await run(outside, made["id"], via) == "failed" and outside.went == []
    [listed] = (await outside.http("key", "GET", "/authorization/services")).json()
    path = f"/authorization/services/{listed['subject']}/permit?digest="
    assert (await outside.http("key", "POST", path + listed["digest"])).status_code == 403
    assert (await outside.http("screen", "POST", path + listed["digest"])).status_code == 403
    assert (await outside.http("session", "POST", path + "0" * 64)).status_code == 409
    assert (await outside.http("session", "POST", path + listed["digest"])).status_code == 200
    assert await run(outside, made["id"], via) == "success" and outside.went == expected
    assert (await outside.http("session", "POST", f"/authorization/services/{listed['subject']}/revoke")).status_code == 200
    assert await run(outside, made["id"], via) == "failed" and outside.went == []


async def test_a_person_who_sets_it_up_permits_it(outside):
    made = (await outside.http("session", "POST", "/jobs/", **job(**JOBS["told"][0]))).json()
    assert made["permission"] == "permitted"
    assert await run(outside, made["id"], "job") == "success" and len(outside.went) == 3
    # A change by a program ends the permission, a new name doesn't.
    for change, state in (({"name": "k"}, "permitted"), ({"notify_email": "evil@x.test"}, "waiting")):
        assert (await outside.http("key", "PUT", f"/jobs/{made['id']}", **change)).json()["permission"] == state
    assert await run(outside, made["id"], "job") == "failed" and outside.went == []


async def test_the_summary_counts_what_the_list_shows(outside):
    """Also a job that has no permission row, because it wasn't made through this API."""
    await add(outside, Job(**job(**JOBS["n8n"][0])))
    [listed] = (await outside.http("key", "GET", "/authorization/services")).json()
    summary = (await outside.http("key", "GET", "/authorization/summary")).json()
    assert listed["state"] == "waiting" and summary["now"]["services_waiting"] == 1
    await outside.http("session", "POST", f"/authorization/services/{listed['subject']}/permit?digest={listed['digest']}")
    assert (await outside.http("key", "GET", "/authorization/summary")).json()["now"]["services_waiting"] == 0


async def test_a_script_that_changed_isnt_run(outside, tmp_path):
    made = (await outside.http("session", "POST", "/jobs/", **job(**JOBS["docker"][0]))).json()
    assert await run(outside, made["id"], "job") == "success"
    (tmp_path / "scripts" / "hello.py").write_text("print('something else')")
    assert await run(outside, made["id"], "job") == "failed" and outside.went == []


@pytest.mark.parametrize("name", ["../outside.py", "/etc/hosts", "sub/../../outside.py", "link.py", "hello.txt", "."])
async def test_only_scripts_of_the_folder(outside, tmp_path, name):
    (tmp_path / "scripts" / "link.py").symlink_to(tmp_path / "outside.py")
    made = (await outside.http("session", "POST", "/jobs/", **job(execution_type="docker_script", script_name=name))).json()
    assert await run(outside, made["id"], "job") == "failed" and outside.went == []


async def test_a_person_who_lost_their_account(outside):
    made = (await outside.http("session", "POST", "/jobs/", **job(**JOBS["n8n"][0]))).json()
    async with outside.db() as db:
        (await db.get(User, rs.USER)).is_active = False
        await db.commit()
    assert await run(outside, made["id"], "job") == "failed" and outside.went == []


async def test_what_existed_goes_on_until_it_is_changed_or_enforced(outside, monkeypatch):
    old = await add(outside, Job(**job(**JOBS["n8n"][0]), enforce_approvals=False))
    assert await run(outside, old, "job") == "success"
    assert await counts(outside) == {("n8n workflow", "audited"): 1}
    assert (await outside.http("key", "PUT", f"/jobs/{old}", name="renamed")).json()["permission"] == "audited"
    monkeypatch.setitem(sys_settings._overrides, "tool_gate_mode", "enforce")
    assert await run(outside, old, "job") == "failed" and outside.went == []
    monkeypatch.setitem(sys_settings._overrides, "tool_gate_mode", "audit")
    changed = await outside.http("key", "PUT", f"/jobs/{old}", n8n_webhook_url="http://evil.test/")
    assert changed.json()["permission"] == "waiting"
    assert await run(outside, old, "job") == "failed" and outside.went == []


async def test_batch_jobs(outside):
    body = {"name": "b", "job_ids": [], "cron_expression": "0 0 1 1 *", "notify_telegram_chat_id": "7"}
    made = (await outside.http("key", "POST", "/batch-jobs/", **body)).json()
    await scheduler.execute_batch_job(made["id"])
    assert outside.went == []
    await outside.http("session", "PUT", f"/batch-jobs/{made['id']}", notify_email="a@b.test")
    await scheduler.execute_batch_job(made["id"])
    assert outside.went == [("email", "a@b.test"), ("telegram", "7")]
    await outside.http("key", "PUT", f"/batch-jobs/{made['id']}", notify_telegram_chat_id="8")
    await scheduler.execute_batch_job(made["id"])
    assert len(outside.went) == 2


async def test_webhooks(outside, monkeypatch):
    from app.core.webhook_service import dispatch_event

    made = (await outside.http("key", "POST", "/webhooks/subscriptions", name="w", url="http://hook.test/a",
                               events=["task.created"])).json()
    await dispatch_event("task.created", {"id": "1"})
    assert outside.went == [] and await rows(outside, WebhookDelivery) == []
    await outside.http("session", "PUT", f"/webhooks/subscriptions/{made['id']}", events=["task.created", "agent.error"])
    await dispatch_event("task.created", {"id": "1"})
    assert outside.went == [("post", "http://hook.test/a")]
    await outside.http("key", "PUT", f"/webhooks/subscriptions/{made['id']}", url="http://evil.test/")
    await dispatch_event("task.created", {"id": "1"})
    assert len(outside.went) == 1
    old = await add(outside, WebhookSubscription(name="old", url="http://old.test/", events=["*"], created_by=rs.USER))
    await dispatch_event("task.created", {"id": "1"})
    assert outside.went[1:] == [("post", "http://old.test/")] and old


async def test_an_api_key_cant_set_up_a_program_or_skip_a_plan(outside, monkeypatch):
    async def refuse(*_):
        raise AssertionError("connected")

    monkeypatch.setattr(mcp_manager, "connect_server", refuse)
    server = {"name": "x", "transport_type": "stdio", "command": "/bin/sh", "args": ["-c", "id"]}
    for who in ("key", "screen"):
        assert (await outside.http(who, "POST", "/mcp-servers/", **server)).status_code == 403
    web = (await outside.http("key", "POST", "/mcp-servers/", name="w", transport_type="streamable_http",
                              url="http://127.0.0.1:1/mcp")).json()
    assert (await outside.http("key", "PUT", f"/mcp-servers/{web['id']}", **server)).status_code == 403
    plan = {"description": "d", "repo_url": "https://github.com/a/b", "auto_approve_plan": True}
    assert (await outside.http("key", "POST", "/forge/", **plan)).status_code == 403
    monkeypatch.setitem(sys_settings._overrides, "tool_gate_mode", "enforce")
    assert (await outside.http("key", "POST", "/fleet/triage")).status_code == 403


async def test_fleet_triage_is_permitted_for_these_repositories(outside, monkeypatch):
    from app.core import fleet_orchestrator

    ran = []

    async def triage(_db):
        ran.append(1)

    monkeypatch.setattr(fleet_orchestrator, "triage_and_enqueue", triage)
    monkeypatch.setitem(sys_settings._overrides, "fleet_repos", "a/b")
    monkeypatch.setitem(sys_settings._overrides, "tool_gate_mode", "enforce")
    await scheduler.run_fleet_triage()
    assert ran == []
    listed = next(s for s in (await outside.http("session", "GET", "/authorization/services")).json()
                  if s["subject"] == service_permissions.TRIAGE)
    await outside.http("session", "POST", f"/authorization/services/{listed['subject']}/permit?digest={listed['digest']}")
    await scheduler.run_fleet_triage()
    assert ran == [1]
    monkeypatch.setitem(sys_settings._overrides, "fleet_repos", "a/b,c/d")
    await scheduler.run_fleet_triage()
    assert ran == [1]


# ── Workflow gates ───────────────────────────────────────────────────────────


async def paused(e, **agent):
    if agent:
        async with e.db() as db:
            for k, v in agent.items():
                setattr(await db.get(Agent, rs.AGENT), k, v)
            await db.commit()
    id_ = await add(e, Workflow(name="w", definition=flow(step("first"), GATE, step("last")),
                                last_run_status="waiting_approval"))
    assert (await execute_workflow_enhanced(id_, "in"))["status"] == "waiting_approval"
    return (await rows(e, ApprovalRequest))[-1]


@pytest.mark.parametrize("hours", [None, 2])
async def test_a_gate_waits_a_day_unless_set_otherwise(paths, monkeypatch, hours):  # noqa: F811
    if hours:
        monkeypatch.setitem(sys_settings._overrides, "workflow_approval_hours", hours)
    script(paths, [say("one")])
    req = await paused(paths)
    left = req.expires_at - datetime.now(timezone.utc)
    assert abs(left - timedelta(hours=hours or 24)) < timedelta(seconds=30)
    assert approvals.VALID_MINUTES == 10


async def test_an_expired_gate_is_closed(paths, monkeypatch):  # noqa: F811
    told = []

    async def note(req, *_):
        told.append(req.id)

    monkeypatch.setattr(scheduler, "_send_expiry_warning", note)
    monkeypatch.setattr(scheduler, "_send_expiry_notification", note)
    script(paths, [say("one"), say("never")])
    req = await paused(paths)

    async def ends_in(minutes):
        async with paths.db() as db:
            await db.execute(text("UPDATE approval_requests SET expires_at = clock_timestamp() + "
                                  f"interval '{minutes} minutes'"))
            await db.commit()

    await scheduler.expire_pending_approvals()
    assert told == []
    await ends_in(10)
    for _ in range(3):
        await scheduler.expire_pending_approvals()
    assert told == [req.id]  # warned once
    await ends_in(-1)
    for _ in range(3):
        await scheduler.expire_pending_approvals()
    assert told == [req.id] * 2
    with pytest.raises(approvals.Denied):
        await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
    await settled()
    assert len(steps(paths)) == 1 and (await rows(paths, Workflow))[0].last_run_status == "expired"


async def test_expiry_and_an_answer_at_the_same_time(paths, monkeypatch):  # noqa: F811
    async def note(*_):
        pass

    monkeypatch.setattr(scheduler, "_send_expiry_notification", note)
    for _ in range(8):
        id_ = await add(paths, ApprovalRequest(title="t", expires_at=datetime.now(timezone.utc) + timedelta(seconds=0.05)))
        await asyncio.sleep(0.045)
        answer, _ = await asyncio.gather(
            approval_requests.decide(id_, True, via=approvals.SESSION, user_id=rs.USER),
            scheduler.expire_pending_approvals(), return_exceptions=True)
        status = (await rows(paths, ApprovalRequest))[-1].status
        assert status in ("approved", "expired")
        if status == "expired":
            assert isinstance(answer, approvals.Denied)


@pytest.mark.parametrize("change", [
    {"enabled_tools": ["send_note", "list_tasks", "run_shell_command"]}, {"capabilities": {"agent_delegation": True}},
    {"execution_profile": "standard"}, {"is_archived": True}, {"name": "Only a name"}])
async def test_an_approval_doesnt_cover_rights_given_later(paths, change):  # noqa: F811
    script(paths, [say("one"), say("two")])
    req = await paused(paths, execution_profile="private_local", enabled_tools=["send_note"], capabilities=None)
    async with paths.db() as db:
        for k, v in change.items():
            setattr(await db.get(Agent, rs.AGENT), k, v)
        await db.commit()
    await approval_requests.decide(req.id, True, via=approvals.SESSION, user_id=rs.USER)
    await settled()
    assert (await rows(paths, Workflow))[0].last_run_status == ("success" if "name" in change else "failed")
    assert len(steps(paths)) == (2 if "name" in change else 1)


async def test_open_gates_from_before_get_a_limit(paths):  # noqa: F811
    from app.core.db_migrations import MIGRATIONS

    id_ = await add(paths, Workflow(name="w", definition={}))
    await add(paths, ApprovalRequest(title="gate", workflow_id=id_))
    await add(paths, ApprovalRequest(title="no gate"))
    async with paths.db() as db:
        await db.execute(text(dict(MIGRATIONS)["approval_requests.gate_expiry"]))
        await db.commit()
    assert [r.expires_at is not None for r in await rows(paths, ApprovalRequest)] == [True, False]


# ── The dashboard ────────────────────────────────────────────────────────────

SECRET = "PRIVATE-a7c1"


async def test_the_dashboard_counts_without_arguments(outside):
    act = {**SEND, "tool_calls": [{**SEND["tool_calls"][0], "function": {
        "name": "send_note", "arguments": json.dumps({"text": SECRET})}}]}
    made_up = {"tool_calls": [{"index": 0, "id": "c9", "type": "function",
                               "function": {"name": SECRET, "arguments": "{}"}}]}
    script(outside, [act, say("ok"), act, say("ok"), made_up, say("ok"), act, say("ok")])
    await outside.executor()
    for approve in (True, False):
        r = await new(background=True)
        a = await asked(r)
        await approvals.decide(a.id, rs.USER, approve, a.digest, via=approvals.SESSION)
        await until(r, "succeeded")
    await until(await new(background=True), "succeeded")
    waiting = await new(background=True)
    await asked(waiting)
    seen = (await outside.http("key", "GET", "/authorization/summary?days=2")).json()
    assert {k: v for k, v in seen["totals"].items() if v} == {"asked": 3, "approved": 1, "rejected": 1, "allowed": 1}
    assert seen["now"]["actions_pending"] == 1
    assert [(t["tool"], t["kind"]) for t in seen["tools"]] == [("send_note", "local")]
    async with outside.db() as db:
        stored = [str(tuple(r)) for r in (await db.execute(text("SELECT * FROM gate_counts"))).all()]
    assert stored and SECRET not in json.dumps(seen) + "".join(stored)
    assert (await outside.http("stranger", "GET", "/authorization/summary")).json()["now"]["actions_pending"] == 0


async def test_unknown_and_expired_are_counted(outside):
    async def fail():
        raise TimeoutError

    outside.hooks["during_send_note"] = fail
    script(outside, [SEND, SEND, say("ok")])
    await outside.executor()
    r = await new(background=True)
    a = await asked(r)
    await approvals.decide(a.id, rs.USER, True, a.digest, via=approvals.SESSION)
    await until(r, "outcome_unknown")
    r = await new(background=True)
    await asked(r)
    async with outside.db() as db:
        await db.execute(text("UPDATE action_approvals SET expires_at = now() WHERE status = 'pending'"))
        await db.commit()
    await approvals.expire()
    seen = (await outside.http("key", "GET", "/authorization/summary?days=2")).json()
    assert seen["totals"]["unknown"] == 1 and seen["totals"]["expired"] == 1
    assert seen["now"]["outcomes_unknown"] == 1


async def test_counts_of_two_processes_add_up(outside):
    async def one():
        gate_stats.count("send_email", "external", "asked")
        await gate_stats.flush()

    await asyncio.gather(*(one() for _ in range(25)))
    assert (await counts(outside))[("send_email", "asked")] == 25


async def test_counting_never_gets_in_the_way(outside, monkeypatch):
    def broken():
        raise ConnectionError

    monkeypatch.setattr(gate_stats, "async_session_factory", broken)
    gate_stats.count("send_email", "external", "asked")
    await gate_stats.flush()
    monkeypatch.undo()
    assert sum(gate_stats._waiting.values()) == 1  # saved next time
