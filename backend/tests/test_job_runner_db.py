"""S1.3/S1.6: the durable queue, against a real Postgres.

Needs a scratch database (its tables are created and emptied):
    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_job_runner_db.py
"""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import models  # noqa: F401
from app.core import job_runner as jr
from app.core import memory_extraction as mx
from app.core.priority import PriorityGate
from app.config import settings
from app.core.system_settings import sys_settings
from app.models.agent import Agent
from app.models.background_job import BackgroundJob
from app.models.base import Base
from app.models.memory import Memory
from app.models.memory_embedding import MemoryEmbedding

URL = os.environ.get("SUTRA_TEST_DATABASE_URL")
NAME = f"jobs-{os.getpid()}"  # the app's own pool may use the same database
pytestmark = pytest.mark.skipif(not URL, reason="SUTRA_TEST_DATABASE_URL not set")


@pytest.fixture
async def env(monkeypatch):
    assert "test" in URL.rsplit("/", 1)[1], "refusing to empty a database not named as a test one"
    engine = create_async_engine(URL, poolclass=NullPool, connect_args={"server_settings": {"application_name": NAME}})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("TRUNCATE background_jobs, memory_embeddings, memories, agents CASCADE"))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    gate = PriorityGate()
    monkeypatch.setattr(jr, "async_session_factory", factory)
    monkeypatch.setattr(jr, "priority_gate", gate)
    monkeypatch.setattr(jr, "memory_pressure_level", lambda: 1)
    for key in ("background_idle_seconds", "embedding_idle_seconds"):
        monkeypatch.setitem(sys_settings._overrides, key, 0)
    runner = jr.JobRunner()
    async with factory() as db:
        db.add(Agent(id="a1", name="A", llm_provider="openai_compatible", llm_model="m"))
        await db.commit()
    yield SimpleNamespace(db=factory, gate=gate, runner=runner, mp=monkeypatch)
    await engine.dispose()


class FakeLLM:
    def __init__(self, reply="[]", delay=0.0, error=None):
        self.reply, self.delay, self.error, self.prompts = reply, delay, error, []
        self.started = asyncio.Event()

    async def ainvoke(self, messages, **_):
        self.prompts.append(messages[0].content)
        self.started.set()
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return SimpleNamespace(content=self.reply)


def use_llm(env, llm):
    from app.core.llm_registry import llm_registry

    env.mp.setattr(llm_registry, "get_chat_model", lambda **_: llm)
    return llm


async def add_turns(env, n, conversation="c1"):
    async with env.db() as db:
        agent = await db.get(Agent, "a1")
        for i in range(n):
            assert not await mx.after_turn(db, agent, f"question {i}", "a long reply " * 10, conversation)
        await db.commit()


async def rows(env, model):
    async with env.db() as db:
        return (await db.execute(select(model))).scalars().all()


async def test_turns_of_a_conversation_share_one_request(env):
    llm = use_llm(env, FakeLLM('["User lives in the city of Pune", "User prefers concise answers"]'))
    await add_turns(env, 5)
    await add_turns(env, 1, "c2")
    assert await env.runner.run_once()
    assert len(llm.prompts) == 1 and llm.prompts[0].count("User: question") == 5
    assert len(await rows(env, Memory)) == 2
    done = [j for j in await rows(env, BackgroundJob) if j.status == "done"]
    assert len(done) == 5 and all(j.payload == {} for j in done)
    await env.runner.run_once()
    assert len(await rows(env, Memory)) == 2  # the other conversation repeated known facts


async def test_preempted_job_is_rescheduled_and_not_duplicated(env):
    llm = use_llm(env, FakeLLM('["User lives in the city of Pune"]', delay=5))
    env.gate.on_foreground(env.runner.preempt)
    await add_turns(env, 2)
    run = asyncio.create_task(env.runner.run_once())
    await asyncio.wait_for(llm.started.wait(), 5)
    started = asyncio.get_running_loop().time()
    with env.gate.turn():
        await run
        assert asyncio.get_running_loop().time() - started < 0.5
        jobs = await rows(env, BackgroundJob)
        assert {(j.status, j.preemptions, j.attempts) for j in jobs} == {("pending", 1, 0)}
        assert not await env.runner.run_once()  # nothing starts during a turn
    llm.delay = 0
    while await env.runner.run_once():
        pass
    assert len(await rows(env, Memory)) == 1


async def test_failure_backs_off_then_gives_up(env):
    use_llm(env, FakeLLM(error=ConnectionError("refused")))
    await add_turns(env, 1)
    for attempt in range(1, jr.KINDS["memory_extract"].attempts + 1):
        assert await env.runner.run_once()
        [job] = await rows(env, BackgroundJob)
        assert job.attempts == attempt and "ConnectionError" in job.last_error
        assert job.not_before > datetime.now(timezone.utc)
        async with env.db() as db:
            (await db.get(BackgroundJob, job.id)).not_before = datetime.now(timezone.utc)
            await db.commit()
    assert job.status == "failed"
    assert not await env.runner.run_once()


