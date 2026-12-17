"""S5.1: the list for an inbox in another app: what is in it, what never is, and when it counts as changed.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_activity_db.py
"""

import os
from datetime import datetime, timedelta, timezone

import bcrypt
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text, update

from app.config import settings
from app.core import action_approvals as approvals
from app.core import activity, approval_requests, automations, scheduler, vault
from app.core.security import create_access_token
from app.models.api_key import ApiKey
from app.models.automation import AutomationRun
from app.models.conversation import Conversation, Message
from app.models.review import Review
from app.models.user import User, UserRole
from tests import runs_support as rs
from tests.test_approval_paths_db import add, paths  # noqa: F401
from tests.test_automations_db import GATE, auto, ended, gate_of, make_job, question, script, step, workflow, yes  # noqa: F401
from tests.test_runs_db import call, env, say  # noqa: F401

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")
SECRET = "the-private-words"


@pytest.fixture
async def web(auto, monkeypatch):  # noqa: F811
    from app.api.routes import activity as route
    from app.db.session import get_db

    async with auto.db() as db:
        for table in ("reviews", "conversation_links"):  # not TRUNCATE: the executors are running
            await db.execute(text(f"DELETE FROM {table}"))
        await db.commit()
    monkeypatch.setattr("app.core.security.settings.secret_key", "x" * 40)
    monkeypatch.setattr(settings, "activity_api_enabled", True)
    app = FastAPI()
    app.include_router(route.router)

    async def db():
        async with auto.db() as s:
            yield s

    app.dependency_overrides[get_db] = db
    raw = "sk-sutra_powerdi" + os.urandom(8).hex()
    await add(auto, ApiKey(user_id=rs.USER, name="powerdial", key_prefix=raw[:16],
                           key_hash=bcrypt.hashpw(raw.encode(), bcrypt.gensalt(4)).decode()))
    keys = {"person": create_access_token(rs.USER, "u@example.test", "user"), "app": raw,
            "stranger": create_access_token("user-2", "v@example.test", "user")}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        async def send(method, path, who="app", tag=None):
            return await client.request(method, path, headers={
                "Authorization": f"Bearer {keys[who]}", **({"If-None-Match": tag} if tag else {})})
        auto.send = send
        yield auto


async def listed(e, who="app"):
    return {i["id"]: i for i in (await e.send("GET", "/activity/", who)).json()["items"]}


async def run(e, status="succeeded", *, ago=0, **kw):
    at = datetime.now(timezone.utc) - timedelta(days=ago)
    row = {"kind": "job", "source_id": "j", "name": "Morning report", "user_id": rs.USER, "status": status,
           "idempotency_key": os.urandom(6).hex(), "created_at": at, "waiting_on": []} | kw
    if status in automations.FINISHED:
        row["finished_at"] = at
    return await add(e, AutomationRun(**row))


async def conversation(e, agent=rs.AGENT):
    c = await add(e, Conversation(agent_id=agent, title=f"{SECRET} title", source="ui"))
    await add(e, Message(conversation_id=c, role="user", content=f"{SECRET} question"))
    await add(e, Message(conversation_id=c, role="assistant", content="An answer"))
    return c


async def test_off_by_default(web, monkeypatch):
    assert type(settings).model_fields["activity_api_enabled"].default is False
    monkeypatch.setattr(settings, "activity_api_enabled", False)
    assert (await web.send("GET", "/activity/")).status_code == 404


async def test_an_automation_from_its_question_to_its_end(web):
    script(web, [call("send_note", {"text": SECRET}), say(f"{SECRET} done")])
    await scheduler.execute_job(await add(web, make_job(name="Send the note", prompt_text=SECRET)))
    asked = await question(web)
    [item] = (await listed(web)).values()
    assert (item["state"], item["group"], item["title"]) == ("waiting_approval", "needs_you", "Send the note")
    assert datetime.fromisoformat(item["expires_at"]) == asked.expires_at
    await yes(asked)
    await ended(web)
    response = await web.send("GET", "/activity/")
    [item] = response.json()["items"]
    assert (item["state"], item["group"], item["expires_at"]) == ("succeeded", "done", None)
    assert SECRET not in response.text


async def test_a_workflow_at_a_gate_needs_you_until_it_is_answered(web):
    await scheduler.execute_workflow(await workflow(web, GATE, step("b")))
    req = await gate_of(web)
    [item] = (await listed(web)).values()
    assert (item["state"], item["group"], item["title"]) == ("waiting_gate", "needs_you", "w") and item["expires_at"]
    await approval_requests.decide(req.id, False, via=approvals.SESSION, user_id=rs.USER)
    [item] = (await listed(web)).values()
    assert (item["state"], item["group"]) == ("cancelled", "done")


