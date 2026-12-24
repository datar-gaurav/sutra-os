"""The authorization dashboard, and the permissions of services that act without an agent."""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import action_policy, gate_stats, service_permissions
from app.core.action_approvals import audit
from app.core.security import Caller, get_caller, require_session
from app.db.session import get_db
from app.models.action_approval import ActionApproval
from app.models.agent_run import AgentRun, RunEffect
from app.models.approval_request import ApprovalRequest, ApprovalStatus
from app.models.authorization import ServicePermission
from app.models.user import User

router = APIRouter(prefix="/authorization", tags=["authorization"])


@router.get("/summary")
async def summary(
    days: int = Query(7, ge=1, le=gate_stats.KEEP_DAYS),
    caller: Caller = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
):
    """What was allowed and what wasn't, by tool. Never what the tools were asked to do."""
    tools = await gate_stats.summary(days)
    actions = (await db.execute(select(func.count()).select_from(ActionApproval).where(
        ActionApproval.user_id == caller.user.id, ActionApproval.status == "pending",
        ActionApproval.expires_at > func.now()))).scalar_one()
    requests = (await db.execute(select(func.count()).select_from(ApprovalRequest).where(
        ApprovalRequest.status == ApprovalStatus.pending.value))).scalar_one()
    unknown = (await db.execute(select(func.count()).select_from(RunEffect).join(
        AgentRun, AgentRun.id == RunEffect.run_id).where(
        AgentRun.user_id == caller.user.id, RunEffect.status == "unknown"))).scalar_one()
    # Their state, not their rows: one that was never permitted may have none.
    waiting = [s for s in await service_permissions.services(db) if await service_permissions.state(
        db, s.subject, s.definition, new=s.new) == service_permissions.WAITING]
    return {
        "mode": action_policy.mode(), "days": days,
        "totals": {o: sum(t[o] for t in tools) for o in gate_stats.OUTCOMES},
        "now": {"actions_pending": actions, "requests_pending": requests, "outcomes_unknown": unknown,
                "services_waiting": len(waiting)},
        "tools": tools,
    }


@router.get("/services")
async def services(caller: Caller = Depends(get_caller), db: AsyncSession = Depends(get_db)):
    """Everything that acts on its own, and whether a person permitted it as it is now."""
    out = []
    for s in await service_permissions.services(db):
        row = await db.get(ServicePermission, s.subject)
        out.append({"subject": s.subject, "name": s.name, "does": s.does, "active": s.active,
                    "state": await service_permissions.state(db, s.subject, s.definition, new=s.new),
                    "digest": service_permissions.digest(s.definition), "updated_at": row.updated_at if row else None})
    return out


@router.post("/services/{subject}/permit")
async def permit(
    subject: str, digest: str = Query(min_length=64, max_length=64),
    user: User = Depends(require_session), db: AsyncSession = Depends(get_db),
):
    """Allow the service exactly as it was shown. ``digest`` comes from the list."""
    found = next((s for s in await service_permissions.services(db) if s.subject == subject), None)
    if found is None:
        raise HTTPException(404, "There is no such service.")
    if service_permissions.digest(found.definition) != digest:
        raise HTTPException(409, "It was changed since you looked. Check it again.")
    await service_permissions.set_up(db, subject, found.definition, via="session", user_id=user.id)
    await db.commit()
    return {"subject": subject, "state": service_permissions.PERMITTED}


@router.post("/services/{subject}/revoke")
async def revoke(subject: str, user: User = Depends(require_session), db: AsyncSession = Depends(get_db)):
    if not any(s.subject == subject for s in await service_permissions.services(db)):
        raise HTTPException(404, "There is no such service.")
    row = await db.get(ServicePermission, subject, with_for_update=True)
    if row is None:
        row = ServicePermission(subject=subject)
        db.add(row)
    row.digest = row.granted_by = None
    audit(db, user.id, "service.revoke", "service", subject)
    await db.commit()
    return {"subject": subject, "state": service_permissions.WAITING}
