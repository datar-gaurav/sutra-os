"""Counts for the authorization dashboard: per day, tool and class, how often each outcome happened.

Only a tool's name, its class and the outcome are kept. Arguments and targets are private, and so
is a name that a model made up, so ``count`` takes neither.

  allowed    ran: it only reads, is a note, or its approval was just used
  audited    ran, but would have needed approval (audit mode)
  asked      a person was asked
  approved / rejected / expired    what became of the question
  refused    not run, without asking anyone
  unknown    started, and nobody knows whether it took effect
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import date, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from app.db.session import async_session_factory
from app.models.authorization import GateCount

logger = logging.getLogger(__name__)

OUTCOMES = ("allowed", "audited", "asked", "approved", "rejected", "expired", "refused", "unknown")
KEEP_DAYS = 90
_DELAY = 1.0

_waiting: Counter[tuple[date, str, str, str]] = Counter()
_task: asyncio.Task | None = None


def count(tool: str, kind: str, outcome: str) -> None:
    """Never fails and never waits: an action doesn't depend on its statistics."""
    global _task
    assert outcome in OUTCOMES
    _waiting[date.today(), tool[:200], kind, outcome] += 1
    if _task is None or _task.done():
        try:
            _task = asyncio.get_running_loop().create_task(_later())
        except RuntimeError:
            pass  # no loop here; the next count saves this one too


async def _later() -> None:
    await asyncio.sleep(_DELAY)
    await flush()


async def flush() -> None:
    batch = dict(_waiting)
    _waiting.clear()
    if not batch:
        return
    # Always in the same order, so that two processes can't block each other.
    rows = [{"day": d, "tool": t, "kind": k, "outcome": o, "n": n} for (d, t, k, o), n in sorted(batch.items())]
    try:
        async with async_session_factory() as db:
            new = insert(GateCount).values(rows)
            await db.execute(new.on_conflict_do_update(
                index_elements=["day", "tool", "kind", "outcome"], set_={"n": GateCount.n + new.excluded.n}))
            await db.execute(delete(GateCount).where(GateCount.day < date.today() - timedelta(days=KEEP_DAYS)))
            await db.commit()
    except Exception as e:
        _waiting.update(batch)
        logger.warning("Authorization counts not saved yet: %s", type(e).__name__)


async def summary(days: int) -> list[dict]:
    await flush()
    async with async_session_factory() as db:
        rows = await db.execute(
            select(GateCount.tool, GateCount.kind, GateCount.outcome, func.sum(GateCount.n))
            .where(GateCount.day > date.today() - timedelta(days=days))
            .group_by(GateCount.tool, GateCount.kind, GateCount.outcome))
        tools: dict[tuple[str, str], dict] = {}
        for tool, kind, outcome, n in rows:
            entry = tools.setdefault((tool, kind), {"tool": tool, "kind": kind, **dict.fromkeys(OUTCOMES, 0)})
            entry[outcome] = int(n)
    return sorted(tools.values(), key=lambda t: (-sum(t[o] for o in OUTCOMES if o != "allowed"), t["tool"]))
