"""S5.5: a conversation that holds another agent's text can't act without approval, and nothing is remembered from it.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_untrusted_text_db.py
"""

import pytest

from app.api.routes.chat import _turn_options
from app.api.routes.runs import RunRequest, capabilities
from app.api.schemas import ChatRequest
from app.core import action_policy as policy
from app.core.memory_extraction import after_turn
from app.core.system_settings import sys_settings
from app.models.agent import Agent
from app.models.conversation import Conversation
from tests import runs_support as rs
from tests.test_action_approvals_db import SEND, asked, done, gate, script, yes  # noqa: F401
from tests.test_runs_db import env, new, say, until  # noqa: F401

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")


@pytest.fixture
async def audit(gate, monkeypatch):  # noqa: F811
    monkeypatch.setitem(sys_settings._overrides, "tool_gate_mode", "audit")
    await gate.executor()
    return gate


async def test_it_needs_approval_in_audit_mode_also_in_later_turns(audit):
    script(audit, [SEND, say("ok"), say("fine"), SEND, say("ok"), SEND, say("ok")])
    run = await new(untrusted=True)
    await yes(await asked(run))
    run = await until(run, "succeeded")
    assert run.enforced and len(done(audit)) == 1
    later = await until(await new("thanks", conversation_id=run.conversation_id), "succeeded")
    assert later.enforced
    await yes(await asked(await new("send it again", conversation_id=run.conversation_id)))
    other = await until(await new("send it"), "succeeded")
    assert not other.enforced, "other conversations stay as they were"


async def test_a_note_there_isnt_taken_as_typed_by_the_person(audit, monkeypatch):
    monkeypatch.setitem(policy._LISTED, "send_note", policy.NOTE)
    script(audit, [SEND, say("ok"), SEND, say("ok")])
    await until(await new(), "succeeded")
    assert len(done(audit)) == 1
    await asked(await new(untrusted=True))
    assert len(done(audit)) == 1


async def test_chat_keeps_the_limit_of_the_conversation(audit):
    payload = ChatRequest(agent_id=rs.AGENT, message="x")
    note = policy.Action("send_note", {}, policy.NOTE, False, "")
    with _turn_options(payload):
        assert not policy.enforced() and not policy.needs_approval(note)
    with _turn_options(payload, untrusted=True):
        assert policy.enforced() and policy.needs_approval(note)


async def test_nothing_is_remembered_from_it(audit, monkeypatch):
    monkeypatch.setitem(sys_settings._overrides, "memory_extraction_mode", "immediate")
    async with audit.db() as db:
        agent = await db.get(Agent, rs.AGENT)
        for untrusted in (False, True):
            c = Conversation(agent_id=agent.id, untrusted=untrusted)
            db.add(c)
            await db.flush()
            assert await after_turn(db, agent, "hello", "x" * 500, c.id) is not untrusted


async def test_a_client_can_see_that_it_is_kept():
    assert (await capabilities())["untrusted"] is True
    assert RunRequest(agent_id="a", message="m").untrusted is False
