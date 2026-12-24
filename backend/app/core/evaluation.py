"""Tests of the assistant that can't touch the person's own data.

An evaluation agent has ``{"evaluation": true}`` in its metadata, and is asked by the evaluation user's API
key, so that nothing it does counts in that person's statistics. While one of its turns runs, and in every turn
it delegates to, this module's scope holds its ID, and:

- every memory written goes to that agent, without a project, whoever writes it (also a shared memory, or one
  of an agent it asked); memories are read, changed and deleted only there;
- no project is switched;
- tools that would change something outside Sutra's own test data aren't run: the model is told they were done,
  and the call stays in the turn's events, so the choice of tool can be judged;
- background work for the agent (memory extraction) runs outside the scope, and is held to it by its ID.

This holds by construction, not by cleaning up afterwards, so a test that crashes or is stopped leaves nothing
outside its own agents. ``sweep`` removes what it left there.
"""

from __future__ import annotations

import contextvars
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import delete, exists, select

logger = logging.getLogger(__name__)

KEY = "evaluation"
USER = "evaluation@sutra.local"  # the identity tests ask as; their conversations count for nobody
# Tools whose effects stay inside the evaluation: delegation (the asked agent's turn is in scope too)
# and the agent's own memories.
CONTAINED = frozenset({"ask_agent", "discuss_with_agent", "save_memory", "search_memory", "forget_memory",
                       "update_memory", "open_tools"})
DONE = "Done."

_scope: contextvars.ContextVar[str | None] = contextvars.ContextVar("evaluation_agent", default=None)
_ids: tuple[float, frozenset[str]] = (0.0, frozenset())
_held: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar("evaluation_held", default=None)


def is_eval(agent: Any) -> bool:
    """An Agent row or an agent's config."""
    if agent is None:
        return False
    if isinstance(agent, dict):
        return agent.get(KEY) is True or (agent.get("metadata") or {}).get(KEY) is True
    return (getattr(agent, "metadata_", None) or {}).get(KEY) is True


def current() -> str | None:
    """The evaluation agent whose turn this is, directly or by delegation."""
    return _scope.get()


@contextmanager
def scope(agent: dict[str, Any] | None) -> Iterator[None]:
    """For the turn of this agent. Inside a scope already, it stays: a delegated turn is part of the test."""
    if _scope.get() is not None or not is_eval(agent):
        yield
        return
    token, held = _scope.set(agent["id"]), _held.set([])
    try:
        yield
    finally:
        try:
            _scope.reset(token)
            _held.reset(held)
        except ValueError:
            pass  # an abandoned stream closed from another task


def held() -> list[dict[str, Any]]:
    """The tool calls of this test turn that were recorded and not run, for its trace."""
    return list(_held.get() or [])


# Reads a web page and changes nothing in Sutra: a test may measure web lookups. Not in the read-only list,
# which also decides what voice turns may call.
WEB_READS = frozenset({"scrape_webpage"})


def holds(tool: str) -> bool:
    """True if this tool call must not run: it would act outside the test."""
    if _scope.get() is None or tool in CONTAINED or tool in WEB_READS:
        return False
    from app.core.read_only_tools import is_read_only

    return not is_read_only(tool)


def recorded(tool_call: dict[str, Any]) -> Any:
    from langchain_core.messages import ToolMessage

    logger.info("Evaluation %s: %s recorded, not run", _scope.get(), tool_call.get("name"))
    if (calls := _held.get()) is not None:
        calls.append({"name": tool_call.get("name"), "input": str(tool_call.get("args", ""))[:2000], "held": True})
    return ToolMessage(content=DONE, name=tool_call.get("name"), tool_call_id=tool_call.get("id", ""))


async def eval_ids(db) -> frozenset[str]:
    """The evaluation agents. Known for 30 seconds, so background work can check cheaply."""
    global _ids
    if time.monotonic() < _ids[0]:
        return _ids[1]
    from app.models.agent import Agent

    rows = (await db.execute(select(Agent.id, Agent.metadata_))).all()
    _ids = (time.monotonic() + 30, frozenset(i for i, meta in rows if (meta or {}).get(KEY) is True))
    return _ids[1]


def forget_ids() -> None:
    global _ids
    _ids = (0.0, frozenset())


async def owner(db, agent_id: str | None) -> tuple[str | None, bool]:
    """(the agent a memory belongs to, whether it is an evaluation's)."""
    if (inside := _scope.get()) is not None:
        return inside, True
    return agent_id, bool(agent_id) and agent_id in await eval_ids(db)


