"""Executions of jobs, workflows, triggers and check-ins (app/core/automations.py): what is under way, and stopping it."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import automations
from app.core.runs import store
from app.core.runs.executor import run_executor
from app.core.security import get_current_user
from app.db.session import get_db
from app.models.agent_run import AgentRun, RunEffect
from app.models.automation import FINISHED, AutomationRun

router = APIRouter(prefix="/automations", tags=["automations"])


class Settlement(BaseModel):
    outcome: Literal["applied", "not_applied"]
    note: str | None = Field(default=None, max_length=2000)


async def _shown(db: AsyncSession, row: AutomationRun) -> dict:
    out = {"id": row.id, "kind": row.kind, "source_id": row.source_id, "name": row.name, "status": row.status,
           "private": row.private, "error": row.error, "created_at": row.created_at, "finished_at": row.finished_at,
           "approvals": 0, "unknown": []}
    if row.waiting_on:
        out["approvals"] = len((await db.execute(select(AgentRun.id).where(
            AgentRun.id.in_(row.waiting_on), AgentRun.status == "waiting_approval"))).all())
        out["unknown"] = [
            {"id": e.id, "tool": e.tool, "arguments": e.arguments, "created_at": e.created_at}
            for e in (await db.execute(select(RunEffect).where(
                RunEffect.run_id.in_(row.waiting_on), RunEffect.status == "unknown"))).scalars()]
    return out


@router.get("/")
async def list_automations(
    limit: int = Query(30, ge=1, le=200), user=Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Yours: first those under way, then the latest that ended."""
    rows = (await db.execute(select(AutomationRun).where(AutomationRun.user_id == user.id).order_by(
        AutomationRun.status.in_(FINISHED), AutomationRun.created_at.desc()).limit(limit))).scalars().all()
    return [await _shown(db, row) for row in rows]


@router.post("/{automation_id}/cancel")
async def cancel(automation_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """End it. No further step starts; an agent in the middle of an action gets a moment to finish it."""
    row = await automations.cancel(automation_id, user.id)
    if row is None:
        raise HTTPException(404, "Not found")
    return await _shown(db, row)


@router.post("/{automation_id}/effects/{effect_id}/settle")
async def settle(
    automation_id: str, effect_id: str, payload: Settlement,
    user=Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Say whether an action that was interrupted had taken effect. After the last one, the execution goes on."""
    row = await db.get(AutomationRun, automation_id)
    effect = await db.get(RunEffect, effect_id)
    if row is None or row.user_id != user.id or effect is None or effect.run_id not in row.waiting_on:
        raise HTTPException(404, "Not found")
    run_id = effect.run_id
    await db.commit()  # the store uses its own connection
    try:
        await store.resolve_effect(run_id, effect_id, user.id, payload.outcome, payload.note, False)
        async with store.session() as own:
            last = not await store.unresolved(own, run_id)
    except store.RunConflict as e:
        raise HTTPException(e.status, str(e)) from e
    if not last:
        return {"continues": False}
    try:
        await store.resolve_effect(run_id, effect_id, user.id, payload.outcome, payload.note, True)
    except store.RunConflict as e:  # what it had done so far is deleted after a while
        await automations.give_up(automation_id, user.id, f"It can't go on. {e} Start it again.")
        return {"continues": False}
    run_executor.wake()
    return {"continues": True}
