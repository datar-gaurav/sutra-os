"""S1.7: critical memories, scopes, maintenance and speech privacy, against a real Postgres.

Needs SUTRA_TEST_DATABASE_URL, like test_job_runner_db.py.
"""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import models  # noqa: F401
from app.api.routes import memory as memory_routes
from app.api.routes import voice as voice_routes
from app.core import memory_extraction as mx
from app.core.memory_service import memory_service
from app.core.orchestrator import _fetch_memory_context
from app.core.system_settings import sys_settings
from app.models.agent import Agent
from app.models.base import Base
from app.models.memory import Memory
from app.models.project import Project
from app.tools import memory_tools

URL = os.environ.get("SUTRA_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="SUTRA_TEST_DATABASE_URL not set")
NOW = datetime.now(timezone.utc)


@pytest.fixture
async def env(monkeypatch):
    assert "test" in URL.rsplit("/", 1)[1], "refusing to empty a database not named as a test one"
    engine = create_async_engine(URL, poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("TRUNCATE background_jobs, memory_embeddings, memories, agents, projects CASCADE"))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(memory_tools, "async_session_factory", factory)
    monkeypatch.setitem(sys_settings._overrides, "embedding_provider", "none")
    async with factory() as db:
        db.add_all([Agent(id=i, name=i, llm_provider="openai_compatible", llm_model="m") for i in ("a1", "a2")])
        await db.commit()
    yield SimpleNamespace(db=factory, mp=monkeypatch)
    await engine.dispose()


async def add(env, **kw):
    kw.setdefault("agent_id", "a1")
    async with env.db() as db:
        memory = Memory(**kw)
        db.add(memory)
        await db.commit()
        return memory.id


def old(days=200, **kw):
    when = NOW - timedelta(days=days)
    return {"created_at": when, "last_accessed_at": when, "decay_score": 0.9, **kw}


async def rows(env):
    async with env.db() as db:
        return {m.content: m for m in (await db.execute(select(Memory))).scalars().all()}


# ── Critical memories ────────────────────────────────────────────────────────


async def test_critical_memories_are_always_in_context_and_scoped(env):
    await add(env, content="User is allergic to peanuts", is_critical=True, decay_score=0.0)
    await add(env, content="SECRET of another agent", agent_id="a2", is_critical=True)
    await add(env, content="Shared emergency number", agent_id=None, is_critical=True)
    await add(env, content="Only for project X", project_id="x", is_critical=True)
    for i in range(210):  # enough to push it out of the 200 searched
        await add(env, content=f"satay sauce note {i}")
    async with env.db() as db:
        context = await _fetch_memory_context("a1", "Can I eat this satay sauce?", db)
    assert context.count("allergic to peanuts") == 1 and "emergency number" in context
    assert "SECRET" not in context and "project X" not in context


async def test_project_critical_memory_appears_only_in_its_project(env):
    async with env.db() as db:
        db.add(Project(id="x", name="X"))
        await db.commit()
    await add(env, content="Only for project X", project_id="x", is_critical=True)
    async with env.db() as db:
        assert [m.content for m in await memory_service.get_critical(db, "a1", "x")] == ["Only for project X"]
        assert await memory_service.get_critical(db, "a1", "y") == []


async def test_failure_to_load_critical_memories_is_visible(env):
    async def broken(*_a):
        raise RuntimeError("boom")

    env.mp.setattr(memory_service, "get_critical", broken)
    async with env.db() as db:
        assert "could not be loaded" in await _fetch_memory_context("a1", "hi", db)


async def test_critical_limit_length_and_explicit_request(env):
    env.mp.setitem(sys_settings._overrides, "memory_critical_limit", 1)
    async with env.db() as db:
        agent = await db.get(Agent, "a1")
        first = await mx.save_explicit_fact(db, agent, "Hey Sutra, always remember that I am allergic to peanuts")
        assert first.is_critical
        second = await mx.save_explicit_fact(db, agent, "Never forget that the gas valve is under the stairs")
        assert not second.is_critical and second.tier == "core"  # still always in context
        plain = await mx.save_explicit_fact(db, agent, "Remember that I like window seats")
        assert not plain.is_critical and plain.tier == "recall"
        with pytest.raises(ValueError):
            await memory_service.set_critical(db, plain, True)
        long = await memory_service.save(db, "x" * 500, agent_id="a2")
        with pytest.raises(ValueError):
            await memory_service.set_critical(db, long, True)


# ── Agents' own tools ────────────────────────────────────────────────────────


async def test_agent_tools_change_only_their_own_uncritical_memories(env):
    mine = await add(env, content="mine")
    critical = await add(env, content="critical", is_critical=True)
    other = await add(env, content="other", agent_id="a2")
    shared = await add(env, content="shared", agent_id=None)
    tools = {t.name: t for t in memory_tools.create_memory_tools("a1")}
    for target in (critical, other, shared, "", "%", mine[:4]):
        for name, args in (("memory_update", {"new_content": "x"}), ("memory_forget", {"reason": "x"}),
                           ("memory_promote", {"target_tier": "archival"})):
            await tools[name].ainvoke({"memory_id": target, **args})
    assert all(not m.is_deleted and m.content == c and m.tier == "recall" for c, m in (await rows(env)).items())
    # search_memory shows the first eight characters, so those must work
    assert "Updated" in await tools["memory_update"].ainvoke({"memory_id": mine[:8], "new_content": "mine, edited"})
    assert "Forgot" in await tools["memory_forget"].ainvoke({"memory_id": mine[:8], "reason": "done"})
    assert (await rows(env))["mine, edited"].is_deleted


async def test_clear_keeps_critical_memories_unless_asked(env):
    await add(env, content="critical", is_critical=True)
    await add(env, content="plain")
    async with env.db() as db:
        await memory_routes.clear_memories(agent_id="a1", include_critical=False, db=db)
        await db.commit()
    assert list(await rows(env)) == ["critical"]
    async with env.db() as db:
        await memory_routes.clear_memories(agent_id="a1", include_critical=True, db=db)
        await db.commit()
    assert not await rows(env)


# ── Maintenance ──────────────────────────────────────────────────────────────


async def seed_old(env):
    for c in ("old one", "old two"):
        await add(env, content=c, **old())
    await add(env, content="old in project", project_id="x", **old())
    await add(env, content="old of a2", agent_id="a2", **old())
    await add(env, content="old critical", is_critical=True, **old())
    await add(env, content="old core", tier="core", **old())
    await add(env, content="expired", tier="archival", **old())
    await add(env, content="expired critical", tier="archival", is_critical=True, **old())


def summarizer(env, result="summary"):
    calls = []

    async def summarize(memories):
        calls.append(sorted(m.content for m in memories))
        return result

    env.mp.setattr(memory_service, "_summarize_memories", summarize)
    return calls


async def test_dry_run_changes_nothing_and_shows_the_plan(env):
    await seed_old(env)
    calls, before = summarizer(env), {c: (m.decay_score, m.tier, m.is_deleted) for c, m in (await rows(env)).items()}
    async with env.db() as db:
        report = await memory_service.maintain(db, dry_run=True, auto_delete=True)
        await db.commit()
    assert {c: (m.decay_score, m.tier, m.is_deleted) for c, m in (await rows(env)).items()} == before
    assert calls == [] and len(report["plan"]["delete"]) == 1 and len(report["plan"]["archive"]) == 2
    assert [len(g["memory_ids"]) for g in report["plan"]["merge"]] == [2]


async def test_nightly_job_saves_its_work_but_deletes_nothing_by_default(env):
    from app.core import scheduler

    await seed_old(env)
    calls = summarizer(env)
    env.mp.setattr(scheduler, "async_session_factory", env.db)
    await scheduler.run_memory_maintenance()
    after = await rows(env)
    assert not any(m.is_deleted for m in after.values()) and calls == []
    assert after["old one"].decay_score < 0.1  # persisted
    assert after["old of a2"].tier == "archival" and after["old critical"].tier == "recall"
    assert after["old critical"].decay_score == 0.9


async def test_enabled_deletion_spares_critical_and_core_and_keeps_scopes(env):
    await seed_old(env)
    calls = summarizer(env)
    async with env.db() as db:
        report = await memory_service.maintain(db, auto_delete=True)
    after = await rows(env)
    assert {c for c, m in after.items() if m.is_deleted} == {"old one", "old two", "expired"}
    assert calls == [["old one", "old two"]] and report["merged"] == 2
    assert after["summary"].agent_id == "a1" and after["summary"].project_id is None
    assert len(after["summary"].consolidated_from) == 2


async def test_nothing_is_deleted_without_a_summary_or_after_a_change(env):
    await seed_old(env)
    summarizer(env, result=None)
    async with env.db() as db:
        assert (await memory_service.maintain(db, auto_delete=True))["skipped"] == 2
    ids = {c: m.id for c, m in (await rows(env)).items()}

    async def user_marks_one_meanwhile(_memories):
        async with env.db() as other:
            (await other.get(Memory, ids["old one"])).is_critical = True
            await other.commit()
        return "summary"

    env.mp.setattr(memory_service, "_summarize_memories", user_marks_one_meanwhile)
    async with env.db() as db:
        assert (await memory_service.maintain(db, auto_delete=True))["merged"] == 0
    after = await rows(env)
    assert not after["old one"].is_deleted and not after["old two"].is_deleted and "summary" not in after


async def test_project_compaction_respects_the_switch(env):
    from app.core import project_memory_service as pms

    async def summarize(_m):
        return "project summary"

    env.mp.setattr(pms, "_summarize_with_figure_safety", summarize)
    async with env.db() as db:
        db.add(Project(id="x", name="X"))
        await db.commit()
    for c in ("p one", "p two"):
        await add(env, content=c, project_id="x", **old())
    await add(env, content="p critical", project_id="x", is_critical=True, **old())
    async with env.db() as db:
        await pms.compact_project(db, "x")
        await db.commit()
    assert not any(m.is_deleted for m in (await rows(env)).values())
    env.mp.setitem(sys_settings._overrides, "memory_auto_delete_enabled", True)
    async with env.db() as db:
        await pms.compact_project(db, "x")
        await db.commit()
    assert {c for c, m in (await rows(env)).items() if m.is_deleted} == {"p one", "p two"}


# ── Speech and conversations ─────────────────────────────────────────────────


async def test_speech_of_unknown_origin_stays_local_once_any_agent_is_private(env):
    async with env.db() as db:
        assert not await voice_routes._is_private(db, None)  # nobody is private: unchanged
        (await db.get(Agent, "a2")).execution_profile = "private_local"
        await db.commit()
        assert await voice_routes._is_private(db, None)
        assert await voice_routes._is_private(db, "no-such-agent")
        assert await voice_routes._is_private(db, "a2")
        assert not await voice_routes._is_private(db, "a1")


async def test_a_conversation_belongs_to_one_agent(env):
    from app.api.routes import chat
    from app.api.schemas import ChatRequest
    from app.models.conversation import Conversation

    env.mp.setattr(chat.agent_manager, "is_running", lambda _a: True)
    async with env.db() as db:
        db.add(Conversation(id="c-private", agent_id="a2", title="t"))
        await db.commit()
        request = ChatRequest(agent_id="a1", message="hi", conversation_id="c-private")
        for endpoint in (chat.chat, chat.chat_stream):
            call = getattr(endpoint, "__wrapped__", endpoint)
            with pytest.raises(HTTPException) as e:
                await call(request=None, payload=request, db=db)
            assert e.value.status_code == 404
