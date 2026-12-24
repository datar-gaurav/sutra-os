"""Memory service — three-tier CRUD, semantic search, decay, consolidation, and auto-extraction."""

import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import defer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import evaluation
from app.core.execution_profile import agents_are_private, profile_scope
from app.core.embeddings import embedding_service, same_vector_space
from app.core.job_runner import enqueue
from app.models.memory import Memory, MemoryTier, MemoryType
from app.models.memory_embedding import MemoryEmbedding

logger = logging.getLogger(__name__)

# ── Settings helpers ─────────────────────────────────────────────────────────

def _setting(key: str, fallback):
    """Read a memory setting from runtime config, with fallback."""
    try:
        from app.core.system_settings import sys_settings
        val = sys_settings.get(key)
        return val if val is not None else fallback
    except Exception:
        return fallback


# ── Helpers ──────────────────────────────────────────────────────────────────

_STOPWORDS = frozenset(
    "a an and are as at be but by did do does for from had has have how i in is it its me my of on or "
    "our should so that the their them they this to was we were what when where which who why will "
    "with would you your user".split()
)


CRITICAL_MAX_CHARS = 400
_SEARCHED = 1000  # memories compared per question
_MERGE_BATCH = 20  # memories summarized together


def _keywords(text: str) -> set[str]:
    words = set()
    for w in re.findall(r"[a-z0-9]+(?:'[a-z]+)?", text.lower()):
        w = w.removesuffix("'s")
        if w in _STOPWORDS:
            continue
        # Enough stemming to match plurals ("meetings" / "meeting").
        words.add(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return words


def _keyword_score(query: str, content: str) -> float:
    """Share of the query's meaningful words found in the content."""
    qwords = _keywords(query)
    if not qwords:
        return 0.0
    return len(qwords & _keywords(content)) / len(qwords)


# Both in units of "the gap between average and best similarity". Measured with 100 questions about
# made-up memories of mixed age: what fits has to count much more than what is new.
_KEYWORD_WEIGHT = 0.5
_BONUS = 0.1  # each for recent and for important: decides between memories that fit equally well
_RECENT_DAYS = 30  # after this many days the bonus for being recent is half


def _keyword_scores(query: str, memories: list[Memory]) -> dict[str, float]:
    """Like ``_keyword_score``, but words few memories contain count for more."""
    qwords = _keywords(query)
    if not qwords:
        return {m.id: 0.0 for m in memories}
    words = {m.id: qwords & _keywords(m.content) for m in memories}
    weight = {
        w: math.log(1 + len(memories) / (1 + sum(w in found for found in words.values()))) for w in qwords
    }
    total = sum(weight.values())
    return {mid: sum(weight[w] for w in found) / total for mid, found in words.items()}


def _recency(memory: Memory) -> float:
    created = memory.created_at
    if created is None:
        return 1.0
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return 0.5 ** (max((datetime.now(timezone.utc) - created).total_seconds(), 0) / 86400 / _RECENT_DAYS)


def _similarities(query: list[float], vectors: dict[str, list[float]]) -> dict[str, float]:
    import numpy as np

    if not vectors:
        return {}
    table, q = np.array(list(vectors.values())), np.array(query)
    lengths = np.linalg.norm(table, axis=1) * np.linalg.norm(q)
    found = np.divide(table @ q, lengths, out=np.zeros(len(table)), where=lengths > 0)
    return dict(zip(vectors, found.tolist(), strict=True))


async def score_memories(
    db: AsyncSession, query: str, memories: list[Memory]
) -> list[tuple[float, Memory]]:
    """Score by meaning and keywords together, or by keywords if there are no vectors.

    Callers pass only memories the agent may read; scoring never adds any.
    """
    mode = _setting("memory_search_mode", "hybrid")
    query_vec = None if mode == "keyword" else await embedding_service.aembed(query, kind="query")
    vectors: dict[str, list[float]] = {}
    if query_vec:
        model = embedding_service.identity()
        if embedding_service.mode() == "local":
            rows = await db.execute(
                select(MemoryEmbedding.memory_id, MemoryEmbedding.vector).where(
                    MemoryEmbedding.model == model,
                    MemoryEmbedding.dim == len(query_vec),
                    MemoryEmbedding.memory_id.in_([m.id for m in memories]),
                )
            )
            vectors = {row.memory_id: json.loads(row.vector) for row in rows.all()}
        else:
            for m in memories:
                vec = json.loads(m.embedding) if m.embedding else None
                if vec and same_vector_space(query_vec, model, vec):
                    vectors[m.id] = vec

    sims = _similarities(query_vec, vectors) if vectors else {}
    words = _keyword_scores(query, memories)
    # A memory saved moments ago may not have a vector yet. Place it on the same
    # scale: average for this query, up to the best match if its keywords fit.
    middle = sum(sims.values()) / len(sims) if sims else 0.0
    spread = max(max(sims.values()) - middle, 0.05) if sims else 1.0
    weight = _KEYWORD_WEIGHT if mode == "hybrid" else 0.0

    scored: list[tuple[float, Memory]] = []
    for m in memories:
        if m.id in sims:
            fits = sims[m.id] + weight * spread * words[m.id]
        else:
            fits = middle + spread * words[m.id]
        scored.append((fits + _BONUS * spread * (_recency(m) + m.importance_score), m))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


_ORIGIN = {
    "user": "the user said so",
    "auto": "noted from a conversation",
    "agent": "saved by an agent",
    "shared": "shared by another agent",
    "consolidation": "summary of older memories",
}


def origin(memory: Memory) -> str:
    """Where a memory is from, and since when: "noted from a conversation, 3 Dec 2026"."""
    said = _ORIGIN.get(memory.source, memory.source)
    return f"{said}, {memory.created_at:%-d %b %Y}" if memory.created_at else said


MEMORY_NOTE = ("The closest matches, with their origin. Some may not fit the question: leave those out. "
               "If two disagree, the newer one holds. If none answers it, say that you don't know.")


def calculate_decay_score(memory: Memory) -> float:
    """
    Score = base_importance * recency_factor * frequency_factor

    recency_factor: exponential decay, half-life = 7 days
    frequency_factor: log(access_count + 1)

    Core memories always have decay_score = 1.0.
    """
    if memory.tier == MemoryTier.core.value or memory.is_critical:
        return 1.0

    now = datetime.now(timezone.utc)
    last_access = memory.last_accessed_at or memory.created_at
    if last_access.tzinfo is None:
        last_access = last_access.replace(tzinfo=timezone.utc)

    days_since = max((now - last_access).total_seconds() / 86400, 0)
    half_life = _setting("memory_decay_half_life_days", 7)
    recency = 0.5 ** (days_since / half_life)
    frequency = math.log10(memory.access_count + 1) + 0.1  # min 0.1
    frequency = min(frequency, 2.0)  # cap at 2.0

    return memory.importance_score * recency * frequency


# ── Memory Service ───────────────────────────────────────────────────────────

class MemoryService:

    # ── CRUD ─────────────────────────────────────────────────────────────────

    async def save(
        self,
        db: AsyncSession,
        content: str,
        agent_id: str | None = None,
        memory_type: MemoryType = MemoryType.fact,
        importance_score: float = 0.5,
        tier: MemoryTier = MemoryTier.recall,
        source: str = "auto",
        project_id: str | None = None,
        conversation_id: str | None = None,
    ) -> Memory:
        agent_id, evaluating = await evaluation.owner(db, agent_id)
        if evaluating:  # a test's memory stays with its agent, outside every project
            project_id = None
        # Local vectors are added in the background, so saving never waits for them.
        local = embedding_service.mode() == "local"
        embedding = None if local else await embedding_service.aembed(content)
        memory = Memory(
            agent_id=agent_id,
            type=memory_type,
            content=content,
            embedding=json.dumps(embedding) if embedding else None,
            importance_score=max(0.0, min(1.0, importance_score)),
            tier=tier.value if isinstance(tier, MemoryTier) else tier,
            source=source,
            decay_score=1.0,
            project_id=project_id,
            conversation_id=conversation_id,
        )
        db.add(memory)
        await db.flush()
        await db.refresh(memory)
        if local:
            await enqueue(db, "embed_memories", {}, unique=True)
        logger.debug(f"Saved {tier} memory ({memory_type}) for agent={agent_id} project={project_id}: {content[:60]}")
        return memory

    async def update_content(
        self, db: AsyncSession, memory_id: str, new_content: str
    ) -> Memory | None:
        """Update a memory's content and re-embed."""
        memory = await db.get(Memory, memory_id)
        if not memory or memory.is_deleted or await evaluation.keep_out(db, memory):
            return None
        memory.content = new_content
        await db.execute(delete(MemoryEmbedding).where(MemoryEmbedding.memory_id == memory_id))
        if embedding_service.mode() == "local":
            memory.embedding = None
            await enqueue(db, "embed_memories", {}, unique=True)
        else:
            embedding = await embedding_service.aembed(new_content)
            memory.embedding = json.dumps(embedding) if embedding else None
        memory.decay_score = calculate_decay_score(memory)
        await db.flush()
        return memory

    async def forget(
        self, db: AsyncSession, memory_id: str, reason: str = "agent_requested"
    ) -> bool:
        """Soft-delete a memory with a reason."""
        memory = await db.get(Memory, memory_id)
        if not memory or await evaluation.keep_out(db, memory):
            return False
        memory.is_deleted = True
        memory.deleted_reason = reason
        await db.flush()
        logger.debug(f"Forgot memory {memory_id}: {reason}")
        return True

    async def promote(
        self, db: AsyncSession, memory_id: str, target_tier: MemoryTier
    ) -> Memory | None:
        """Move a memory to a different tier."""
        memory = await db.get(Memory, memory_id)
        if not memory or memory.is_deleted or await evaluation.keep_out(db, memory):
            return None
        old_tier = memory.tier
        memory.tier = target_tier.value if isinstance(target_tier, MemoryTier) else target_tier
        if target_tier == MemoryTier.core:
            memory.decay_score = 1.0  # Core memories don't decay
        else:
            memory.decay_score = calculate_decay_score(memory)
        logger.debug(f"Promoted memory {memory_id}: {old_tier} → {memory.tier}")
        await db.flush()
        return memory

    async def delete(self, db: AsyncSession, memory_id: str) -> bool:
        memory = await db.get(Memory, memory_id)
        if not memory or await evaluation.keep_out(db, memory):
            return False
        await db.delete(memory)
        return True

    # ── Critical memories ────────────────────────────────────────────────────

    async def set_critical(self, db: AsyncSession, memory: Memory, critical: bool) -> Memory:
        """Mark or unmark a memory. Only call this on the user's own request.

        Raises ValueError where it couldn't be honoured: all critical memories go
        into every prompt, so their number and length are limited.
        """
        if await evaluation.keep_out(db, memory):
            raise ValueError("a test can't change this memory")
        if critical and not memory.is_critical:
            if len(memory.content) > CRITICAL_MAX_CHARS:
                raise ValueError(f"a critical memory can have at most {CRITICAL_MAX_CHARS} characters")
            limit = _setting("memory_critical_limit", 20)
            owner = Memory.agent_id == memory.agent_id if memory.agent_id else Memory.agent_id.is_(None)
            count = await db.scalar(
                select(func.count()).select_from(Memory).where(
                    owner, Memory.is_critical.is_(True), Memory.is_deleted.is_(False)
                )
            )
            if count >= limit:
                raise ValueError(f"there are already {count} critical memories (limit {limit})")
        memory.is_critical = critical
        memory.decay_score = calculate_decay_score(memory)
        await db.flush()
        return memory

    async def get_critical(
        self, db: AsyncSession, agent_id: str, project_id: str | None = None
    ) -> list[Memory]:
        """Every critical memory this agent may read: its own and shared ones."""
        if inside := evaluation.current():
            agent_id, project_id = inside, None
        in_project = Memory.project_id.is_(None)
        if project_id:
            in_project = or_(in_project, Memory.project_id == project_id)
        owner = Memory.agent_id == agent_id
        if not evaluation.current():
            owner = or_(owner, Memory.agent_id.is_(None))
        result = await db.execute(
            select(Memory).where(
                owner,
                in_project,
                Memory.is_critical.is_(True),
                Memory.is_deleted.is_(False),
            ).order_by(Memory.created_at)
        )
        return result.scalars().all()

    async def find_own(self, db: AsyncSession, agent_id: str, ref: str) -> Memory | None:
        """The agent's own memory with this ID, or with this unique start of at least 8 characters."""
        if len(ref) < 8:
            return None
        agent_id = evaluation.current() or agent_id
        rows = await db.execute(
            select(Memory).where(
                Memory.agent_id == agent_id,
                Memory.is_deleted.is_(False),
                Memory.id.startswith(ref, autoescape=True),
            ).limit(2)
        )
        found = rows.scalars().all()
        return found[0] if len(found) == 1 else None

    # ── Tier-based retrieval ─────────────────────────────────────────────────

    async def get_core_memories(
        self, db: AsyncSession, agent_id: str
    ) -> list[Memory]:
        """Get all core (Tier 1) memories for an agent. Always injected into context."""
        agent_id = evaluation.current() or agent_id
        result = await db.execute(
            select(Memory).where(
                Memory.agent_id == agent_id,
                Memory.tier == MemoryTier.core.value,
                Memory.is_deleted == False,
            ).order_by(Memory.importance_score.desc())
        )
        return result.scalars().all()

    async def get_by_tier(
        self, db: AsyncSession, agent_id: str, tier: MemoryTier, limit: int = 50
    ) -> list[Memory]:
        """Get memories for an agent in a specific tier."""
        agent_id = evaluation.current() or agent_id
        result = await db.execute(
            select(Memory).where(
                Memory.agent_id == agent_id,
                Memory.tier == tier.value,
                Memory.is_deleted == False,
            ).order_by(Memory.decay_score.desc()).limit(limit)
        )
        return result.scalars().all()

    # ── Search ───────────────────────────────────────────────────────────────

    async def search(
        self,
        db: AsyncSession,
        query: str,
        agent_id: str | None = None,
        limit: int = 5,
        include_shared: bool = True,
        tier: MemoryTier | None = None,
        project_id: str | None = None,
    ) -> list[Memory]:
        """Return the memories that fit best by meaning and words; being recent or important decides between close ones."""
        if inside := evaluation.current():
            agent_id, include_shared, project_id = inside, False, None
        stmt = select(Memory).where(Memory.is_deleted == False)

        if agent_id:
            if include_shared:
                stmt = stmt.where(
                    or_(Memory.agent_id == agent_id, Memory.agent_id.is_(None))
                )
            else:
                stmt = stmt.where(Memory.agent_id == agent_id)
        else:
            stmt = stmt.where(Memory.agent_id.is_(None))

        # Filter by project (None = unscoped memories only)
        if project_id:
            stmt = stmt.where(
                or_(Memory.project_id == project_id, Memory.project_id.is_(None))
            )
        else:
            stmt = stmt.where(Memory.project_id.is_(None))

        if tier:
            tier_val = tier.value if isinstance(tier, MemoryTier) else tier
            stmt = stmt.where(Memory.tier == tier_val)

        # Enough for years of use; beyond it, what has faded most is left out.
        stmt = stmt.options(defer(Memory.embedding)) if embedding_service.mode() == "local" else stmt
        stmt = stmt.order_by(Memory.is_critical.desc(), Memory.decay_score.desc()).limit(_SEARCHED)

        result = await db.execute(stmt)
        memories = result.scalars().all()
        if not memories:
            return []

        scored = await score_memories(db, query, list(memories))
        top = [m for _, m in scored[:limit]]

        # Update access stats
        now = datetime.now(timezone.utc)
        for m in top:
            m.access_count += 1
            m.last_accessed_at = now
            m.decay_score = calculate_decay_score(m)

        return top

    # ── Listing ──────────────────────────────────────────────────────────────

    async def list_all(
        self,
        db: AsyncSession,
        agent_id: str | None = None,
        include_shared: bool = False,
        memory_type: MemoryType | None = None,
        tier: MemoryTier | None = None,
        limit: int = 200,
    ) -> list[Memory]:
        if inside := evaluation.current():
            agent_id, include_shared = inside, False
        stmt = select(Memory).where(
            Memory.is_deleted == False
        ).order_by(Memory.created_at.desc()).limit(limit)

        if agent_id is not None:
            if include_shared:
                stmt = stmt.where(
                    or_(Memory.agent_id == agent_id, Memory.agent_id.is_(None))
                )
            else:
                stmt = stmt.where(Memory.agent_id == agent_id)
        else:
            stmt = stmt.where(Memory.agent_id.is_(None))

        if memory_type:
            stmt = stmt.where(Memory.type == memory_type)
        if tier:
            tier_val = tier.value if isinstance(tier, MemoryTier) else tier
            stmt = stmt.where(Memory.tier == tier_val)

        result = await db.execute(stmt)
        return result.scalars().all()

    # ── Maintenance ──────────────────────────────────────────────────────────

    async def maintain(
        self, db: AsyncSession, dry_run: bool = False, auto_delete: bool | None = None
    ) -> dict:
        """Update decay scores, archive faded memories and, only if enabled, merge or delete old ones.

        Commits as it goes, so one failed summary loses nothing else. A dry run
        changes nothing; its ``plan`` shows what would happen with deletion on.
        Critical and core memories are never touched.
        """
        if auto_delete is None:
            auto_delete = bool(_setting("memory_auto_delete_enabled", False))
        now = datetime.now(timezone.utc)
        faded = _setting("memory_consolidation_decay_threshold", 0.1)
        merge_before = now - timedelta(days=_setting("memory_consolidation_age_days", 14))
        delete_before = now - timedelta(days=_setting("memory_archival_delete_days", 90))

        result = await db.execute(
            select(Memory).options(defer(Memory.embedding)).where(
                Memory.tier != MemoryTier.core.value,
                Memory.is_critical.is_(False),
                Memory.is_deleted.is_(False),
            ).order_by(Memory.created_at)
        )
        memories = result.scalars().all()
        groups: dict[tuple[str | None, str | None], list[Memory]] = {}
        expired: list[Memory] = []
        decayed = 0
        for m in memories:
            score = calculate_decay_score(m)
            if abs(score - m.decay_score) > 0.01:
                decayed += 1
                if not dry_run:
                    m.decay_score = score
            if m.tier == MemoryTier.recall.value and score < faded and m.created_at < merge_before:
                # Never merge across agents or projects: each is its own scope.
                groups.setdefault((m.agent_id, m.project_id), []).append(m)
            elif m.tier == MemoryTier.archival.value and score < 0.01 and m.created_at < delete_before:
                expired.append(m)

        archive = [g[0] for g in groups.values() if len(g) == 1]
        merges = {
            (*scope, n): group[n:n + _MERGE_BATCH]
            for scope, group in groups.items() if len(group) > 1
            for n in range(0, len(group), _MERGE_BATCH)
        }
        report = {
            "dry_run": dry_run,
            "auto_delete": auto_delete,
            "decay_updated": decayed,
            "archived": len(archive),
            "merged": 0,
            "deleted": 0,
            "skipped": 0,
            "plan": {
                "archive": [m.id for m in archive],
                "merge": [
                    {"agent_id": a, "project_id": p, "memory_ids": [m.id for m in batch]}
                    for (a, p, _), batch in merges.items()
                ],
                "delete": [m.id for m in expired],
            },
        }
        if dry_run:
            return report

        for m in archive:
            m.tier = MemoryTier.archival.value
        if auto_delete:
            for m in expired:
                m.is_deleted = True
                m.deleted_reason = "expired"
            report["deleted"] = len(expired)
        await db.commit()

        if auto_delete:
            for (agent_id, project_id, _), batch in merges.items():
                merged = await self._merge(db, agent_id, project_id, batch)
                report["merged"] += merged
                report["skipped"] += len(batch) - merged
        logger.info("Memory maintenance: %s", {k: v for k, v in report.items() if k != "plan"})
        return report

    async def _merge(
        self, db: AsyncSession, agent_id: str | None, project_id: str | None, batch: list[Memory]
    ) -> int:
        """Replace a batch with one summary. Returns how many were replaced (0 or all)."""
        if len(batch) < 2:
            return 0
        before = {m.id: m.content for m in batch}
        # Shared memories (agent_id None) count as private if any agent is.
        private = await agents_are_private(db, [agent_id] if agent_id else None)
        await db.commit()  # no connection is held while the model works
        with profile_scope(private):
            summary = await self._summarize_memories(batch)
        if not summary:
            return 0  # never delete what wasn't summarized
        rows = await db.execute(
            select(Memory).where(Memory.id.in_(before)).with_for_update()
            .execution_options(populate_existing=True)
        )
        current = rows.scalars().all()
        if len(current) != len(before) or any(
            m.is_deleted or m.is_critical or m.tier == MemoryTier.core.value or m.content != before[m.id]
            for m in current
        ):
            await db.commit()  # releases the locks; someone changed one meanwhile
            return 0
        merged = await self.save(
            db=db, content=summary, agent_id=agent_id, memory_type=MemoryType.episode,
            importance_score=0.4, tier=MemoryTier.archival, source="consolidation", project_id=project_id,
        )
        merged.consolidated_from = list(before)
        for m in current:
            m.is_deleted = True
            m.deleted_reason = "consolidated"
        await db.commit()
        return len(current)

    async def _summarize_memories(self, memories: list[Memory]) -> str | None:
        """LLM-summarize a batch of memories into a single consolidated memory."""
        try:
            from app.core.execution_profile import background_model
            from app.core.llm_registry import llm_registry
            from langchain_core.messages import HumanMessage

            content_list = "\n".join(f"- [{m.type}] {m.content}" for m in memories)
            prompt = (
                "Consolidate these memories into a single concise summary (2-4 sentences). "
                "Preserve key facts, decisions, and outcomes. Drop redundancies.\n\n"
                f"{content_list}"
            )

            provider, model = background_model("groq", "openai/gpt-oss-20b")
            llm = llm_registry.get_chat_model(provider=provider, model=model)
            response = await llm.ainvoke([HumanMessage(content=prompt)])
            return response.content.strip() if hasattr(response, "content") else str(response)
        except Exception as e:
            logger.info("Memories not merged, summary failed: %s", type(e).__name__)
            return None  # the originals are kept

    # ── Auto-extract ─────────────────────────────────────────────────────────

    async def auto_extract(
        self,
        db: AsyncSession,
        agent_id: str,
        user_message: str,
        assistant_response: str,
        llm_provider: str,
        llm_model: str,
    ) -> list[Memory]:
        """Extract key facts from a conversation exchange using the LLM."""
        if len(assistant_response) < 80:
            return []

        try:
            from app.core.llm_registry import llm_registry
            from langchain_core.messages import HumanMessage

            llm = llm_registry.get_chat_model(
                provider=llm_provider, model=llm_model, temperature=0.1
            )

            prompt = (
                "Extract 0–2 important facts, preferences, or decisions from this exchange "
                "worth remembering for future conversations.\n\n"
                f"User: {user_message[:500]}\n"
                f"Assistant: {assistant_response[:1000]}\n\n"
                "Output ONLY a JSON array of strings. If nothing important, return [].\n"
                'Example: ["User prefers concise answers", "Project deadline is April 2025"]'
            )

            response = await llm.ainvoke([HumanMessage(content=prompt)])
            raw = response.content.strip()

            match = re.search(r"\[.*?\]", raw, re.DOTALL)
            if not match:
                return []

            facts: list = json.loads(match.group())
            saved = []
            for fact in facts[:2]:
                if isinstance(fact, str) and len(fact) > 15:
                    m = await self.save(
                        db=db,
                        content=fact,
                        agent_id=agent_id,
                        memory_type=MemoryType.episode,
                        importance_score=0.55,
                        tier=MemoryTier.recall,
                        source="auto",
                    )
                    saved.append(m)
            return saved

        except Exception as e:
            logger.debug(f"Auto-extract memories failed: {e}")
            return []

    # ── Cross-agent knowledge sharing ────────────────────────────────────────

    async def share_knowledge(
        self, db: AsyncSession, source_agent_id: str, content: str,
        target_agent_ids: list[str] | None = None,
    ) -> int:
        """
        Share a piece of knowledge from one agent to others.
        If target_agent_ids is None, shares org-wide (agent_id=None).
        """
        shared = 0
        if target_agent_ids is None:
            # Org-wide shared memory
            await self.save(
                db=db, content=content, agent_id=None,
                memory_type=MemoryType.fact, importance_score=0.6,
                tier=MemoryTier.recall, source="shared",
            )
            shared = 1
        else:
            for target_id in target_agent_ids:
                if target_id != source_agent_id:
                    await self.save(
                        db=db, content=content, agent_id=target_id,
                        memory_type=MemoryType.fact, importance_score=0.5,
                        tier=MemoryTier.recall, source="shared",
                    )
                    shared += 1
        return shared


memory_service = MemoryService()
