"""Approve or reject single actions, and manage the Macs that may approve with Touch ID.

The contract is described in app/core/action_approvals.py.
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.core import action_approvals as approvals
from app.core import automations, gates
from app.core.runs.executor import run_executor
from app.core.security import Caller, get_caller, require_session
from app.models.action_approval import ActionApproval, ApprovalDevice
from app.models.user import User

router = APIRouter(prefix="/action-approvals", tags=["action approvals"])


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: bool
    digest: str | None = Field(default=None, min_length=64, max_length=64)  # as shown; needed to approve
    device_id: str | None = None
    signature: str | None = Field(default=None, max_length=400)  # base64, over ``to_sign``


class DeviceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    public_key: str = Field(min_length=80, max_length=200)  # base64 of the X9.63 point, P-256


class DeviceConfirm(BaseModel):
    code: str = Field(min_length=8, max_length=8)


def _approval(a: ActionApproval) -> dict:
    return {
        "id": a.id, "run_id": a.run_id, "agent_id": a.agent_id, "tool": a.tool, "kind": a.kind,
        "touch_id": a.touch_id, "target": a.target, "arguments": a.arguments, "arguments_hidden": a.hidden,
        "already_used": a.already_used or [], "digest": a.digest, "status": a.status, "expires_at": a.expires_at,
        "created_at": a.created_at, "decided_at": a.decided_at, "decided_via": a.decided_via,
        "to_sign": approvals.signed_text(a).decode(),
    }


def _device(d: ApprovalDevice) -> dict:
    return {"id": d.id, "name": d.name, "status": d.status, "created_at": d.created_at,
            "confirmed_at": d.confirmed_at, "last_used_at": d.last_used_at}


async def _try(operation):
    try:
        return await operation
    except approvals.Denied as e:
        raise HTTPException(e.status, str(e)) from e


@router.get("/")
async def list_open(run_id: str | None = None, steps: bool = False, caller: Caller = Depends(get_caller)):
    """What is waiting for this user now. ``steps``: also workflows waiting at an approval step (app/core/gates.py)."""
    open_ = await approvals.list_open(caller.user.id, run_id)
    automation = await automations.of_runs([a.run_id for a in open_ if a.run_id])
    found = [{**_approval(a), "automation": automation.get(a.run_id)} for a in open_]
    if steps and run_id is None:
        found += [g.shown() for g in await gates.list_open(caller.user.id)]
    return found


@router.get("/devices")
async def list_devices(caller: Caller = Depends(get_caller)):
    return [_device(d) for d in await approvals.devices(caller.user.id)]


@router.post("/devices", status_code=201)
async def add_device(payload: DeviceCreate, caller: Caller = Depends(get_caller)):
    """Register a Mac. It can't approve anything until it is confirmed on a signed-in page."""
    return _device(await _try(approvals.add_device(caller.user.id, payload.name, payload.public_key)))


@router.post("/devices/{device_id}/confirm")
async def confirm_device(device_id: str, payload: DeviceConfirm, user: User = Depends(require_session)):
    """The person types the code that the Mac shows, so the key is known to be that Mac's."""
    return _device(await _try(approvals.change_device(user.id, device_id, "active", payload.code)))


@router.delete("/devices/{device_id}")
async def remove_device(device_id: str, user: User = Depends(require_session)):
    return _device(await _try(approvals.change_device(user.id, device_id, "revoked")))


@router.get("/{approval_id}")
async def get_one(approval_id: str, caller: Caller = Depends(get_caller)):
    found = await approvals.get(approval_id, caller.user.id)
    if found is None:
        raise HTTPException(404, "Approval not found")
    return _approval(found)


@router.post("/{approval_id}/decide")
async def decide(approval_id: str, payload: Decision, caller: Caller = Depends(get_caller)):
    if await gates.is_one(approval_id):
        return await _try(gates.decide(
            approval_id, caller.user.id, payload.approve, payload.digest, via=caller.via,
            device_id=payload.device_id, signature=payload.signature))
    decided = await _try(approvals.decide(
        approval_id, caller.user.id, payload.approve, payload.digest, via=caller.via,
        device_id=payload.device_id, signature=payload.signature))
    run_executor.wake()
    return _approval(decided)
