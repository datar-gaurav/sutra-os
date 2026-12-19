"""A spoken request about the Mac, from the words to the verified result.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_voice_desktop_db.py

The Mac is played by the test, with its own key as the Secure Enclave would hold it.
"""

import asyncio
import hashlib
import json

import pytest
from sqlalchemy import select, text

from app.agents import factory
from app.config import settings
from app.core import action_approvals as approvals
from app.core import action_policy as policy
from app.core import desktop
from app.core.runs.conversation import confirm
from app.models.agent_run import FINISHED
from app.models.conversation import Message
from app.models.desktop import DesktopRequest
from app.tools.desktop_tools import create_desktop_tools
from tests import runs_support as rs
from tests.test_action_approvals_db import Mac, asked  # noqa: F401
from tests.test_approval_paths_db import paths  # noqa: F401
from tests.test_desktop_act_db import opened, says
from tests.test_runs_db import call, env, http, new, say, start, until  # noqa: F401

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")
BOTH = ["desktop_dry_run", "desktop_act"]
STEP = {"action": "open_document", "app": "Preview", "path": "/Users/me/Documents/report.pdf"}
PRIVATE = {"execution_profile": "private_local", "capabilities": {"mac_apps": True, "agent_delegation": False},
           "enabled_tools": ["list_tasks", "send_note", *BOTH]}


@pytest.fixture
async def mac(paths, monkeypatch):  # noqa: F811
    """A private Voice agent with the desktop tools, and desktop requests on."""
    async with paths.db() as db:
        await db.execute(text("TRUNCATE desktop_requests"))
        await db.commit()
    monkeypatch.setattr(settings, "desktop_mode", "on")
    monkeypatch.setattr(settings, "secret_key", "k" * 40)
    real = {t.name: t for t in create_desktop_tools(rs.AGENT)}
    before = factory.get_tools_by_ids
    monkeypatch.setattr(factory, "get_tools_by_ids", lambda ids, agent_id=None: before([i for i in ids if i not in real], agent_id) + [real[i] for i in ids if i in real])
    await rs.start_agent(paths.server.url, **PRIVATE)
    yield paths


def spoken(**extra):
    return {"input_mode": "voice", "tool_allowlist": BOTH, "desktop_request": True, "desktop_home": "/Users/me", **extra}


def tools_of(env, n=-1):  # noqa: F811
    return [t["function"]["name"] for t in env.server.requests[n].get("tools", [])]


async def the_mac(answers, seen):
    """What the Powerdial app does: fetch what is waiting and answer it. ``answers`` says how, for each."""
    while True:
        got = await desktop.take(rs.USER)
        if got is None:
            await asyncio.sleep(0.05)
            continue
        message = opened(got) if got.get("version") == 2 else got
        seen.append(message)
        await desktop.answered(rs.USER, message["id"], answers(message))


def dry(message):
    return desktop.Answer.model_validate({"version": 1, "digest": message["digest"], "acted": False,
                                          "steps": [{"kind": "harmless", "way": "native"} for _ in message["steps"]]})


async def test_from_the_words_to_the_verified_result(mac):
    seen = []
    device = await Mac().register()
    mac.server.script = [[call("desktop_dry_run", {"steps": [STEP]})], [call("desktop_act", {"steps": [STEP]}, "c2")],
                         [say("Opened the report in Preview.")]]
    run = await new("open report.pdf from my documents in preview", **spoken())
    await mac.executor()
    desk = asyncio.create_task(the_mac(lambda m: dry(m) if m["mode"] == "dry_run" else says(m, "done"), seen))
    try:
        a = await asked(run)  # the act waits; the dry run has been answered
        assert set(tools_of(mac, 0)) == set(BOTH)
        assert [m["mode"] for m in seen] == ["dry_run"] and a.tool == "desktop_act" and a.touch_id
        # Nothing said aloud, no screen, no key, no session counts. Nothing was sent to the Mac.
        for via in (approvals.SESSION, approvals.SCREEN, approvals.API_KEY, approvals.TELEGRAM):
            with pytest.raises(approvals.Denied, match="Touch ID"):
                await approvals.decide(a.id, rs.USER, True, a.digest, via=via)
        await asyncio.sleep(0.4)
        assert [m["mode"] for m in seen] == ["dry_run"]
        await approvals.decide(a.id, rs.USER, True, a.digest, via=approvals.SCREEN, **device.sign(a))
        row = await until(run, *FINISHED)
    finally:
        desk.cancel()
    assert row.status == "succeeded"
    assert [m["mode"] for m in seen] == ["dry_run", "act"]
    order = seen[1]
    assert order["steps"] == [STEP] and order["profile"] == "private_local"
    said = json.loads(order["approval"]["text"])
    assert said["tool"] == "desktop_act" and said["arguments"] == {"steps": [STEP]} and said["run"] == run.id
    assert hashlib.sha256(order["approval"]["text"].encode()).hexdigest() == order["approval"]["digest"]
    # Checked afterwards: the Mac said it was done, and the model was told so.
    async with mac.db() as db:
        [asked_row] = (await db.execute(select(DesktopRequest).where(DesktopRequest.mode == "act"))).scalars()
        assert (asked_row.status, asked_row.content) == ("done", None)
    told = [m for r in mac.server.requests[-1]["messages"] for m in [r] if r["role"] == "tool"]
    assert any("open_document in Preview: done" in str(m["content"]) for m in told)
    # The model was told how to behave, in the turn and not in the saved conversation.
    first = mac.server.requests[0]["messages"][-1]["content"]
    assert "Touch ID" in first and "/Users/me" in first and "do not guess" in first
    async with mac.db() as db:
        saved = [r for (r,) in await db.execute(select(Message.content).where(Message.conversation_id == run.conversation_id, Message.role == "user"))]
    assert saved == ["open report.pdf from my documents in preview"]


