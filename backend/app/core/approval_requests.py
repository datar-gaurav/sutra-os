"""Questions that agents, Evolve and workflow gates put to a person (``ApprovalRequest``).

A yes here never approves an agent's action. It lets a workflow go on from its gate, or
starts the proposed work, whose own actions then need approval one by one
(app/core/action_approvals.py). One function decides, for the API and Telegram; what
follows from the answer is claimed with it, so it happens at most once.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select

from app.core import automations, gate_stats
from app.core.action_approvals import SCREEN, SESSION, Denied, audit
from app.db.session import async_session_factory
from app.models.approval_request import ApprovalRequest, ApprovalStatus

logger = logging.getLogger(__name__)

_tasks: set[asyncio.Task] = set()


async def decide(
    approval_id: str, approve: bool, *, via: str, user_id: str | None, note: str | None = None,
    check: Callable[[Any, ApprovalRequest], Awaitable[str]] | None = None,
) -> ApprovalRequest:
    """``check``: sees the locked request, refuses with Denied, and says by what it was really answered."""
    if approve and not check and via not in (SESSION, SCREEN):
        raise Denied("Only a signed-in person or a screen you allowed can approve this.", 403)
    async with async_session_factory() as db:
        req = (await db.execute(select(ApprovalRequest).where(
            ApprovalRequest.id == approval_id).with_for_update())).scalar_one_or_none()
        if req is None:
            raise Denied("Approval request not found", 404)
        if req.status != ApprovalStatus.pending.value:
            raise Denied(f"Request is already {req.status}", 400)
        if req.expires_at and (await db.execute(select(func.clock_timestamp() >= req.expires_at))).scalar_one():
            req.status = ApprovalStatus.expired.value
            await _tell_automation(db, req)
            await db.commit()
            gate_stats.count(_kind_of(req), "request", "expired")
            raise Denied("Approval request has expired", 400)
        if check:
            via = await check(db, req)
        elif approve and via == SCREEN and (req.context or {}).get("automation"):
            raise Denied("Another app has to say which step it showed (/api/action-approvals).", 422)
        req.status = (ApprovalStatus.approved if approve else ApprovalStatus.rejected).value
        req.reviewer_user_id, req.reviewer_note = user_id, note
        req.decided_at = datetime.now(timezone.utc)
        if approve:
            req.used_at = req.decided_at
        audit(db, user_id, "approve_request" if approve else "reject_request", "approval_request", req.id, {"via": via})
        await _tell_automation(db, req)
        await db.commit()
        await db.refresh(req)
    automations.executor.wake()
    gate_stats.count(_kind_of(req), "request", "approved" if approve else "rejected")
    if approve:
        _start(_follow_up(req))
    await _announce(req)
    return req


async def _tell_automation(db, req: ApprovalRequest) -> None:
    """A durable workflow waits at this gate. Same transaction, so the answer can't get lost."""
    if id_ := (req.context or {}).get("automation"):
        why = {"rejected": "It was rejected at an approval gate.", "expired": "Nobody approved it in time."}
        await automations.answered(db, id_, req.status == ApprovalStatus.approved.value, why.get(req.status, ""))


def _kind_of(req: ApprovalRequest) -> str:
    return "workflow gate" if req.workflow_id else "agent request"


async def agent_of(approval_id: str) -> str | None:
    async with async_session_factory() as db:
        found = await db.get(ApprovalRequest, approval_id)
        return found.requester_agent_id if found else None


def _start(work) -> None:
    task = asyncio.create_task(work)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _announce(req: ApprovalRequest) -> None:
    try:
        from app.api.websocket import ws_manager

        await ws_manager.broadcast({"type": "approval_decided", "approval_id": req.id, "decision": req.status})
    except Exception as e:
        logger.warning("WebSocket broadcast failed: %s", e)

    async def webhook():
        try:
            from app.core.webhook_service import dispatch_event

            await dispatch_event(f"approval.{req.status}", {
                "id": req.id, "title": req.title, "decided_by": req.reviewer_user_id}, req.requester_agent_id)
        except Exception as e:
            logger.warning("Approval webhook failed: %s", e)

    _start(webhook())


async def _follow_up(req: ApprovalRequest) -> None:
    payload = req.action_payload or {}
    action = payload.get("action") or payload.get("type")
    try:
        if req.workflow_id and (frames := (req.context or {}).get("execution")):
            from app.core.scheduler import execute_workflow
            from app.core.workflow_engine import approved

            await execute_workflow(req.workflow_id, resume=approved(frames))
        if action == "run_prompt":
            await _run_prompt(req, payload)
        elif action == "complete_goal":
            await _complete_goal(req, payload.get("goal_id"))
        elif action == "evolve_action" and payload.get("suggestion_id"):
            from app.core.evolve_service import execute_evolve_action

            await execute_evolve_action(payload["suggestion_id"])
    except Exception:
        logger.exception("What followed approval %s failed", req.id)


async def _run_prompt(req: ApprovalRequest, payload: dict) -> None:
    """The agent wrote this prompt, so it runs like any autonomous work: each action still has to be approved."""
    from app.core import action_policy
    from app.core.agent_manager import agent_manager
    from app.core.execution_profile import agent_is_private, held_capabilities, profile_scope
    from app.core.runs import store
    from app.core.runs.executor import run_executor

    # Never another agent than the one that asked: the model could name a more powerful one.
    agent_id, prompt = req.requester_agent_id, payload.get("prompt")
    info = agent_manager.get_info(agent_id) if agent_id else None
    if not info or not prompt:
        logger.warning("Approval %s has nothing to run", req.id)
        return
    if run_executor.running and req.reviewer_user_id:
        private = agent_is_private(info)
        with profile_scope(private):
            held = held_capabilities(info)
        await store.create(
            req.reviewer_user_id, f"approval-{req.id}",
            {"agent_id": agent_id, "message": prompt, "input_mode": "text", "conversation_id": None, "background": True},
            private=private, capabilities=held, enforced=True)
        run_executor.wake()
        return
    from app.core.orchestrator import orchestrator

    with action_policy.enforced_scope(), action_policy.origin_scope(action_policy.AUTONOMOUS):
        await orchestrator.route_message(agent_id=agent_id, message=prompt, chat_history=[])


async def _complete_goal(req: ApprovalRequest, goal_id: str | None) -> None:
    from app.models.goal import AgentGoal

    async with async_session_factory() as db:
        goal = await db.get(AgentGoal, goal_id, with_for_update=True) if goal_id else None
        if goal is None or goal.agent_id != req.requester_agent_id or goal.status == "completed":
            return
        goal.status = "completed"
        goal.progress_notes = list(goal.progress_notes or []) + [{
            "note": f"Marked completed by {req.reviewer_user_id or 'human reviewer'} after agent request.",
            "timestamp": datetime.now(timezone.utc).isoformat(), "source": "approval",
        }]
        await db.commit()