async def test_interrupted_jobs_survive_a_restart(env):
    use_llm(env, FakeLLM())
    await add_turns(env, 1)
    assert len(await env.runner._claim()) == 1  # process dies here
    fresh = jr.JobRunner()
    assert not await fresh.run_once()
    await fresh.recover()
    assert await fresh.run_once()


async def test_memory_pressure_defers_but_not_forever(env):
    use_llm(env, FakeLLM())
    await add_turns(env, 1)
    env.mp.setattr(jr, "memory_pressure_level", lambda: 2)
    assert not await env.runner.run_once()
    async with env.db() as db:
        [job] = (await db.execute(select(BackgroundJob))).scalars().all()
        job.created_at = datetime.now(timezone.utc) - timedelta(hours=1)
        await db.commit()
    env.mp.setattr(jr, "memory_pressure_level", lambda: 4)
    assert not await env.runner.run_once()
    env.mp.setattr(jr, "memory_pressure_level", lambda: 2)
    assert await env.runner.run_once()


async def test_no_connection_held_while_the_model_works(env):
    class Watch(FakeLLM):
        async def ainvoke(self, messages, **_):
            async with env.db() as db:
                held = await db.execute(text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND pid <> pg_backend_pid() AND application_name = :name AND state LIKE 'idle in transaction%'"),
                    {"name": NAME})
                self.held = held.scalar()
            return SimpleNamespace(content="[]")

    llm = use_llm(env, Watch())
    await add_turns(env, 1)
    await env.runner.run_once()
    assert llm.held == 0


async def test_explicit_fact_is_saved_at_once_and_embedded_later(env):
    env.mp.setitem(sys_settings._overrides, "embedding_provider", "local")
    env.mp.setattr(settings, "local_embedding_model", "nomic-embed-text-v1.5")  # not the machine's .env
    env.mp.setattr(mx.local_embedder, "_served", "")
    async with env.db() as db:
        agent = await db.get(Agent, "a1")
        assert await mx.save_explicit_fact(db, agent, "Remember that my dentist is Dr. Rao")
        assert not await mx.save_explicit_fact(db, agent, "remember that my dentist is Dr. Rao")
        await db.commit()
    [memory] = await rows(env, Memory)
    assert memory.source == "user" and memory.embedding is None

    async def embed(texts, kind, timeout):
        assert kind == "document"
        return [[0.1, 0.2]] * len(texts)

    env.mp.setattr(mx.local_embedder, "embed", embed)
    assert await env.runner.run_once()
    [vec] = await rows(env, MemoryEmbedding)
    assert (vec.dim, json.loads(vec.vector)) == (2, [0.1, 0.2])
    assert vec.model == "local:nomic-embed-text-v1.5"


async def test_only_private_agents_memories_are_embedded_when_not_global(env):
    env.mp.setitem(sys_settings._overrides, "embedding_provider", "auto")  # not the machine's .env
    async with env.db() as db:
        db.add(Agent(id="p1", name="P", llm_provider="x", llm_model="m", execution_profile="private_local"))
        db.add_all([Memory(agent_id="p1", content="private one"), Memory(agent_id="a1", content="other")])
        await jr.enqueue(db, "embed_memories", {}, unique=True)
        await jr.enqueue(db, "embed_memories", {}, unique=True)
        await db.commit()

    async def embed(texts, kind, timeout):
        return [[0.1]] * len(texts)

    env.mp.setattr(mx.local_embedder, "embed", embed)
    assert await env.runner.run_once()
    async with env.db() as db:
        assert (await db.execute(select(func.count()).select_from(MemoryEmbedding))).scalar() == 1
        assert (await db.execute(select(func.count()).select_from(BackgroundJob))).scalar() == 1


async def test_modes_and_capability(env):
    async with env.db() as db:
        agent = await db.get(Agent, "a1")
        env.mp.setitem(sys_settings._overrides, "memory_extraction_mode", "immediate")
        assert await mx.after_turn(db, agent, "q", "r" * 100, "c")
        env.mp.setitem(sys_settings._overrides, "memory_extraction_mode", "off")
        assert not await mx.after_turn(db, agent, "q", "r" * 100, "c")
        env.mp.delitem(sys_settings._overrides, "memory_extraction_mode")
        agent.capabilities = {"memory_write": False}
        assert not await mx.after_turn(db, agent, "q", "r" * 100, "c")
        assert not await mx.save_explicit_fact(db, agent, "Remember that my dentist is Dr. Rao")
    assert await rows(env, BackgroundJob) == []