async def test_a_dry_run_asks_and_does_nothing_even_when_spoken(mac):
    seen = []
    mac.server.script = [[call("desktop_dry_run", {"steps": [STEP]})], [say("It can be opened with approval.")]]
    run = await new("could you open report.pdf in preview", **spoken())
    await mac.executor()
    desk = asyncio.create_task(the_mac(lambda m: dry(m), seen))
    try:
        row = await until(run, *FINISHED)
    finally:
        desk.cancel()
    assert row.status == "succeeded" and [m["mode"] for m in seen] == ["dry_run"]
    async with mac.db() as db:
        [r] = (await db.execute(select(DesktopRequest))).scalars()
        assert (r.mode, r.status) == ("dry_run", "planned")


async def test_an_ordinary_spoken_turn_has_no_desktop_tools(mac):
    mac.server.script = [[say("Fine.")]]
    run = await new("how are you", input_mode="voice", tool_allowlist=[])
    await mac.executor()
    await until(run, *FINISHED)
    assert tools_of(mac, 0) == []
    mac.server.script = [[say("Still no.")]]
    run = await new("open report.pdf in preview", input_mode="voice", tool_allowlist=BOTH)  # named, but not marked as a request
    await until(run, *FINISHED)
    assert tools_of(mac) == [] and "Touch ID" not in mac.server.requests[-1]["messages"][-1]["content"]


async def test_an_answer_begun_while_speaking_never_has_them(mac):
    """Even a stored request that asks for tools while tentative gets none, and can't ask for approval."""
    mac.server.script = [[say("Let me see. "), call("desktop_act", {"steps": [STEP]})]]
    run = await new("open report.pdf in preview", **spoken(tentative=True))
    await mac.executor()
    await until(run, *FINISHED)
    await confirm(run.id, run.user_id)
    assert tools_of(mac, 0) == []
    assert await approvals.list_open(rs.USER, run.id) == []
    async with mac.db() as db:
        assert (await db.execute(select(DesktopRequest))).all() == []


async def test_the_api_refuses_what_could_be_misused(mac, http):  # noqa: F811
    ok = await start(http, "voice-desk-1", **spoken(message="open report.pdf in preview"))
    assert ok.status_code == 201
    for n, bad in enumerate(({"tentative": True, "tool_allowlist": None}, {"input_mode": "text"}, {"background": True},
                             {"untrusted": True}, {"tool_allowlist": ["desktop_dry_run"]}, {"desktop_home": "/etc"}), 2):
        assert (await start(http, f"voice-desk-{n}", **spoken(**bad))).status_code == 422, bad
    assert (await start(http, "voice-desk-9", message="hi", desktop_home="/Users/me")).status_code == 422
    assert (await http.client.get("/capabilities")).json()["voice_desktop"] is True


async def test_only_a_turn_that_a_person_began_can_ask_for_a_step_on_the_mac(mac):
    """What a background task, an automation or a quoted agent starts asks for nothing, inside a tool as anywhere."""
    from app.core.execution_profile import profile_scope
    from app.core.turn_run import inside_tool

    for began in (policy.AUTONOMOUS,):
        with profile_scope(True), policy.origin_scope(began), inside_tool(object()):
            with pytest.raises(desktop.Refused, match="Without somebody asking"):
                await desktop.ask(rs.USER, rs.AGENT, [STEP])
            with pytest.raises(desktop.Refused, match="Without somebody asking"):
                await desktop.act(rs.USER, rs.AGENT, [STEP], ("r", "k"))
    for began in (policy.SPOKEN, policy.TYPED):
        with profile_scope(True), policy.origin_scope(began), inside_tool(object()):
            assert await desktop.ask(rs.USER, rs.AGENT, [STEP])  # a person began it, and it is only a question
    async with mac.db() as db:
        assert len((await db.execute(select(DesktopRequest))).all()) == 2


async def test_a_model_not_marked_for_tools_still_gets_these_two_for_this_request_only(mac):
    """The local model's provider is marked as having no tool calling. With none offered it only describes calls in words."""
    from app.core.llm_registry import llm_registry

    llm_registry.register_provider("run-model", "openai_compatible", base_url=mac.server.url, supports_tool_calling=False)
    assert not llm_registry.provider_supports_tools("run-model")
    mac.server.script = [[say("Which file?")]]
    run = await new("open it in preview", **spoken())
    await mac.executor()
    await until(run, *FINISHED)
    assert set(tools_of(mac, 0)) == set(BOTH)
    mac.server.script = [[say("Fine.")]]
    run = await new("what is the time", input_mode="voice", tool_allowlist=[])
    await until(run, *FINISHED)
    assert tools_of(mac) == []
    mac.server.script = [[say("Typed.")]]
    run = await new("open it in preview", input_mode="text")  # the agent's own tools, as for any typed turn: still none from this provider
    await until(run, *FINISHED)
    assert tools_of(mac) == []
