"""S8.1: a dry run describes and changes nothing, and nothing from the request or the screen gets out.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_desktop_db.py
"""

import asyncio
import json
import pathlib

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import select, text

from app.config import settings
from app.core import action_policy, automations, desktop
from app.core.execution_profile import profile_scope
from app.core.security import create_access_token
from app.models.desktop import DesktopRequest
from tests import runs_support as rs
from tests.test_approval_paths_db import paths  # noqa: F401
from tests.test_runs_db import env  # noqa: F401

SECRET = "Divorce papers 4711"
TYPE = {"action": "type_text", "app": "TextEdit", "window": SECRET, "control": "Text", "text": SECRET}
LOOK = {"action": "look_at_window", "app": "TextEdit"}
needs_db = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")


@pytest.fixture
async def desk(paths, monkeypatch):  # noqa: F811
    async with paths.db() as db:
        await db.execute(text("TRUNCATE desktop_requests"))
        await db.commit()
    monkeypatch.setattr(settings, "desktop_mode", "dry_run")
    yield paths


async def ask(steps, user=rs.USER, origin=action_policy.TYPED):
    with profile_scope(True), action_policy.origin_scope(origin):
        return await desktop.ask(user, rs.AGENT, steps)


def says(taken, *kinds, reason=None, way="native", **other):
    return desktop.Answer.model_validate({"version": 1, "digest": taken["digest"], "acted": False,
                                          "steps": [{"kind": k, "way": way, "reason": reason} for k in kinds]} | other)


async def row(e, request_id):
    async with e.db() as db:
        return await db.get(DesktopRequest, request_id)


@pytest.mark.parametrize("bad", [
    [], "x", [LOOK] * 6, [LOOK, LOOK | {"app": "Finder"}], [LOOK | {"app": "Terminal"}], [LOOK | {"action": "run_script"}],
    [LOOK | {"action": "run_shortcut"}], [LOOK | {"x": 10, "y": 20}], [LOOK | {"url": "https://a.b"}], [LOOK | {"path": "/tmp/a"}],
    [{"action": "open_document", "app": "Preview"}], [{"action": "open_document", "app": "Preview", "path": "a.pdf"}],
    [{"action": "open_document", "app": "Preview", "path": "/Users/me/../other/a.pdf"}],
    [{"action": "show_in_finder", "app": "Notes", "path": "/a"}], [TYPE | {"text": "x" * 4001}], [TYPE | {"window": "a\nb"}],
    [TYPE | {"control": "  "}], [{**TYPE, "text": None}], [{**TYPE, "text": 5}],
])
def test_what_is_not_in_the_list_is_refused_without_quoting_it(bad):
    with pytest.raises(desktop.Refused) as e:
        desktop.check(bad)
    assert SECRET not in str(e.value)


def test_steps_have_one_kind_the_strictest():
    assert desktop.check([LOOK])[1] == "look"
    assert desktop.check([LOOK, {"action": "bring_forward", "app": "TextEdit"}])[1] == "harmless"
    assert desktop.check([LOOK, TYPE, LOOK])[1] == "change"


def test_it_acts_only_in_one_mode(monkeypatch):
    for mode, on, acts in (("off", False, False), ("on", True, True), ("live", False, False), ("", False, False), ("dry_run", True, False)):
        monkeypatch.setattr(settings, "desktop_mode", mode)
        assert (desktop.enabled(), desktop.acts()) == (on, acts)
    for change in ({"version": 2}, {"done": "yes"}):
        with pytest.raises(ValidationError):
            says({"digest": "a" * 64}, "look", **change)
    assert settings.__class__.model_fields["desktop_mode"].default == "off"


def test_the_tool_needs_its_own_capability():
    from app.core.execution_profile import capability_granted

    private = {"execution_profile": "private_local"}
    assert not capability_granted(private, "mac_apps")
    assert not capability_granted(private | {"capabilities": {"desktop_control": True}}, "mac_apps")
    assert capability_granted(private | {"capabilities": {"mac_apps": True}}, "mac_apps")
    assert action_policy.classify("desktop_dry_run") == action_policy.CONTAINED


def test_nothing_here_can_act():
    code = "".join(pathlib.Path(desktop.__file__).parents[2].joinpath("app", p).read_text()
                   for p in ("core/desktop.py", "tools/desktop_tools.py", "api/routes/desktop.py"))
    for word in ("subprocess", "osascript", "create_subprocess", "httpx", "requests.", "os.system", "shortcuts"):
        assert word not in code


@needs_db
async def test_a_request_is_handed_out_once_and_its_contents_go(desk):
    rid = await ask([LOOK, TYPE])
    assert SECRET not in str({c.name: getattr(await row(desk, rid), c.name) for c in DesktopRequest.__table__.columns})
    assert await desktop.take("someone-else") is None
    both = await asyncio.gather(desktop.take(rs.USER), desktop.take(rs.USER))
    taken = next(t for t in both if t)
    assert [t for t in both if t] == [taken] and taken["steps"] == [LOOK, TYPE] and taken["mode"] == "dry_run"
    assert not await desktop.answered("someone-else", rid, says(taken, "look", "change"))
    assert not await desktop.answered(rs.USER, rid, says(taken | {"digest": "0" * 64}, "look", "change"))
    assert not await desktop.answered(rs.USER, rid, says(taken, "look"))  # an answer for another number of steps
    assert await desktop.answered(rs.USER, rid, says(taken, "look", "change", way="accessibility"))
    assert not await desktop.answered(rs.USER, rid, says(taken, "look", "look"))  # once
    done = await row(desk, rid)
    assert (done.status, done.kind, done.way, done.content) == ("planned", "change", "accessibility", None)
    told = await desktop.wait(rid)
    assert "Nothing was done" in told and "approval of exactly this" in told and SECRET not in told


