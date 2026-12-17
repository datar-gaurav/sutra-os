"""Times when the assistant was being tested. What began then doesn't count in any statistic.

A test can't be told from the real thing by looking at it: a refused approval is a refused approval.
So whoever tests says when, on this machine:

    docker compose exec backend python -m app.core.proactive.trials begin "approval test"
    docker compose exec backend python -m app.core.proactive.trials end

A trial ends by itself after four hours. The person's own work at that time doesn't count either.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, exists, select, update

from app.models.proactive import Trial

LONGEST = timedelta(hours=4)


def real(*columns: Any) -> Any:
    """SQL condition: none of these times was in a trial."""
    return and_(*(~exists().where(Trial.began_at <= c, c < Trial.ended_at) for c in columns))


async def begin(db: Any, note: str, now: datetime | None = None) -> Trial:
    now = now or datetime.now(timezone.utc)
    await end(db, now)
    trial = Trial(note=note[:100], began_at=now, ended_at=now + LONGEST)
    db.add(trial)
    await db.flush()
    return trial


async def end(db: Any, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    await db.execute(update(Trial).where(Trial.began_at <= now, Trial.ended_at > now).values(ended_at=now))


async def listed(db: Any) -> list[dict]:
    rows = (await db.execute(select(Trial).order_by(Trial.began_at))).scalars()
    return [{"note": t.note, "from": t.began_at, "to": t.ended_at} for t in rows]


async def _main(words: list[str]) -> None:
    from app.db.session import async_session_factory

    async with async_session_factory() as db:
        if words[:1] == ["begin"] and len(words) == 2:
            await begin(db, words[1])
        elif words == ["end"]:
            await end(db)
        elif words[:1] == ["add"] and len(words) == 4:  # a trial that is over: add <from> <to> <note>, times with an offset
            began, ended = (datetime.fromisoformat(w) for w in words[1:3])
            if not began.tzinfo or not ended.tzinfo or ended <= began:
                raise SystemExit("Give both times with an offset, the earlier one first.")
            db.add(Trial(note=words[3][:100], began_at=began, ended_at=ended))
        elif words != ["list"]:
            raise SystemExit(__doc__)
        await db.commit()
        for t in await listed(db):
            print(f"{t['from']:%Y-%m-%d %H:%M} to {t['to']:%Y-%m-%d %H:%M %Z}  {t['note']}")


if __name__ == "__main__":
    asyncio.run(_main(sys.argv[1:]))
