"""What shadow mode has shown: for each formula, and whether suggestions could be turned on.

usefulness     of the rated suggestions it would have interrupted with, how many were useful at all
effectiveness  how many were useful at that moment, so that interrupting was right
dismissed      rated not useful, or never wanted again
duplicates     rated as known already
missed         rated useful, but it would have kept quiet
separation     how often a useful suggestion has a higher score than a useless one (0.5 is chance).
               It needs no threshold, so it compares the formulas themselves.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select

from app.core.proactive import shadow
from app.core.proactive.scoring import FORMULAS, THRESHOLDS
from app.core.proactive.trials import listed, real
from app.models.proactive import MissedOpportunity, ShadowDay, Signal, SignalSource, Suggestion

ANSWERS = ("useful_now", "useful_later", "known", "not_useful", "never")
USEFUL = ("useful_now", "useful_later")
DAYS, SHARE, AT_LEAST = 14, 0.70, 20
# A source that says nothing for this long may have stopped.
SILENT_AFTER = {"sutra": timedelta(minutes=5), "git": timedelta(minutes=30), "cadence": timedelta(minutes=30)}


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def of_formula(formula: str, rows: list[Any]) -> dict:
    told = [r for r in rows if getattr(r, formula + "_at")]
    rated = [r for r in told if r.answer]
    useful = sum(r.answer in USEFUL for r in rated)
    good = [getattr(r, formula) for r in rows if r.answer in USEFUL]
    bad = [getattr(r, formula) for r in rows if r.answer and r.answer not in USEFUL]
    wins = sum((g > b) + 0.5 * (g == b) for g in good for b in bad)
    return {
        "threshold": THRESHOLDS[formula], "interruptions": len(told), "rated": len(rated), "useful": useful,
        "usefulness": _share(useful, len(rated)),
        "effectiveness": _share(sum(r.answer == "useful_now" for r in rated), len(rated)),
        "dismissed": sum(r.answer in ("not_useful", "never") for r in rated),
        "duplicates": sum(r.answer == "known" for r in rated),
        "missed": sum(r.answer in USEFUL and not getattr(r, formula + "_at") for r in rows),
        "separation": round(wins / (len(good) * len(bad)), 3) if good and bad else None,
    }


async def health(db: Any, user_id: str, now: datetime) -> list[dict]:
    known = {s.source: s for s in (await db.execute(select(SignalSource).where(SignalSource.user_id == user_id))).scalars()}
    active = dict((await db.execute(select(Signal.source, func.count()).where(
        Signal.user_id == user_id, Signal.ended_at.is_(None)).group_by(Signal.source))).all())
    out = []
    for source, limit in SILENT_AFTER.items():
        s = known.get(source)
        state = ("never" if s is None else "failing" if s.error else "ok" if s.ok_at > now - limit else "silent")
        out.append({"source": source, "state": state, "ok_at": s and s.ok_at, "error": s and s.error,
                    "reports": s.reports if s else 0, "active_signals": active.get(source, 0)})
    return out


async def activity(db: Any, rows: list[Any], now: datetime) -> list[dict]:
    """Each of the last 14 days. A day without looks says nothing about how quiet it was."""
    local = lambda at: at.astimezone(shadow.zone()).date()  # noqa: E731
    today = local(now)
    looks = {d.day: d.looks for d in (await db.execute(select(ShadowDay).where(ShadowDay.day > today - timedelta(days=DAYS)))).scalars()}
    new, answered = Counter(local(r.created_at) for r in rows), Counter(local(r.answered_at) for r in rows if r.answered_at)
    would = {f: Counter(local(at) for r in rows if (at := getattr(r, f + "_at"))) for f in FORMULAS}
    return [{"day": d, "looks": looks.get(d, 0), "new": new[d], "rated": answered[d], **{f: would[f][d] for f in FORMULAS}}
            for d in (today - timedelta(days=n) for n in range(DAYS))]


async def report(db: Any, user_id: str, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    rows = (await db.execute(select(Suggestion).where(Suggestion.user_id == user_id, real(Suggestion.created_at)))).scalars().all()
    days = (await db.execute(select(func.count()).select_from(ShadowDay))).scalar_one()
    told = (await db.execute(select(func.count()).select_from(MissedOpportunity).where(
        MissedOpportunity.user_id == user_id, real(MissedOpportunity.created_at)))).scalar_one()
    formulas = {f: of_formula(f, rows) for f in FORMULAS}
    # Turning it on isn't possible yet. This only says whether the evidence would allow it.
    enough = {f: days >= DAYS and m["rated"] >= AT_LEAST and m["useful"] / m["rated"] >= SHARE for f, m in formulas.items()}
    by_rule: dict[str, dict] = {}
    for r in rows:
        entry = by_rule.setdefault(r.rule, {"suggestions": 0, "rated": 0, "useful": 0})
        entry["suggestions"] += 1
        entry["rated"] += bool(r.answer)
        entry["useful"] += r.answer in USEFUL
    return {
        "days": days, "suggestions": len(rows), "unrated": sum(not r.answer for r in rows), "reported_missed": told,
        "formulas": formulas, "rules": by_rule, "sources": await health(db, user_id, now), "activity": await activity(db, rows, now),
        "goal": {"days": DAYS, "usefulness": SHARE, "rated": AT_LEAST}, "goal_met": enough,
        "trials": await listed(db),
    }
