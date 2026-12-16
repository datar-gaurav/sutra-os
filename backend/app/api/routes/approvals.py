"""Approval request routes — human-in-the-loop gates for agent and workflow actions."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import ApprovalDecision, ApprovalRequestCreate, ApprovalRequestResponse
from app.core import approval_requests
from app.core.action_approvals import Denied
from app.core.security import Caller, get_caller, get_current_user
from app.db.session import get_db
from app.models.approval_request import ApprovalRequest, ApprovalStatus
from app.models.user import User

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/approvals", tags=["approvals"])


@router.get("/pending-count")
async def pending_count(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(func.count(ApprovalRequest.id)).where(
            ApprovalRequest.status == ApprovalStatus.pending.value
        )
    )
    return {"count": result.scalar() or 0}


@router.get("/", response_model=list[ApprovalRequestResponse])
async def list_approvals(
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    query = select(ApprovalRequest)
    if status:
        query = query.where(ApprovalRequest.status == status)
    query = query.order_by(ApprovalRequest.created_at.desc())
    result = await db.execute(query)
    return result.scalars().all()


@router.post("/", response_model=ApprovalRequestResponse)
async def create_approval(
    payload: ApprovalRequestCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    expires_at = None
    if payload.expires_in_minutes:
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=payload.expires_in_minutes)

    req = ApprovalRequest(
        title=payload.title,
        description=payload.description,
        category=payload.category,
        risk_level=payload.risk_level,
        # "execution" is where a paused workflow goes on; only the engine may write it.
        context={k: v for k, v in (payload.context or {}).items() if k != "execution"} or None,
        action_payload=payload.action_payload,
        requester_agent_id=payload.requester_agent_id,
        workflow_id=payload.workflow_id,
        node_id=payload.node_id,
        expires_at=expires_at,
    )
    db.add(req)
    await db.flush()
    await db.refresh(req)

    try:
        from app.api.websocket import ws_manager
        await ws_manager.broadcast({
            "type": "approval_requested",
            "approval_id": req.id,
            "title": req.title,
            "risk_level": req.risk_level,
            "category": req.category,
        })
    except Exception as e:
        logger.warning(f"WebSocket broadcast failed for approval {req.id}: {e}")

    asyncio.create_task(_dispatch_webhook("approval.requested", {
        "id": req.id, "title": req.title, "category": req.category, "risk_level": req.risk_level,
    }, req.requester_agent_id))
    return req


@router.get("/{approval_id}", response_model=ApprovalRequestResponse)
async def get_approval(approval_id: str, db: AsyncSession = Depends(get_db)):
    req = await db.get(ApprovalRequest, approval_id)
    if not req:
        raise HTTPException(status_code=404, detail="Approval request not found")
    return req


async def _decide(approval_id: str, approve: bool, payload: ApprovalDecision, caller: Caller) -> ApprovalRequest:
    try:
        return await approval_requests.decide(
            approval_id, approve, via=caller.via, user_id=caller.user.id, note=payload.note)
    except Denied as e:
        raise HTTPException(e.status, str(e)) from e


@router.post("/{approval_id}/approve", response_model=ApprovalRequestResponse)
async def approve(
    approval_id: str, payload: ApprovalDecision = ApprovalDecision(), caller: Caller = Depends(get_caller),
):
    return await _decide(approval_id, True, payload, caller)


@router.post("/{approval_id}/reject", response_model=ApprovalRequestResponse)
async def reject(
    approval_id: str, payload: ApprovalDecision = ApprovalDecision(), caller: Caller = Depends(get_caller),
):
    return await _decide(approval_id, False, payload, caller)


async def _dispatch_webhook(event: str, payload: dict, agent_id: str | None = None) -> None:
    try:
        from app.core.webhook_service import dispatch_event
        await dispatch_event(event, payload, agent_id)
    except Exception:
        pass
