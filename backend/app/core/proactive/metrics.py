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

from typing import Any

from sqlalchemy import func, select

from app.core.proactive.scoring import FORMULAS, THRESHOLDS
from app.models.proactive import MissedOpportunity, ShadowDay, Suggestion

ANSWERS = ("useful_now", "useful_later", "known", "not_useful", "never")
USEFUL = ("useful_now", "useful_later")
DAYS, SHARE, AT_LEAST = 14, 0.70, 10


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


async def report(db: Any, user_id: str) -> dict:
    rows = (await db.execute(select(Suggestion).where(Suggestion.user_id == user_id))).scalars().all()
    days = (await db.execute(select(func.count()).select_from(ShadowDay))).scalar_one()
    told = (await db.execute(select(func.count()).select_from(MissedOpportunity).where(
        MissedOpportunity.user_id == user_id))).scalar_one()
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
        "formulas": formulas, "rules": by_rule,
        "goal": {"days": DAYS, "usefulness": SHARE, "rated": AT_LEAST}, "goal_met": enough,
    }
