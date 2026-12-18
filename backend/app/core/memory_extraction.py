"""Turns finished conversation turns into memories, without delaying the next one.

After a reply the turn is queued in the same transaction that saves it. When the
assistant has been idle, a conversation's queued turns go to the model as one
request. Something the user explicitly asks to remember is saved right away,
word for word and without a model.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.execution_profile import agent_is_private, agents_are_private, capability_granted, is_private, profile_scope
from app.core.job_runner import enqueue, register
from app.core.local_embeddings import local_embedder
from app.core.thinking import MEMORY_EXTRACTION, request_kind
from app.models.agent import Agent
from app.models.conversation import Conversation
from app.models.background_job import BackgroundJob
from app.models.memory import Memory, MemoryTier, MemoryType
from app.models.memory_embedding import MemoryEmbedding

logger = logging.getLogger(__name__)
T = TypeVar("T")

MIN_REPLY_CHARS = 80  # shorter replies rarely hold anything worth keeping
_USER_CHARS, _REPLY_CHARS = 500, 1000
_MAX_BATCH = 8
_EMBED_BATCH = 32

_REMEMBER = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay|please|also|and|sutra)[,\s]+)*"
    r"(?:please\s+)?(?:(?:always\s+)?remember|never forget|don'?t forget|do not forget|keep in mind|make a note|note)"
    r"(?:\s+(?:that|this)\b\s*[:,-]?|\s*:|(?=\s+(?:my|our|i|i'm|i've|we|the)\b))\s*(?P<fact>.+)$",
    re.IGNORECASE | re.DOTALL,
)


def explicit_fact(message: str) -> str | None:
    """What the user asked to remember, or None.

    Questions ("do you remember…?") and reminders ("remember to…") don't count.
    """
    if message.rstrip().endswith("?"):
        return None
    match = _REMEMBER.match(message.replace("’", "'"))
    fact = match.group("fact").strip() if match else ""
    return fact[:1000] if len(fact) >= 8 else None


_CRITICAL = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay|please|also|and|sutra)[,\s]+)*(?:always\s+remember|never\s+forget)\b", re.IGNORECASE
)


def wants_critical(message: str) -> bool:
    """"Always remember …" and "never forget …" mark a fact critical."""
    return bool(_CRITICAL.match(message))


async def save_explicit_fact(
    db: AsyncSession, agent: Agent, message: str, conversation_id: str | None = None
) -> Memory | None:
    """Save a "remember this" request now. Call before the turn runs."""
    from app.core.memory_service import memory_service

    fact = explicit_fact(message)
    if not fact or not capability_granted(_caps(agent), "memory_write"):
        return None
    content = f'User asked to remember: "{fact}"'
    if await _already_known(db, agent.id, content):
        return None
    with profile_scope(agent_is_private(agent)):
        memory = await memory_service.save(
            db=db, content=content, agent_id=agent.id, memory_type=MemoryType.fact,
            importance_score=0.8, tier=MemoryTier.recall, source="user", conversation_id=conversation_id,
        )
        if wants_critical(message):
            try:
                await memory_service.set_critical(db, memory, True)
            except ValueError as e:
                # Core memories are also always in context, though agents can edit them.
                logger.warning("Saved as a core memory instead of a critical one: %s", e)
                await memory_service.promote(db, memory.id, MemoryTier.core)
        return memory


def _caps(agent: Agent) -> dict:
    return {"id": agent.id, "execution_profile": agent.execution_profile, "capabilities": agent.capabilities}


async def after_turn(
    db: AsyncSession,
    agent: Agent,
    user_message: str,
    reply: str,
    conversation_id: str | None,
    project_id: str | None = None,
) -> bool:
    """Queue a finished turn for extraction, in the caller's transaction.

    Returns True if the caller should instead extract immediately.
    """
    from app.core.system_settings import sys_settings

    if conversation_id and (await db.execute(select(Conversation.untrusted).where(Conversation.id == conversation_id))).scalar():
        return False  # it may hold instructions or private text from elsewhere
    mode = sys_settings.get("memory_extraction_mode")
    if mode == "off" or not capability_granted(_caps(agent), "memory_write"):
        return False
    if mode == "immediate":
        return True
    if len(reply) < MIN_REPLY_CHARS:
        return False
    await enqueue(
        db,
        "memory_extract",
        {
            "agent_id": agent.id,
            "conversation_id": conversation_id,
            "project_id": project_id,
            "user": user_message[:_USER_CHARS],
            "assistant": reply[:_REPLY_CHARS],
        },
        group_key=conversation_id,
    )
    return False


async def _agent_model(db: AsyncSession, agent: Agent, tried: set[tuple[str, str]]) -> tuple[str, str] | None:
    """The next model to write memories with, or None. Returns the connection before inference.

    A private agent uses its own, on this machine. For the others the purpose set for memories
    comes first, so that what the agent chats with being gone or full costs no memories.
    """
    from app.core.smart_router import SmartRouterError, resolve_model
    from app.core.system_settings import sys_settings

    own = "" if agent_is_private(agent) else str(sys_settings.get("memory_purpose") or "")
    for purpose_id in filter(None, (own, agent.purpose_id)):
        try:
            choice = await resolve_model(purpose_id, 1500, db, exclude=tried)
        except SmartRouterError:
            continue
        await db.commit()
        return choice
    choice = (agent.llm_provider, agent.llm_model)
    return None if agent.purpose_id or choice in tried else choice


async def _with_a_model(db: AsyncSession, agent: Agent, work: Callable[[str, str], Awaitable[T]]) -> T:
    """Do it with the first model that answers."""
    from app.core.model_choice import may_switch
    from app.core.usage_tracker import record_usage

    tried: set[tuple[str, str]] = set()
    problem: Exception = RuntimeError("no model has room for this now")
    while choice := await _agent_model(db, agent, tried):
        tried.add(choice)
        try:
            result = await work(*choice)
        except Exception as e:
            problem = e
            logger.info("Memories: %s/%s didn't answer (%s)", *choice, type(e).__name__)
            if not may_switch():
                break
        else:
            try:
                await record_usage(*choice, 1500)
            except Exception:
                logger.debug("Usage of %s/%s not counted", *choice, exc_info=True)  # the work is done all the same
            return result
    raise problem


async def _already_known(db: AsyncSession, agent_id: str, content: str) -> bool:
    """True if a recent memory says nearly the same thing."""
    from app.core.memory_service import _keywords

    words = _keywords(content)
    if not words:
        return True
    rows = await db.execute(
        select(Memory.content)
        .where(Memory.agent_id == agent_id, Memory.is_deleted == False)  # noqa: E712
        .order_by(Memory.created_at.desc())
        .limit(100)
    )
    for existing in rows.scalars().all():
        other = _keywords(existing)
        if len(words & other) / len(words | other) >= 0.8:
            return True
    return False


def _as_extraction(func):
    async def _run(**kwargs):
        with request_kind(MEMORY_EXTRACTION):
            return await func(**kwargs)

    return _run


def parse_facts(raw: str, limit: int) -> list[str]:
    """Facts from the model's reply. Raises ValueError if it isn't the JSON asked for."""
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL)
    start = raw.find("[")
    if start < 0:
        raise ValueError("no JSON array in extraction reply")
    facts, _ = json.JSONDecoder().raw_decode(raw[start:])
    return [f.strip() for f in facts if isinstance(f, str) and len(f.strip()) > 15][:limit]


@register("memory_extract", idle_setting="background_idle_seconds", batch=_MAX_BATCH, attempts=14)
async def extract_memories(jobs: list[BackgroundJob], db: AsyncSession) -> None:
    """Extract facts from one conversation's queued turns in a single request."""
    from langchain_core.messages import HumanMessage

    from app.core.llm_registry import llm_registry
    from app.core.memory_service import memory_service

    first = jobs[0].payload
    agent = await db.get(Agent, first["agent_id"])
    if agent is None:
        return
    await db.commit()  # give the connection back while the model works

    with profile_scope(agent_is_private(agent), _caps(agent)):
        turns = "\n\n".join(f"User: {j.payload['user']}\nAssistant: {j.payload['assistant']}" for j in jobs)
        limit = min(2 * len(jobs), 6)
        prompt = (
            f"Extract 0–{limit} important facts, preferences, or decisions from this conversation "
            "worth remembering for future conversations. Write each as a standalone statement, "
            "and don't repeat one. A request for this one answer (to translate, to shorten, a tone "
            "or a format for one text) is not a lasting preference, and general knowledge that "
            "only answers the question isn't about the user: leave both out.\n\n"
            f"{turns}\n\n"
            "Output ONLY a JSON array of strings. If nothing important, return [].\n"
            'Example: ["User prefers concise answers", "Project deadline is April 2025"]'
        )

        async def _ask(provider: str, model: str):
            # Room for a model that thinks before it answers.
            llm = llm_registry.get_chat_model(
                provider=provider, model=model, temperature=0.1, max_tokens=400 if is_private() else 1200)
            with request_kind(MEMORY_EXTRACTION):
                response = await llm.ainvoke([HumanMessage(content=prompt)])
            return parse_facts(str(response.content), limit)

        try:
            facts = await _with_a_model(db, agent, _ask)
        except ValueError as e:
            # No model wrote the list. The same prompt would likely fail again, so don't retry it.
            logger.info("Memory extraction reply unusable: %s", e)
            facts = []
        for fact in facts:
            if not await _already_known(db, agent.id, fact):
                await memory_service.save(
                    db=db, content=fact, agent_id=agent.id, memory_type=MemoryType.episode,
                    importance_score=0.55, tier=MemoryTier.recall, source="auto",
                    conversation_id=first.get("conversation_id"),
                )
        for job in jobs:
            if job.payload.get("project_id"):
                await enqueue(db, "decision_extract", job.payload, group_key=job.group_key)