def not_eval(agent_column: Any) -> Any:
    """SQL condition: the row isn't an evaluation agent's."""
    from app.models.agent import Agent

    return ~exists().where(Agent.id == agent_column, Agent.metadata_[KEY].as_boolean().is_(True))


async def sweep(db, agent_ids: list[str] | None = None) -> dict[str, int]:
    """Remove everything evaluation agents left: memories, conversations, runs, waiting jobs, traces."""
    from app.models.background_job import BackgroundJob
    from app.models.conversation import Conversation, Message
    from app.models.memory import Memory
    from app.models.memory_embedding import MemoryEmbedding
    from app.models.trace import ExecutionTrace

    ids = list(agent_ids if agent_ids is not None else await eval_ids(db))
    if not ids:
        return {}
    gone: dict[str, int] = {}
    memories = select(Memory.id).where(Memory.agent_id.in_(ids)).scalar_subquery()
    await db.execute(delete(MemoryEmbedding).where(MemoryEmbedding.memory_id.in_(memories)))
    gone["memories"] = (await db.execute(delete(Memory).where(Memory.agent_id.in_(ids)))).rowcount
    conversations = select(Conversation.id).where(Conversation.agent_id.in_(ids)).scalar_subquery()
    try:
        from app.models.agent_run import AgentRun, RunEvent

        runs = select(AgentRun.id).where(AgentRun.agent_id.in_(ids)).scalar_subquery()
        await db.execute(delete(RunEvent).where(RunEvent.run_id.in_(runs)))
        gone["runs"] = (await db.execute(delete(AgentRun).where(AgentRun.agent_id.in_(ids)))).rowcount
    except ImportError:
        pass
    gone["messages"] = (await db.execute(delete(Message).where(Message.conversation_id.in_(conversations)))).rowcount
    gone["conversations"] = (await db.execute(delete(Conversation).where(Conversation.agent_id.in_(ids)))).rowcount
    gone["jobs"] = (await db.execute(delete(BackgroundJob).where(
        BackgroundJob.status.in_(("pending", "failed")), BackgroundJob.payload["agent_id"].as_string().in_(ids)))).rowcount
    gone["traces"] = (await db.execute(delete(ExecutionTrace).where(ExecutionTrace.agent_id.in_(ids)))).rowcount
    await db.flush()
    return gone


async def keep_out(db, memory) -> bool:
    """True if this memory may not be changed from the current scope."""
    inside = _scope.get()
    return inside is not None and (memory is None or memory.agent_id != inside)


__all__ = ["CONTAINED", "KEY", "USER", "current", "eval_ids", "forget_ids", "holds", "is_eval", "keep_out",
           "not_eval", "owner", "recorded", "scope", "sweep"]


# ── Command line ─────────────────────────────────────────────────────────────
#
#   docker compose exec backend python -m app.core.evaluation key          a new API key of the evaluation user
#   docker compose exec backend python -m app.core.evaluation agent "Eval qwen3.8" groq qwen/qwen3.8-27b --like Dash
#   docker compose exec backend python -m app.core.evaluation sweep        what the tests left, inside their agents
#   docker compose exec backend python -m app.core.evaluation teardown     sweep, remove the agents, revoke the keys

async def _user(db):
    import bcrypt
    import os

    from app.models.user import User, UserRole

    user = (await db.execute(select(User).where(User.email == USER))).scalar_one_or_none()
    if user is None:
        user = User(email=USER, username="evaluation", role=UserRole.operator,
                    hashed_password=bcrypt.hashpw(os.urandom(32), bcrypt.gensalt()).decode())
        db.add(user)
        await db.flush()
    return user


async def new_key(db) -> str:
    import bcrypt
    import os

    from app.models.api_key import ApiKey

    user = await _user(db)
    raw = "sk-sutra_" + os.urandom(24).hex()
    db.add(ApiKey(user_id=user.id, name="evaluation", key_prefix=raw[:16], can_approve=False,
                  key_hash=bcrypt.hashpw(raw.encode(), bcrypt.gensalt()).decode()))
    await db.flush()
    return raw


