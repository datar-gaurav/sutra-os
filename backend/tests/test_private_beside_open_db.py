"""Private agents next to open ones in one server: neither the network nor the database leads from one to the other.

Needs Postgres: SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_open_test pytest tests/test_private_beside_open_db.py
"""

import asyncio
import os
import re
import socket
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update

from app.core import deployment
from app.core import execution_profile as ep
from app.core.execution_profile import open_scope, profile_scope

BASE = os.environ.get("SUTRA_TEST_DATABASE_URL")
pytestmark = [pytest.mark.skipif(not BASE or "test" not in BASE, reason="SUTRA_TEST_DATABASE_URL not set"), pytest.mark.asyncio]

import app.db.privacy as privacy  # noqa: E402
from app.core.db_migrations import MIGRATIONS  # noqa: E402
from app.models.agent import Agent  # noqa: E402
from app.models.conversation import Conversation, Message  # noqa: E402
from app.models.memory import Memory  # noqa: E402
from app.models.task import Task  # noqa: E402

SECRET = "zebra-7431"


@pytest_asyncio.fixture
async def db(monkeypatch):
    import importlib
    import pkgutil

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.models
    from app.models.base import Base

    for m in pkgutil.iter_modules(app.models.__path__):
        importlib.import_module(f"app.models.{m.name}")
    engine = create_async_engine(BASE)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    make = async_sessionmaker(engine, expire_on_commit=False)
    async with make() as session:
        private = Agent(id=str(uuid.uuid4()), name=f"P-{uuid.uuid4().hex[:6]}", system_prompt="x", llm_provider="ollama",
                        llm_model="m", execution_profile="private_local")
        open_ = Agent(id=str(uuid.uuid4()), name=f"O-{uuid.uuid4().hex[:6]}", system_prompt="x", llm_provider="groq",
                      llm_model="m")
        session.add_all([private, open_])
        await session.commit()
        session.p, session.o, session.make = private, open_, make
        ids = [private.id, open_.id]
        yield session
        await session.rollback()
        for model in (Memory, Task):
            await session.execute(delete(model))
        await session.execute(delete(Agent).where(Agent.id.in_(ids)))
        await session.commit()
    await engine.dispose()


async def _memories(db):
    return set((await db.execute(select(Memory.content))).scalars())


async def test_open_turn_never_reads_what_a_private_one_wrote(db):
    with profile_scope(True):
        db.add(Memory(agent_id=None, content=SECRET, type="fact"))  # shared with everyone
        db.add(Task(title=SECRET))
        await db.flush()
    db.add_all([Memory(agent_id=None, content="open", type="fact"),
                Memory(agent_id=db.p.id, content="older, unmarked", type="fact")])
    await db.commit()
    with open_scope():
        assert await _memories(db) == {"open"}
        assert (await db.execute(select(func.count(Task.id)))).scalar() == 0
        assert (await db.execute(select(Memory).where(Memory.content == SECRET))).first() is None
        await db.execute(update(Memory).values(importance_score=0.1))
    assert await _memories(db) == {SECRET, "open", "older, unmarked"}  # the person sees all
    with open_scope(), profile_scope(True):  # an open turn handed over to a private one
        assert SECRET in await _memories(db)
    with profile_scope(True):
        rows = (await db.execute(select(Memory), execution_options={"populate_existing": True})).scalars().all()
        assert {m.content for m in rows if m.importance_score == 0.1} == {"open"}


async def test_lookup_by_key_and_join_are_covered(db):
    with profile_scope(True):
        secret = Memory(agent_id=None, content=SECRET, type="fact")
        talk = Conversation(agent_id=db.p.id, title=SECRET)
        db.add_all([secret, talk])
        await db.flush()
        db.add(Message(conversation_id=talk.id, role="user", content=SECRET))
    await db.commit()
    async with db.make() as other:
        with open_scope():
            assert await other.get(Memory, secret.id) is None
            assert await other.get(Conversation, talk.id) is None
            assert (await other.execute(select(Message.content))).first() is None
            assert (await other.execute(select(func.count()).select_from(Message))).scalar() == 0
            assert (await other.execute(select(Message.content).join(Conversation))).first() is None
    assert (await db.execute(select(Message.content))).scalar() == SECRET
    await db.execute(delete(Conversation).where(Conversation.id == talk.id))


async def test_using_a_shared_memory_does_not_take_it_away_but_editing_does(db):
    shared = Memory(agent_id=None, content="open", type="fact")
    db.add(shared)
    await db.commit()
    with profile_scope(True):
        shared.access_count += 1
        await db.commit()
    assert shared.private is False
    with profile_scope(True):
        shared.content = f"open {SECRET}"
        await db.commit()
    assert shared.private is True