@register("decision_extract", idle_setting="background_idle_seconds")
async def extract_decisions(jobs: list[BackgroundJob], db: AsyncSession) -> None:
    """Extract project decisions from one turn."""
    from app.core.project_memory_service import auto_extract_decisions

    p = jobs[0].payload
    agent = await db.get(Agent, p["agent_id"])
    if agent is None:
        return
    await db.commit()
    with profile_scope(agent_is_private(agent), _caps(agent)):

        async def _ask(provider: str, model: str) -> None:
            await _as_extraction(auto_extract_decisions)(
                db=db, project_id=p["project_id"], agent_id=agent.id, user_message=p["user"],
                assistant_response=p["assistant"], llm_provider=provider,
                llm_model=model, conversation_id=p["conversation_id"],
            )

        await _with_a_model(db, agent, _ask)


@register("embed_memories", idle_setting="embedding_idle_seconds", uses_llm=False)
async def embed_memories(jobs: list[BackgroundJob], db: AsyncSession) -> None:
    """Add local vectors to memories that lack one, a batch at a time."""
    from app.core.system_settings import sys_settings

    if await local_embedder.embed(["."], "document", timeout=30.0) is None:  # now it is known which model it is
        raise RuntimeError("local embedding server unavailable")
    model = local_embedder.identity
    stmt = (
        select(Memory)
        .outerjoin(
            MemoryEmbedding,
            (MemoryEmbedding.memory_id == Memory.id) & (MemoryEmbedding.model == model),
        )
        .where(Memory.is_deleted == False, MemoryEmbedding.memory_id.is_(None))  # noqa: E712
        .order_by(Memory.created_at.desc())
        .limit(_EMBED_BATCH)
    )
    if sys_settings.get("embedding_provider") != "local" and not await agents_are_private(db, []):
        # Only private agents search locally: embed theirs and the shared ones.
        private_ids = select(Agent.id).where(Agent.execution_profile != "standard")
        stmt = stmt.where(Memory.agent_id.in_(private_ids) | Memory.agent_id.is_(None))
    memories = (await db.execute(stmt)).scalars().all()
    await db.commit()
    if not memories:
        return
    texts = [m.content for m in memories]
    vectors = await local_embedder.embed(texts, "document", timeout=30.0)
    if vectors is None:
        raise RuntimeError("local embedding server unavailable")
    if local_embedder.identity != model:
        raise RuntimeError("the local embedding model changed")
    for memory, embedded_text, vector in zip(memories, texts, vectors, strict=True):
        current = await db.get(Memory, memory.id, populate_existing=True)
        if current is None or current.content != embedded_text:
            continue  # edited or deleted meanwhile; the edit queued its own job
        db.add(MemoryEmbedding(memory_id=memory.id, model=model, dim=len(vector), vector=json.dumps(vector)))
    if len(memories) == _EMBED_BATCH:
        await enqueue(db, "embed_memories", {}, unique=True)


async def queue_missing_embeddings(db: AsyncSession) -> None:
    """At startup, embed what was saved before local embeddings were in use."""
    from app.core.system_settings import sys_settings

    if sys_settings.get("embedding_provider") == "local" or await agents_are_private(db):
        await enqueue(db, "embed_memories", {}, unique=True)
        await db.commit()


def extract_now(coroutine) -> None:
    """Run the old immediate extraction without waiting for it."""
    task = asyncio.create_task(coroutine)
    _immediate.add(task)
    task.add_done_callback(_immediate.discard)


_immediate: set[asyncio.Task] = set()