async def test_states_are_sorted_into_the_three_groups(web):
    ids = {s: await run(web, s) for s in ("queued", "running", "succeeded", "failed", "cancelled", "outcome_unknown")}
    seen = await listed(web)
    groups = {s: seen[f"automation:{id_}"]["group"] for s, id_ in ids.items()}
    assert groups == {"queued": "running", "running": "running", "succeeded": "done", "failed": "done", "cancelled": "done",
                      "outcome_unknown": "needs_you"}


async def test_finished_ones_stay_thirty_days_and_open_ones_always(web):
    recent, old, open_ = await run(web, ago=29), await run(web, ago=31), await run(web, "queued", ago=90)
    seen = await listed(web)
    assert f"automation:{recent}" in seen and f"automation:{open_}" in seen and f"automation:{old}" not in seen


async def test_many_finished_ones_dont_push_out_an_open_one(web, monkeypatch):
    monkeypatch.setattr(activity, "MOST_FINISHED", 3)
    open_ = await run(web, "queued", ago=20)
    for _ in range(6):
        await run(web)
    seen = await listed(web)
    assert f"automation:{open_}" in seen and len(seen) == 4


async def test_errors_and_results_are_only_in_the_detail(web):
    id_ = await run(web, "failed", private=True, error=f"{SECRET} went wrong")
    response = await web.send("GET", "/activity/")
    assert SECRET not in response.text and response.json()["items"][0]["private"] is True
    assert SECRET in (await web.send("GET", f"/activity/automation:{id_}")).text


async def test_a_review_shows_its_result_and_keeps_its_report_for_admins(web):
    id_ = await run(web, kind="review", name="Review of powerdial aaaaaaaa", private=True)
    await add(web, Review(user_id=rs.USER, automation_id=id_, repo="powerdial", sha="a" * 40, status="tested", result="failed",
                          report=vault.seal(f'"{SECRET}"'.encode()).decode()))
    response = await web.send("GET", "/activity/")
    [item] = response.json()["items"]
    assert (item["id"], item["kind"], item["result"]) == (f"review:{id_}", "review", "failed") and SECRET not in response.text
    for role, allowed in ((UserRole.owner, True), (UserRole.viewer, False)):
        async with web.db() as db:
            await db.execute(update(User).values(role=role))
            await db.commit()
        assert (SECRET in (await web.send("GET", f"/activity/review:{id_}")).text) is allowed
    assert (await web.send("GET", f"/activity/automation:{id_}")).status_code == 404, "its kind is part of its name"


async def test_a_conversation_appears_only_once_a_person_links_it(web):
    c = await conversation(web)
    assert await listed(web) == {}
    assert (await web.send("GET", f"/activity/conversation:{c}")).status_code == 404, "its text neither"
    assert (await web.send("PUT", f"/activity/links/{c}")).status_code == 403, "an app can't choose it"
    assert (await web.send("PUT", f"/activity/links/{c}", "person")).status_code == 204
    response = await web.send("GET", "/activity/")
    [item] = response.json()["items"]
    assert item["id"] == f"conversation:{c}" and item["messages"] == 2 and SECRET not in response.text
    detail = (await web.send("GET", f"/activity/conversation:{c}")).json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"] and detail["agent_id"] == rs.AGENT
    assert (await web.send("DELETE", f"/activity/links/{c}")).status_code == 204
    assert await listed(web) == {}


async def test_nobody_sees_what_belongs_to_another(web):
    id_, c = await run(web), await conversation(web)
    await web.send("PUT", f"/activity/links/{c}", "person")
    assert len(await listed(web)) == 2 and await listed(web, "stranger") == {}
    for item in (f"automation:{id_}", f"conversation:{c}"):
        assert (await web.send("GET", f"/activity/{item}", "stranger")).status_code == 404
    assert (await web.send("PUT", f"/activity/links/{c}", "stranger")).status_code == 404
    await web.send("DELETE", f"/activity/links/{c}", "stranger")
    assert len(await listed(web)) == 2


async def test_an_unchanged_list_is_an_empty_answer(web):
    id_, c = await run(web, "queued"), await conversation(web)
    await web.send("PUT", f"/activity/links/{c}", "person")
    tag = (await web.send("GET", "/activity/")).headers["etag"]
    for _ in range(3):
        again = await web.send("GET", "/activity/", tag=tag)
        assert (again.status_code, again.content, again.headers["etag"]) == (304, b"", tag)
    await add(web, Message(conversation_id=c, role="user", content="More"))
    changed = await web.send("GET", "/activity/", tag=tag)
    assert changed.status_code == 200
    async with web.db() as db:
        await db.execute(update(AutomationRun).where(AutomationRun.id == id_).values(status="running"))
        await db.commit()
    assert (await web.send("GET", "/activity/", tag=changed.headers["etag"])).status_code == 200


async def test_it_only_reads(web):
    await run(web, "queued")
    async with web.db() as db:
        before = (await db.execute(text("select xmin::text, * from automation_runs"))).all()
        await activity.items(db, rs.USER)
        assert not db.new and not db.dirty
        assert (await db.execute(text("select xmin::text, * from automation_runs"))).all() == before
