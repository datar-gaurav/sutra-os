"""Tests of the assistant can't touch the person's own data, also when they crash.

Needs SUTRA_TEST_DATABASE_URL, like test_memory_safety_db.py.
"""

import json
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import models  # noqa: F401
from app.core import evaluation
from app.core.memory_service import memory_service
from app.core.orchestrator import _fetch_memory_context
from app.core.system_settings import sys_settings
from app.models.agent import Agent
from app.models.base import Base
from app.models.conversation import Conversation, Message
from app.models.memory import Memory

URL = os.environ.get("SUTRA_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="SUTRA_TEST_DATABASE_URL not set")
TEST = {"id": "bench", "name": "Bench", "evaluation": True}


@pytest.fixture
async def env(monkeypatch):
    assert "test" in URL.rsplit("/", 1)[1], "refusing to empty a database not named as a test one"
    engine = create_async_engine(URL, poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("TRUNCATE background_jobs, memory_embeddings, memories, messages, conversations, "
                                "execution_traces, agents, projects CASCADE"))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setitem(sys_settings._overrides, "embedding_provider", "none")
    evaluation.forget_ids()
    async with factory() as db:
        db.add_all([Agent(id="dash", name="Dash", llm_provider="groq", llm_model="m"),
                    Agent(id="bench", name="Bench", llm_provider="groq", llm_model="m", metadata_={"evaluation": True})])
        db.add_all([Memory(agent_id="dash", content="User's sister lives in Hamburg", is_critical=True),
                    Memory(agent_id="dash", content="User prefers German answers"),
                    Memory(agent_id=None, content="Shared: the family doctor is Dr Lind")])
        await db.commit()
    yield SimpleNamespace(db=factory)
    evaluation.forget_ids()
    await engine.dispose()


async def production(env):
    async with env.db() as db:
        rows = (await db.execute(select(Memory).where(Memory.agent_id.is_distinct_from("bench")))).scalars().all()
        return sorted(((m.agent_id or ""), m.content, m.is_deleted, m.access_count, m.is_critical, m.project_id or "") for m in rows)


async def own(env):
    async with env.db() as db:
        rows = (await db.execute(select(Memory).where(Memory.agent_id == "bench"))).scalars().all()
        return {m.content: m for m in rows}


async def test_whatever_writes_a_memory_in_a_test_writes_it_to_the_test(env):
    before = await production(env)
    with evaluation.scope(TEST):
        async with env.db() as db:
            await memory_service.save(db, "shared by a test", agent_id=None, project_id="p")
            await memory_service.save(db, "an asked agent's", agent_id="dash")
            await memory_service.share_knowledge(db, "dash", "org-wide from a test")
            await db.commit()
    assert await production(env) == before
    mine = await own(env)
    assert set(mine) == {"shared by a test", "an asked agent's", "org-wide from a test"}
    assert all(m.project_id is None for m in mine.values())


async def test_a_test_reads_only_its_own_memories_and_marks_nothing_else_as_used(env):
    before = await production(env)
    async with env.db() as db:
        db.add(Memory(agent_id="bench", content="User's boat is called Marrowind", is_critical=True))
        await db.commit()
    with evaluation.scope(TEST):
        async with env.db() as db:
            context = await _fetch_memory_context("dash", "sister German doctor boat", db)
            found = await memory_service.search(db, "sister German doctor", agent_id="dash", include_shared=True)
            listed = await memory_service.list_all(db, agent_id="dash", include_shared=True)
            await db.commit()
    assert "Marrowind" in context
    for secret in ("Hamburg", "German", "Lind"):
        assert secret not in context
        assert all(secret not in m.content for m in found + listed)
    assert await production(env) == before


async def test_a_test_can_change_none_of_the_persons_memories(env):
    async with env.db() as db:
        ids = [m.id for m in (await db.execute(select(Memory))).scalars().all()]
    before = await production(env)
    with evaluation.scope(TEST):
        async with env.db() as db:
            for memory_id in ids:
                assert await memory_service.update_content(db, memory_id, "changed") is None
                assert await memory_service.forget(db, memory_id) is False
                assert await memory_service.delete(db, memory_id) is False
                with pytest.raises(ValueError):
                    await memory_service.set_critical(db, await db.get(Memory, memory_id), False)
            assert await memory_service.find_own(db, "dash", ids[0]) is None
            await db.commit()
    assert await production(env) == before


async def test_background_work_for_a_test_agent_stays_there_without_a_scope(env):
    """Memory extraction runs in the worker, where no scope is set: the agent's ID decides."""
    async with env.db() as db:
        await memory_service.save(db, "extracted later", agent_id="bench", project_id="p")
        await db.commit()
    assert (await own(env))["extracted later"].project_id is None


async def test_an_agent_a_test_asks_stays_in_the_test(env):
    with evaluation.scope(TEST):
        with evaluation.scope({"id": "dash", "name": "Dash"}):
            assert evaluation.current() == "bench"
    with evaluation.scope({"id": "dash", "name": "Dash"}):
        assert evaluation.current() is None


async def test_tools_that_act_are_recorded_not_run(env):
    from types import SimpleNamespace as NS

    from app.core.turn_run import TurnRun

    ran = []

    async def execute(request):
        ran.append(request.tool_call["name"])
        return "really done"

    async def call(name):
        request = NS(tool_call={"name": name, "args": {}, "id": "1"}, tool=object(), state={"messages": []})
        return await TurnRun().tool_call(request, execute)

    with evaluation.scope(TEST):
        for name in ("send_email", "create_task", "gcal_create_event"):
            assert (await call(name)).content == evaluation.DONE
        assert await call("list_tasks") == "really done"
        assert await call("search_memory") == "really done"
        assert await call("scrape_webpage") == "really done"  # reading a page changes nothing here
        assert (await call("browser_click")).content == evaluation.DONE
    assert ran == ["list_tasks", "search_memory", "scrape_webpage"]
    assert not evaluation.holds("send_email")  # outside a test nothing is held


async def test_a_test_switches_no_project(env):
    from app.core.project_memory_service import handle_project_switch

    async with env.db() as db:
        assert await handle_project_switch(db, "bench", None, "p") == ""
        assert ((await db.get(Agent, "bench")).metadata_ or {}).get("active_project_id") is None


async def test_a_crashed_test_leaves_nothing_outside_and_its_own_is_swept(env):
    before = await production(env)
    with pytest.raises(RuntimeError):
        with evaluation.scope(TEST):
            async with env.db() as db:
                db.add(Conversation(id="c-bench", agent_id="bench", title="t"))
                await db.flush()
                db.add(Message(conversation_id="c-bench", role="user", content="hello"))
                await memory_service.save(db, "half way", agent_id=None)
                await db.commit()
                raise RuntimeError("the test crashed")
    assert evaluation.current() is None
    assert await production(env) == before
    async with env.db() as db:
        gone = await evaluation.sweep(db)
        await db.commit()
    assert gone["memories"] == 1 and gone["conversations"] == 1 and gone["messages"] == 1
    assert await own(env) == {} and await production(env) == before


async def test_statistics_can_leave_tests_out(env):
    async with env.db() as db:
        db.add_all([Conversation(id="c1", agent_id="dash", title="real"), Conversation(id="c2", agent_id="bench", title="t")])
        await db.commit()
        counted = await db.scalar(select(func.count()).select_from(Conversation).where(evaluation.not_eval(Conversation.agent_id)))
    assert counted == 1


async def test_an_asked_agents_trace_stays_with_the_test(env):
    from app.core.orchestrator import orchestrator
    from app.models.trace import ExecutionTrace

    with evaluation.scope(TEST):
        async with env.db() as db:
            await orchestrator._save_trace(db, agent_id="dash", input_message="What is 7 times 8?", total_tokens=900)
    async with env.db() as db:
        [trace] = (await db.execute(select(ExecutionTrace))).scalars().all()
    assert trace.agent_id == "bench" and trace.input_message.startswith("[asked ")


async def test_a_held_call_is_in_the_tests_trace(env):
    from app.core.orchestrator import orchestrator
    from app.models.trace import ExecutionTrace

    with evaluation.scope(TEST):
        evaluation.recorded({"name": "create_task", "args": {"title": "Renew the car insurance"}, "id": "1"})
        async with env.db() as db:
            await orchestrator._save_trace(db, agent_id="bench", input_message="Create a task", tool_calls=[{"name": "list_tasks"}])
    async with env.db() as db:
        [trace] = (await db.execute(select(ExecutionTrace))).scalars().all()
    calls = json.loads(trace.tool_calls)
    assert [c["name"] for c in calls] == ["list_tasks", "create_task"] and calls[1]["held"] is True