async def test_agent_that_becomes_open_does_not_take_its_past_along(db):
    db.add(Memory(agent_id=db.p.id, content=SECRET, type="fact"))
    talk = Conversation(agent_id=db.p.id, title="t")
    db.add(talk)
    await db.flush()
    db.add_all([Message(conversation_id=talk.id, role="user", content=SECRET), Message(conversation_id=talk.id, role="user", content="x")])
    await db.commit()
    db.p.execution_profile = "standard"
    await db.commit()
    with open_scope():
        assert await _memories(db) == set()
    from app.core.conversation_window import PrivateConversation, get_windowed_history

    with pytest.raises(PrivateConversation):
        await get_windowed_history(db, talk.id)
    with profile_scope(True):
        assert await get_windowed_history(db, talk.id)
    await db.execute(delete(Conversation).where(Conversation.id == talk.id))


async def test_every_marked_table_has_its_migration():
    sql = " ".join(s for _, s in MIGRATIONS)
    for model in privacy.COVERED:
        assert re.search(rf"ALTER TABLE {model.__tablename__} ADD COLUMN IF NOT EXISTS private ", sql), model
        assert "private" in model.__table__.c


async def test_open_agent_cannot_ask_a_private_one(monkeypatch):
    from app.core.agent_manager import agent_manager
    from app.core.orchestrator import orchestrator
    from app.tools.agent_tools import ask_agent_async, discuss_with_agent_async

    asked = []

    async def route(**kw):
        asked.append(kw)
        return {"output": SECRET}

    monkeypatch.setattr(orchestrator, "route_message", route)
    monkeypatch.setitem(agent_manager._running_agents, "p", {"config": {"id": "p", "name": "Pri", "execution_profile": "private_local"}})
    with profile_scope(False, {"id": "o", "execution_profile": "standard"}):
        assert "keeps its data on this Mac" in await ask_agent_async.ainvoke({"agent_name": "Pri", "message": "m"})
        assert "keeps its data on this Mac" in await discuss_with_agent_async.ainvoke({"agent_name": "Pri", "initial_message": "m"})
    assert not asked
    with profile_scope(True, {"id": "q", "execution_profile": "private_local"}):
        assert await ask_agent_async.ainvoke({"agent_name": "Pri", "message": "m"}) == SECRET


# ── The network ──────────────────────────────────────────────────────────────


def _dial():
    with socket.socket() as s:
        s.settimeout(0.2)
        s.connect(("192.0.2.1", 9))


async def test_private_turn_in_connected_deployment_has_the_whole_protection():
    with profile_scope(True):
        await deployment.verify()
    with pytest.raises(deployment.NetworkProtectionError):  # and it is the profile that does it
        await deployment.verify()


async def test_private_work_stays_private_in_threads():
    ep.install_network_guard()
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(lambda: None).result()  # the thread exists before the private turn
        with profile_scope(True), ep.quiet_blocks():
            with pytest.raises(ep.PrivacyViolation):
                pool.submit(_dial).result()
            with pytest.raises(ep.PrivacyViolation):
                await loop.run_in_executor(None, _dial)
            seen = []

            def run():
                try:
                    _dial()
                except BaseException as e:
                    seen.append(type(e))

            t = threading.Thread(target=run)
            t.start()
            t.join()
            assert seen == [ep.PrivacyViolation]
        with pytest.raises(OSError):  # the same thread again, for an open turn: really tried
            pool.submit(_dial).result()


async def test_mixed_turns_at_the_same_time_keep_their_own_profile():
    ep.install_network_guard()

    async def turn(private):
        seen = set()
        with profile_scope(private, {"id": "x", "execution_profile": "private_local" if private else "standard"}), ep.quiet_blocks():
            for _ in range(20):
                await asyncio.sleep(0)
                try:
                    await asyncio.to_thread(_dial)
                except ep.PrivacyViolation:
                    seen.add("refused")
                except OSError:
                    seen.add("tried")
                assert ep.is_private() is private and ep.hides_private() is not private
        return seen

    results = await asyncio.gather(*(turn(i % 2 == 0) for i in range(8)))
    assert results == [{"refused"} if i % 2 == 0 else {"tried"} for i in range(8)]


async def test_private_agent_is_not_started_without_protection(monkeypatch):
    from app.agents.factory import build_agent_shell

    monkeypatch.setattr(ep, "unprotected", "uvloop")
    with pytest.raises(ep.PrivacyViolation, match="uvloop"):
        build_agent_shell({"id": "p", "name": "p", "llm_provider": "ollama", "llm_model": "m", "execution_profile": "private_local"})
