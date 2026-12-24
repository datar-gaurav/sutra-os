"""Decides once a minute what each formula would have done, and writes it down. Nothing is sent.

Each formula has the limits for itself, as if it were the only one: at most three interruptions a
day, an hour apart, none from 22:00 to 08:00 local time, and the same subject not again within a
day unless it got clearly more urgent. What is held back is looked at again each minute, for as long
as it is still true.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.config import settings
from app.core import automations
from app.core.proactive import sources
from app.core.proactive.rules import RULES
from app.core.proactive.scoring import FORMULAS, THRESHOLDS, feedback, scores
from app.core.proactive.trials import real
from app.db.session import async_session_factory
from app.models.proactive import MissedOpportunity, ShadowDay, Signal, Suggestion

logger = logging.getLogger(__name__)

A_DAY, APART = 3, timedelta(minutes=60)
QUIET_FROM, QUIET_TO = time(22), time(8)
SAME_SUBJECT, MORE_URGENT = timedelta(hours=24), 0.2
KEEP_FACTS, KEEP_ANSWERS = timedelta(days=30), timedelta(days=180)


def enabled() -> bool:
    return settings.proactive_mode == "shadow"


def zone() -> ZoneInfo:
    return ZoneInfo(settings.proactive_timezone)


def quiet(now: datetime) -> bool:
    at = now.astimezone(zone()).time()
    return at >= QUIET_FROM or at < QUIET_TO


def _today(now: datetime) -> datetime:
    """The start of the local day, also on days with 23 or 25 hours."""
    return datetime.combine(now.astimezone(zone()).date(), time(), zone()).astimezone(timezone.utc)


async def look(now: datetime | None = None) -> None:
    """The scheduled job."""
    if not enabled():
        return
    now = now or datetime.now(timezone.utc)
    async with async_session_factory() as db:
        # One at a time, also across processes, so that the limits hold exactly.
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('proactive', 0))"))
        user_id = await automations.owner(db, None)
        error = None
        try:
            async with db.begin_nested():
                await sources.from_sutra(db, user_id, now)
        except Exception as e:  # the other sources go on, and the page says that this one doesn't
            error = type(e).__name__[:60]
            logger.warning("Signals from Sutra couldn't be read: %s", error)
        await sources.heard(db, user_id, "sutra", now, error)
        await _close_and_open(db, user_id, now)
        for formula in FORMULAS:
            await _decide(db, user_id, formula, now)
        day = insert(ShadowDay).values(day=now.astimezone(zone()).date(), looks=1)
        await db.execute(day.on_conflict_do_update(index_elements=["day"], set_={"looks": ShadowDay.looks + 1}))
        await db.commit()


async def _close_and_open(db: Any, user_id: str, now: datetime) -> None:
    signals = (await db.execute(select(Signal).where(
        Signal.user_id == user_id, Signal.ended_at.is_(None),
        or_(Signal.expires_at.is_(None), Signal.expires_at > now)).order_by(Signal.source, Signal.key))).scalars().all()
    open_ = {s.subject: s for s in (await db.execute(select(Suggestion).where(
        Suggestion.user_id == user_id, Suggestion.closed_at.is_(None)))).scalars()}
    if not signals and not open_:
        return
    answers: dict[str, list[str]] = {}
    for rule, answer in (await db.execute(select(Suggestion.rule, Suggestion.answer).where(
            Suggestion.user_id == user_id, Suggestion.answer.is_not(None), real(Suggestion.created_at)))).all():
        answers.setdefault(rule, []).append(answer)
    never = set((await db.execute(select(Suggestion.subject).where(
        Suggestion.user_id == user_id, Suggestion.answer == "never"))).scalars())
    # An answer settles the subject for a day. Whatever the person said, asking again at once is a nuisance.
    settled = set((await db.execute(select(Suggestion.subject).where(
        Suggestion.user_id == user_id, Suggestion.answered_at > now - SAME_SUBJECT))).scalars())

    still = set()
    for signal in signals:
        rule = RULES.get((signal.source, signal.kind))
        subject = f"{signal.source}:{signal.key}"
        parts = rule.judge(signal.facts, now) if rule and subject not in never else None
        if parts is None:
            continue
        still.add(subject)
        row = open_.get(subject)
        if row is None:
            if subject in settled:
                continue
            row = Suggestion(user_id=user_id, rule=rule.name, subject=subject, parts={}, product=0, weighted=0, created_at=now)
            db.add(row)
        row.facts = signal.facts
        f = feedback(answers.get(rule.name, []))
        new = scores(parts, f)
        if new["product"] > row.product or new["weighted"] > row.weighted:
            row.parts = {"urgency": parts.urgency, "importance": parts.importance, "confidence": parts.confidence, "feedback": f}
        row.product, row.weighted = max(row.product, new["product"]), max(row.weighted, new["weighted"])
    for subject, row in open_.items():
        if subject not in still:
            row.closed_at = now
    await db.flush()


async def _decide(db: Any, user_id: str, formula: str, now: datetime) -> None:
    score, at, held = (getattr(Suggestion, formula + end) for end in ("", "_at", "_held"))
    waiting = (await db.execute(select(Suggestion).where(
        Suggestion.user_id == user_id, Suggestion.closed_at.is_(None), Suggestion.answer.is_(None), at.is_(None),
        real(Suggestion.created_at),  # one from a trial takes no place from a real one
    ).order_by(score.desc(), Suggestion.created_at, Suggestion.id))).scalars().all()
    if not waiting:
        return
    since = min(_today(now), now - SAME_SUBJECT)
    earlier = (await db.execute(select(Suggestion.subject, at, Suggestion.parts).where(
        Suggestion.user_id == user_id, at > since))).all()
    for row in waiting:
        today = sum(when >= _today(now) for _, when, _ in earlier)
        same = [parts["urgency"] for subject, when, parts in earlier if subject == row.subject and when > now - SAME_SUBJECT]
        if getattr(row, formula) < THRESHOLDS[formula]:
            why = "low"
        elif quiet(now):
            why = "quiet"
        elif same and row.parts["urgency"] < max(same) + MORE_URGENT:
            why = "repeated"
        elif today >= A_DAY:
            why = "budget"
        elif any(when > now - APART for _, when, _ in earlier):
            why = "apart"
        else:
            setattr(row, formula + "_at", now)
            setattr(row, formula + "_held", None)
            earlier.append((row.subject, now, row.parts))
            continue
        setattr(row, formula + "_held", why)


async def forget(now: datetime | None = None) -> None:
    """Hourly: facts after 30 days, scores and answers without content after 180. Runs also when it is off."""
    from app.core.proactive import counts

    now = now or datetime.now(timezone.utc)
    async with async_session_factory() as db:
        await counts.forget(db, now)
        await db.execute(Signal.__table__.delete().where(or_(
            Signal.ended_at < now - KEEP_FACTS, Signal.updated_at < now - KEEP_FACTS)))
        await db.execute(update(Suggestion).where(Suggestion.closed_at < now - KEEP_FACTS).values(facts=None))
        # "Never" is a wish, not a record. It stays until it is taken back.
        await db.execute(Suggestion.__table__.delete().where(
            Suggestion.closed_at < now - KEEP_ANSWERS, func.coalesce(Suggestion.answer, "") != "never"))
        await db.execute(MissedOpportunity.__table__.delete().where(MissedOpportunity.created_at < now - KEEP_ANSWERS))
        await db.commit()