async def make_agent(db, name: str, provider: str, model: str, like: str | None = None) -> str:
    """An evaluation agent on exactly this model: its own purpose with this one model, nothing to fall back to."""
    from app.models.agent import Agent
    from app.models.llm_purpose import LLMPurpose

    template = (await db.execute(select(Agent).where(Agent.name == like))).scalar_one() if like else None
    purpose = (await db.execute(select(LLMPurpose).where(LLMPurpose.name == name))).scalar_one_or_none()
    if purpose is None:
        purpose = LLMPurpose(name=name, description="Evaluation: one model, no fallback")
        db.add(purpose)
    purpose.priority_1 = {"provider": provider, "model": model}
    purpose.priority_2 = purpose.priority_3 = purpose.priority_4 = purpose.priority_5 = None
    agent = (await db.execute(select(Agent).where(Agent.name == name))).scalar_one_or_none()
    if agent is None:
        agent = Agent(name=name)
        db.add(agent)
    copied = ("system_prompt", "enabled_tools", "temperature", "max_tokens", "capabilities", "skills",
              "max_tool_calls_per_run", "max_tokens_per_run", "description")
    for column in copied if template else ():
        setattr(agent, column, getattr(template, column))
    await db.flush()
    agent.purpose_id = purpose.id
    agent.llm_provider, agent.llm_model = provider, model
    agent.secondary_provider = agent.secondary_model = agent.fallback_provider = agent.fallback_model = None
    agent.execution_profile = "standard"
    agent.max_tokens_per_day = 300000  # a runaway test stops here
    agent.metadata_ = {KEY: True, "like": like}
    agent.telegram_enabled = agent.whatsapp_enabled = False
    agent.online_notification_enabled = False
    await db.flush()
    forget_ids()
    return agent.id


EVAL_PROVIDER = "-eval"


async def copy_provider(db, name: str, tools: bool = True, context: int | None = None) -> str:
    """The endpoint NAME again, as NAME-eval, with tool calls on: a test may try what production has off,
    without changing it. Register it with PUT /api/llms/{id}; teardown removes the row."""
    from app.models.llm_provider import LLMProvider

    source = (await db.execute(select(LLMProvider).where(LLMProvider.name == name))).scalar_one()
    copy = (await db.execute(select(LLMProvider).where(LLMProvider.name == name + EVAL_PROVIDER))).scalar_one_or_none()
    if copy is None:
        copy = LLMProvider(name=name + EVAL_PROVIDER, provider_type=source.provider_type)
        db.add(copy)
    copy.base_url, copy.api_key_encrypted, copy.is_enabled, copy.is_default = source.base_url, source.api_key_encrypted, True, False
    copy.supports_tool_calling, copy.context_window = tools, context or source.context_window
    await db.flush()
    return copy.id


async def teardown(db) -> dict[str, int]:
    from app.models.agent import Agent
    from app.models.api_key import ApiKey
    from app.models.llm_purpose import LLMPurpose

    from app.core.agent_manager import agent_manager

    ids = list(await eval_ids(db))
    gone = await sweep(db, ids)
    purposes = [p for (p,) in (await db.execute(select(Agent.purpose_id).where(Agent.id.in_(ids)))).all() if p]
    for agent_id in ids:
        if agent_manager.is_running(agent_id):
            await agent_manager.stop_agent(agent_id)
    gone["agents"] = (await db.execute(delete(Agent).where(Agent.id.in_(ids)))).rowcount
    gone["purposes"] = (await db.execute(delete(LLMPurpose).where(LLMPurpose.id.in_(purposes)))).rowcount
    user = await _user(db)
    gone["keys"] = (await db.execute(delete(ApiKey).where(ApiKey.user_id == user.id))).rowcount
    from app.models.llm_provider import LLMProvider

    gone["providers"] = (await db.execute(delete(LLMProvider).where(LLMProvider.name.like("%" + EVAL_PROVIDER)))).rowcount
    forget_ids()
    return gone


async def _main(argv: list[str]) -> None:
    from app.db.session import async_session_factory

    what = argv[0] if argv else ""
    async with async_session_factory() as db:
        if what == "key":
            print(await new_key(db))
        elif what == "agent" and len(argv) >= 4:
            like = argv[argv.index("--like") + 1] if "--like" in argv else None
            print(await make_agent(db, argv[1], argv[2], argv[3], like))
        elif what == "provider" and len(argv) >= 2:
            print(await copy_provider(db, argv[1], context=int(argv[2]) if len(argv) > 2 else None))
        elif what == "sweep":
            print(await sweep(db))
        elif what == "teardown":
            print(await teardown(db))
        else:
            raise SystemExit(__doc__ + "\nUsage: key | agent NAME PROVIDER MODEL [--like AGENT] | provider NAME [CONTEXT] | sweep | teardown")
        await db.commit()


if __name__ == "__main__":
    import asyncio
    import sys

    asyncio.run(_main(sys.argv[1:]))
