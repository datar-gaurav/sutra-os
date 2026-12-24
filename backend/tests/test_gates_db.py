"""S5.8 and S5.9: a workflow's step and an unknown outcome, answered in another app.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_gates_db.py
"""

import os
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, text, update

from app.core import action_approvals as approvals
from app.core import approval_requests, gates, scheduler
from app.core.proactive import sources
from app.models.approval_request import ApprovalRequest
from app.models.audit import AuditLog
from app.models.automation import AutomationRun
from tests import runs_support as rs
from tests.test_action_approvals_db import Mac, script
from tests.test_approval_paths_db import GATE, add, paths, rows, step  # noqa: F401
from tests.test_automations_db import auto, ended, gate_of, make_job, web, workflow  # noqa: F401
from tests.test_runs_db import env, say  # noqa: F401

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")
DISCUSSION = ("d", "discussion", {"participant_names": "x"})
SCREEN = approvals.SCREEN


async def waiting(e, *more, job=False):
    script(e, [say("one"), say("two")])
    id_ = await workflow(e, step("a"), GATE, *(more or [step("b")]))
    await (scheduler.execute_job(await add(e, make_job(execution_type="workflow", target_id=id_))) if job
           else scheduler.execute_workflow(id_, "begin"))
    await gate_of(e)
    [gate] = await gates.list_open(rs.USER)
    return gate


async def decide(gate, yes=True, user=rs.USER, via=SCREEN, **kw):
    return await gates.decide(gate.id, user, yes, kw.pop("digest", gate.digest), via=via, **kw)


async def test_it_shows_what_is_approved_and_goes_on_once(web):
    gate = await waiting(web)
    assert not gate.touch_id and gate.arguments["input"] == "one"
    assert "one" in str(gate.arguments["results_so_far"])
    [shown] = (await web.send("GET", "/action-approvals/?steps=true")).json()
    assert shown["gate"] and shown["digest"] == gate.digest and shown["automation"]["id"] == gate.automation["id"]
    assert (await web.send("GET", "/action-approvals/")).json() == []  # others aren't surprised by it
    assert (await web.send("GET", "/action-approvals/?steps=true", user="user-2")).json() == []
    done = await web.send("POST", f"/action-approvals/{gate.id}/decide", approve=True, digest=gate.digest)
    assert done.json()["status"] == "approved"
    again = await web.send("POST", f"/action-approvals/{gate.id}/decide", approve=True, digest=gate.digest)
    assert again.status_code == 409
    assert (await ended(web)).status == "succeeded" and len(web.server.requests) == 2


async def test_only_what_was_shown_by_whom_it_was_shown_to(web):
    gate = await waiting(web)
    for wrong, code in [({"digest": "0" * 64}, 409), ({"digest": None}, 422), ({"user": "user-2"}, 404),
                        ({"via": approvals.API_KEY}, 403), ({"via": approvals.TELEGRAM}, 403)]:
        with pytest.raises(approvals.Denied) as e:
            await decide(gate, **wrong)
        assert e.value.status == code, wrong
    with pytest.raises(approvals.Denied, match="which step"):  # the old way shows nothing exact
        await approval_requests.decide(gate.id, True, via=SCREEN, user_id=rs.USER)
    async with web.db() as db:  # changed after it was shown
        await db.execute(update(ApprovalRequest).values(description="something else"))
        await db.commit()
    with pytest.raises(approvals.Denied, match="isn't the one"):
        await decide(gate)
    assert len(web.server.requests) == 1
    [gate] = await gates.list_open(rs.USER)
    async with web.db() as db:
        await db.execute(text("UPDATE workflows SET definition = jsonb_set(definition::jsonb, '{extra}', '1')"))
        await db.commit()
    with pytest.raises(approvals.Denied, match="isn't the one"):
        await decide(gate)


@pytest.mark.parametrize("case", ["job", "discussion", "unknown step"])
async def test_touch_id_if_something_could_follow_unasked(web, case):
    more = {"job": [], "discussion": [DISCUSSION], "unknown step": [("n", "new", {})]}[case]
    gate = await waiting(web, *more, job=case == "job")
    assert gate.touch_id
    for via in (SCREEN, approvals.SESSION):
        with pytest.raises(approvals.Denied, match="Touch ID"):
            await decide(gate, via=via)
    mac, stranger = await Mac().register(), await Mac().register(user="user-2")
    with pytest.raises(approvals.Denied, match="isn't confirmed"):
        await decide(gate, **stranger.sign(gate))
    signed = mac.sign(gate)
    with pytest.raises(approvals.Denied, match="isn't the one"):
        await decide(gate, digest="1" * 64, **signed)
    await decide(gate, via=approvals.API_KEY, **signed)
    with pytest.raises(approvals.Denied):
        await decide(gate, **signed)
    [entry] = [a for a in await rows(web, AuditLog) if a.resource_id == gate.id]
    assert '"device"' in entry.details


async def test_no_ends_it_and_needs_nothing(web):
    gate = await waiting(web)
    await decide(gate, False, via=approvals.API_KEY, digest=None)
    assert (await ended(web)).status == "cancelled" and len(web.server.requests) == 1


async def test_too_late(web):
    gate = await waiting(web)
    async with web.db() as db:
        await db.execute(update(ApprovalRequest).values(expires_at=func.now()))
        await db.commit()
    assert await gates.list_open(rs.USER) == []
    with pytest.raises(approvals.Denied) as e:
        await decide(gate, digest=None, yes=False)
    assert e.value.status == 410


async def test_secrets_are_hidden_and_long_results_say_so(web):
    gate = await waiting(web)
    async with web.db() as db:
        req = await db.get(ApprovalRequest, gate.id)
        req.context = req.context | {"results_so_far": {"a": "x" * 30_000, "password": "hunter2hunter2"}}
        await db.commit()
    [now] = await gates.list_open(rs.USER)
    assert "more characters" in now.arguments["results_so_far"]["a"]
    assert now.hidden and "hunter2" not in str(now.shown()) and now.digest != gate.digest


async def test_one_that_was_cut_off_is_settled_and_never_repeated(web):
    row = await add(web, AutomationRun(
        kind="job", source_id="j", name="Evening mail", user_id=rs.USER, status="outcome_unknown", waiting_on=[],
        idempotency_key=os.urandom(6).hex(), error="It was interrupted during 'email'.", finished_at=datetime.now(timezone.utc)))
    id_ = row if isinstance(row, str) else row.id
    [shown] = (await web.send("GET", "/automations/unknown")).json()
    [effect] = shown["unknown"]
    assert shown["id"] == id_ and "email" in effect["note"]
    assert (await web.send("GET", "/automations/unknown", user="user-2")).json() == []
    path = f"/automations/{id_}/effects/{effect['id']}/settle"
    assert (await web.send("POST", path, user="user-2", outcome="applied")).status_code == 404
    assert (await web.send("POST", path, outcome="maybe")).status_code == 422
    assert (await web.send("POST", path, outcome="not_applied")).json() == {"continues": False}
    [after] = await rows(web, AutomationRun)
    assert (after.status, after.settled) == ("outcome_unknown", "not_applied")
    assert (await web.send("GET", "/automations/unknown")).json() == [] and web.server.requests == []
    assert [a.action for a in await rows(web, AuditLog) if a.resource_id == id_].count("automation.settled") == 1
    async with web.db() as db:
        await sources.from_sutra(db, rs.USER, datetime.now(timezone.utc))
        await db.commit()
        assert (await db.execute(text("SELECT count(*) FROM signals WHERE kind = 'outcome_unknown' AND ended_at IS NULL"))).scalar() == 0