@needs_db
async def test_the_mac_can_only_make_it_stricter(desk):
    for steps, answers, kind in [([TYPE], ["look"], "change"), ([LOOK], ["refused"], "refused"), ([TYPE], ["external"], "external"),
                                 ([TYPE, TYPE], ["change", "external"], "refused"), ([LOOK, LOOK], ["look", "destructive"], "refused")]:
        rid = await ask(steps)
        taken = await desktop.take(rs.USER)
        assert await desktop.answered(rs.USER, rid, says(taken, *answers))
        assert (await row(desk, rid)).kind == kind


@needs_db
async def test_a_reason_is_one_of_ours_or_none(desk):
    rid = await ask([TYPE])
    taken = await desktop.take(rs.USER)
    assert await desktop.answered(rs.USER, rid, says(taken, "refused", reason=SECRET))
    assert SECRET not in await desktop.wait(rid) and (await row(desk, rid)).reason is None


@needs_db
async def test_late_stopped_and_too_many(desk):
    rid = await ask([LOOK])
    taken = await desktop.take(rs.USER)
    async with desk.db() as db:
        await db.execute(text("UPDATE desktop_requests SET expires_at = clock_timestamp()"))
        await db.commit()
    assert not await desktop.answered(rs.USER, rid, says(taken, "look"))  # the Mac slept in between
    await desktop.forget_desktop()
    assert (await row(desk, rid)).status == "expired" and "didn't answer" in await desktop.wait(rid)

    results = await asyncio.gather(*(ask([LOOK]) for _ in range(8)), return_exceptions=True)
    open_ = [r for r in results if isinstance(r, str)]
    assert len(open_) == desktop.MOST_OPEN and all(isinstance(r, desktop.Refused) for r in results if r not in open_)
    taken = await desktop.take(rs.USER)
    assert await desktop.stop(rs.USER) == desktop.MOST_OPEN
    assert await desktop.take(rs.USER) is None and not await desktop.answered(rs.USER, taken["id"], says(taken, "look"))
    assert "stopped" in await desktop.wait(taken["id"])


@needs_db
async def test_records_go_after_ninety_days(desk):
    old, new = await ask([LOOK]), await ask([LOOK])
    async with desk.db() as db:
        await db.execute(text("UPDATE desktop_requests SET created_at = now() - interval '91 days' WHERE id = :i"), {"i": old})
        await db.commit()
    await desktop.forget_desktop()
    assert await row(desk, old) is None and await row(desk, new) is not None


@needs_db
async def test_only_private_and_only_when_on(desk, monkeypatch):
    with profile_scope(False), pytest.raises(desktop.Refused):
        await desktop.ask(rs.USER, rs.AGENT, [LOOK])
    from app.tools.desktop_tools import create_desktop_tools

    tool = create_desktop_tools(rs.AGENT)[0]
    assert "durable run" in await tool.ainvoke({"steps": [LOOK]})
    token = automations.acting_for.set(rs.USER)
    try:
        with profile_scope(True):
            assert "At most 5" in await tool.ainvoke({"steps": [LOOK] * 6})
            monkeypatch.setattr(settings, "desktop_mode", "live")
            assert "turned off" in await tool.ainvoke({"steps": [LOOK]})
    finally:
        automations.acting_for.reset(token)
    assert await desktop.take(rs.USER) is None
    async with desk.db() as db:
        assert (await db.execute(select(DesktopRequest))).first() is None


@needs_db
async def test_an_automation_can_only_look(desk):
    assert await ask([LOOK], origin=action_policy.AUTONOMOUS)
    for step in (TYPE, {"action": "bring_forward", "app": "TextEdit"}):
        with pytest.raises(desktop.Refused):
            await ask([LOOK, step], origin=action_policy.AUTONOMOUS)


@needs_db
async def test_the_routes(desk, monkeypatch):
    from app.api.routes.desktop import router

    app = FastAPI()
    app.include_router(router, prefix="/api")
    monkeypatch.setattr(settings, "secret_key", "s" * 40)
    token = create_access_token(rs.USER, "u@example.test", "user")
    head = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/api/desktop/take")).status_code in (401, 403)
        assert (await c.post("/api/desktop/take", headers=head)).status_code == 204
        rid = await ask([TYPE])
        taken = (await c.post("/api/desktop/take", headers=head)).json()
        body = {"version": 1, "digest": taken["digest"], "acted": True, "steps": [{"kind": "change", "way": "native"}]}
        assert (await c.post(f"/api/desktop/{rid}/answer", headers=head, json=body)).status_code == 409  # a dry run did nothing
        assert (await c.post(f"/api/desktop/{rid}/answer", headers=head, json=body | {"acted": False})).status_code == 204
        assert (await c.post(f"/api/desktop/{rid}/answer", headers=head, json=body | {"acted": False})).status_code == 409
        assert (await c.get("/api/desktop/key", headers=head)).status_code == 404  # only with DESKTOP_MODE=on
        listed = await c.get("/api/desktop/", headers=head)
        assert listed.json()[0]["status"] == "planned" and SECRET not in json.dumps(listed.json())
        monkeypatch.setattr(settings, "desktop_mode", "off")
        assert (await c.post("/api/desktop/take", headers=head)).status_code == 404
