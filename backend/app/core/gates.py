"""A workflow that waits at an approval step, answered in another app like an agent's action.

It has the same form as an action's approval (app/core/action_approvals.py): what is shown has a
digest, the answer has to quote it, and Touch ID signs both. So an app that can show one can show
the other, and a step that changed since it was shown isn't approved.

Touch ID is needed if something could follow that nobody is asked about again: what a job sends at
its end, or a discussion. The actions of a workflow's agents are each asked about by themselves.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select

from app.core import approval_requests
from app.core.action_approvals import DEVICE, SCREEN, SESSION, Denied, _verify
from app.core.redact import redact, redact_text
from app.db.session import async_session_factory
from app.models.approval_request import ApprovalRequest, ApprovalStatus
from app.models.automation import AutomationRun
from app.models.workflow import Workflow

TOOL = "continue_workflow"
LONGEST = 20_000  # of one result; it is said if more was left out
ASKED_AGAIN = {"input", "agent", "conditional", "parallel", "loop", "approval_gate"}
_of = ApprovalRequest.context["automation"].as_string()


@dataclass(frozen=True)
class Gate:
    id: str
    user_id: str
    digest: str
    expires_at: datetime
    touch_id: bool
    arguments: dict
    hidden: bool
    automation: dict
    created_at: datetime
    agent_id: None = None

    def shown(self) -> dict:
        """Like an action's approval. ``gate`` is only there for the wording."""
        from app.core.action_approvals import signed_text

        return {
            "id": self.id, "gate": True, "run_id": None, "agent_id": None, "tool": TOOL, "kind": "workflow step",
            "touch_id": self.touch_id, "target": self.automation["name"], "arguments": self.arguments,
            "arguments_hidden": self.hidden, "already_used": [], "digest": self.digest, "status": "pending",
            "expires_at": self.expires_at, "created_at": self.created_at, "decided_at": None, "decided_via": None,
            "to_sign": signed_text(self).decode(), "automation": self.automation,
        }


def _short(value: Any) -> Any:
    if isinstance(value, str) and len(value) > LONGEST:
        return value[:LONGEST] + f"\n[{len(value) - LONGEST} more characters. Sutra's Approvals page shows them.]"
    return value


async def _gate(db: Any, req: ApprovalRequest, row: AutomationRun) -> Gate | None:
    workflow = await db.get(Workflow, req.workflow_id) if req.workflow_id else None
    if workflow is None or req.expires_at is None:
        return None
    types = {n.get("type") for n in (workflow.definition or {}).get("nodes", [])}
    context = req.context or {}
    whole = {"step": req.title, "question": req.description, "input": context.get("input"),
             "results_so_far": context.get("results_so_far")}
    touch_id = row.kind != "workflow" or not types <= ASKED_AGAIN
    content = ["workflow-step-v1", req.id, row.id, row.user_id, req.node_id, workflow.definition, whole, touch_id]
    results = whole["results_so_far"]
    cut = {**whole, "input": _short(whole["input"]),
           "results_so_far": {k: _short(v) for k, v in results.items()} if isinstance(results, dict) else _short(results)}
    arguments = {k: v for k, v in redact(cut).items() if v not in (None, "", {})}
    return Gate(
        id=req.id, user_id=row.user_id, expires_at=req.expires_at, touch_id=touch_id, created_at=req.created_at,
        digest=hashlib.sha256(json.dumps(content, sort_keys=True, default=str).encode("utf-8", "surrogatepass")).hexdigest(),
        arguments=arguments, hidden=redact(cut) != cut, automation={"id": row.id, "name": redact_text(row.name)})


async def list_open(user_id: str) -> list[Gate]:
    async with async_session_factory() as db:
        rows = (await db.execute(select(ApprovalRequest, AutomationRun).join(AutomationRun, AutomationRun.id == _of).where(
            AutomationRun.user_id == user_id, AutomationRun.status == "waiting_gate",
            ApprovalRequest.status == ApprovalStatus.pending.value, ApprovalRequest.expires_at > func.now(),
        ).order_by(ApprovalRequest.created_at))).all()
        return [g for req, row in rows if (g := await _gate(db, req, row))]


async def is_one(id_: str) -> bool:
    async with async_session_factory() as db:
        req = await db.get(ApprovalRequest, id_)
        return bool(req and req.workflow_id and (req.context or {}).get("automation"))


async def decide(
    id_: str, user_id: str, approve: bool, digest: str | None, *, via: str,
    device_id: str | None = None, signature: str | None = None,
) -> dict:
    async def check(db: Any, req: ApprovalRequest) -> str:
        row = await db.get(AutomationRun, (req.context or {}).get("automation") or "")
        gate = await _gate(db, req, row) if row is not None and row.user_id == user_id else None
        if gate is None:
            raise Denied("Approval not found", 404)
        if digest is not None and digest != gate.digest:
            raise Denied("The step isn't the one that was shown.")
        if not approve:
            return via
        if digest is None:
            raise Denied("An approval has to name the step that was shown.", 422)
        if signature or device_id:
            await _verify(db, gate, device_id, signature)
            return DEVICE
        if gate.touch_id:
            raise Denied("This step needs Touch ID on your Mac.", 403)
        if via not in (SESSION, SCREEN):
            raise Denied("This step can only be approved by a signed-in person or with Touch ID.", 403)
        return via

    try:
        req = await approval_requests.decide(id_, approve, via=via, user_id=user_id, check=check)
    except Denied as e:
        if e.status != 400:
            raise
        raise Denied(str(e), 410 if "expired" in str(e) else 409) from e  # the same codes as for an action
    return {"id": req.id, "gate": True, "status": req.status, "decided_at": req.decided_at}
