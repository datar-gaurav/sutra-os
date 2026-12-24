"""Reviews of commits (app/core/reviews.py): for people, and for the worker on the Mac."""

import hmac

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import automations, reviews
from app.core.security import Caller, get_caller
from app.db.session import get_db
from app.models.automation import AutomationRun
from app.models.review import Review


def _enabled() -> None:
    if not settings.review_enabled:
        raise HTTPException(404, "Reviews are turned off (REVIEW_ENABLED).")


async def _admin(caller: Caller = Depends(get_caller)) -> Caller:
    if not reviews.may_review(caller.user):
        raise HTTPException(403, "Only the owner or an admin of this Sutra can use reviews.")
    return caller


router = APIRouter(prefix="/reviews", tags=["reviews"], dependencies=[Depends(_enabled)])


class NewReview(BaseModel):
    repo: str = Field(max_length=100)
    sha: str = Field(max_length=40)


async def _shown(db: AsyncSession, review: Review, full: bool = False) -> dict:
    run = await db.get(AutomationRun, review.automation_id) if review.automation_id else None
    state = ("cancelled" if run and run.status == "cancelled" else "done" if review.report else
             "failed" if run is None or run.status == "failed" else review.status)
    out = {"id": review.id, "repo": review.repo, "sha": review.sha, "state": state, "result": review.result,
           "error": run.error if run else None, "created_at": review.created_at, "automation_id": review.automation_id,
           "report": reviews.opened(review.report)}
    if full:
        evidence = reviews.opened(review.evidence) or {}
        out["evidence"] = {k: v for k, v in evidence.items() if k != "diff"}
    return out


async def _own(db: AsyncSession, id_: str, caller: Caller) -> Review:
    review = await db.get(Review, id_)
    if review is None or review.user_id != caller.user.id:
        raise HTTPException(404, "Review not found")
    return review


@router.get("/repositories")
async def list_repositories(caller: Caller = Depends(_admin)):
    """What can be reviewed now. Empty if the worker isn't running."""
    return [{"name": name, **head} for name, head in sorted(reviews.repositories().items())]


@router.post("/", status_code=201)
async def start(payload: NewReview, caller: Caller = Depends(_admin), db: AsyncSession = Depends(get_db)):
    """Run a commit's tests. That runs code, so a program with an API key can't ask for it."""
    if caller.via == "api_key":
        raise HTTPException(403, "Sign in to Sutra to start a review; an API key can't.")
    user_id = caller.user.id
    await db.commit()
    try:
        review = await reviews.start(user_id, payload.repo, payload.sha)
    except reviews.ReviewError as e:
        raise HTTPException(e.status, str(e)) from e
    return await _shown(db, review)


@router.get("/")
async def list_reviews(caller: Caller = Depends(_admin), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(Review).where(Review.user_id == caller.user.id).order_by(
        Review.created_at.desc()).limit(50))).scalars()
    return [await _shown(db, r) for r in rows]


@router.get("/{review_id}")
async def get_review(review_id: str, caller: Caller = Depends(_admin), db: AsyncSession = Depends(get_db)):
    """With the evidence: command, exit code, counts, names, the end of the output."""
    return await _shown(db, await _own(db, review_id, caller), full=True)


@router.post("/{review_id}/cancel")
async def cancel(review_id: str, caller: Caller = Depends(_admin), db: AsyncSession = Depends(get_db)):
    """The worker ends the tests within a few seconds."""
    review = await _own(db, review_id, caller)
    await automations.cancel(review.automation_id, review.user_id)
    run = await db.get(AutomationRun, review.automation_id)
    await db.refresh(review)
    if run:
        await db.refresh(run)
    return await _shown(db, review)


# ── For the worker, with its own key, which opens nothing else ───────────────


def _worker(x_review_worker: str = Header(default="")) -> None:
    key = settings.review_worker_token
    if len(key) < 32 or not hmac.compare_digest(x_review_worker.encode(), key.encode()):
        raise HTTPException(401, "Not the review worker")


worker_router = APIRouter(prefix="/reviews/worker", tags=["reviews"], dependencies=[Depends(_enabled), Depends(_worker)])


class Heads(BaseModel):
    heads: dict[str, dict[str, str]] = Field(max_length=50)


class Held(BaseModel):
    lease: int


class Finished(Held):
    evidence: dict


@worker_router.post("/claim")
async def claim(payload: Heads):
    review = await reviews.claim(payload.heads)
    return review and {"id": review.id, "lease": review.lease, "repo": review.repo, "sha": review.sha}


@worker_router.post("/{review_id}/renew")
async def renew(review_id: str, payload: Held):
    if not await reviews.renew(review_id, payload.lease):
        raise HTTPException(409, "This review is no longer yours.")
    return {}


@worker_router.post("/{review_id}/finish")
async def finish(review_id: str, payload: Finished):
    if not await reviews.finish(review_id, payload.lease, payload.evidence):
        raise HTTPException(409, "This review is no longer yours.")
    return {}
