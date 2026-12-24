"""Suggestions in shadow mode (app/core/proactive): rating them, and what the ratings show."""

import hmac
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import automations, vault
from app.core.proactive import counts, metrics, shadow, sources
from app.core.proactive.rules import BY_NAME
from app.core.proactive.trials import real
from app.core.security import get_current_user
from app.db.session import get_db
from app.models.proactive import MissedOpportunity, Suggestion


def _enabled() -> None:
    if not shadow.enabled():
        raise HTTPException(404, "Suggestions are turned off (PROACTIVE_MODE).")


router = APIRouter(prefix="/proactive", tags=["proactive"], dependencies=[Depends(_enabled)])


class Answer(BaseModel):
    answer: Literal["useful_now", "useful_later", "known", "not_useful", "never"] | None  # None takes it back


class Missed(BaseModel):
    note: str = Field(min_length=1, max_length=1000)


def _shown(s: Suggestion) -> dict:
    out = {"id": s.id, "rule": s.rule, "text": BY_NAME[s.rule].text(s.facts) if s.facts and s.rule in BY_NAME else None,
           "at": min([t for t in (s.product_at, s.weighted_at) if t], default=s.created_at), "over": s.closed_at is not None,
           "answer": s.answer}
    if s.answer:  # only afterwards, so that the rating isn't influenced
        out["why"] = {"parts": s.parts, "product": {"score": s.product, "at": s.product_at, "held": s.product_held},
                      "weighted": {"score": s.weighted, "at": s.weighted_at, "held": s.weighted_held}}
    return out


@router.get("/suggestions")
async def suggestions(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Those to rate first, then the latest rated ones."""
    rows = (await db.execute(select(Suggestion).where(
        Suggestion.user_id == user.id, Suggestion.facts.is_not(None), real(Suggestion.created_at)).order_by(
        Suggestion.answer.is_not(None), Suggestion.created_at.desc()).limit(100))).scalars()
    return [_shown(s) for s in rows]


@router.put("/suggestions/{suggestion_id}/answer")
async def answer(suggestion_id: str, payload: Answer, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    row = (await db.execute(select(Suggestion).where(
        Suggestion.id == suggestion_id, Suggestion.user_id == user.id).with_for_update())).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "Suggestion not found")
    row.answer, row.answered_at = payload.answer, datetime.now(timezone.utc) if payload.answer else None
    await db.commit()
    await db.refresh(row)
    return _shown(row)


@router.post("/missed", status_code=201)
async def missed(payload: Missed, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Something Sutra should have mentioned. It is only counted and kept for choosing the next rules."""
    db.add(MissedOpportunity(user_id=user.id, note=vault.encrypt_secret(payload.note)))
    await db.commit()
    return {}


@router.get("/missed")
async def list_missed(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(MissedOpportunity).where(MissedOpportunity.user_id == user.id).order_by(
        MissedOpportunity.created_at.desc()).limit(100))).scalars()
    return [{"id": r.id, "note": vault.decrypt_secret(r.note), "created_at": r.created_at} for r in rows]


@router.get("/report")
async def report(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await metrics.report(db, user.id)


@router.get("/counts")
async def weekly_counts(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """What is counted for finding patterns later. There are no names in it, so none can be shown."""
    return await counts.summary(db, user.id)


@router.delete("/counts", status_code=204)
async def delete_counts(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Everything counted so far. Nothing from before now is counted again."""
    await counts.delete_all(db, user.id, datetime.now(timezone.utc))
    await db.commit()


# ── For the program that looks at the repositories, with a key that opens nothing else ───────────────


def _git(x_signal_key: str = Header(default="")) -> None:
    key = settings.signal_key_git
    if len(key) < 32 or not hmac.compare_digest(x_signal_key.encode(), key.encode()):
        raise HTTPException(401, "Not a known source of signals")


def _cadence(x_signal_key: str = Header(default="")) -> None:
    key = settings.signal_key_cadence
    if len(key) < 32 or not hmac.compare_digest(x_signal_key.encode(), key.encode()):
        raise HTTPException(401, "Not a known source of signals")


# Each source has its own key, so that one that leaks opens nothing of the other.
source_router = APIRouter(prefix="/signals", tags=["proactive"], dependencies=[Depends(_enabled)])


@source_router.post("/git", status_code=204, dependencies=[Depends(_git)])
async def from_git(payload: sources.GitReport, db: AsyncSession = Depends(get_db)):
    await sources.from_git(db, await automations.owner(db, None), payload)
    await db.commit()


@source_router.post("/cadence", status_code=204, dependencies=[Depends(_cadence)])
async def from_cadence(payload: sources.CadenceReport, db: AsyncSession = Depends(get_db)):
    await sources.from_cadence(db, await automations.owner(db, None), payload)
    await db.commit()
