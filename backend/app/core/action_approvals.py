"""Asking a person about one exact action, their answer, and using that answer once.

The contract (also for S4 and the Powerdial apps):

  request   A durable run reaches a consequential tool call. ``check`` writes a pending
            approval with the digest of the call and the run goes to waiting_approval.
  decide    ``decide`` is the only way to answer. The client sends back the digest it
            showed. Anyone signed in as the run's user can reject. To approve:
              - kinds in action_policy.TOUCH_ID need a signature by a confirmed device
              - the others need that, a signed-in web session, or a screen: an API key that
                a signed-in person gave ``can_approve`` (the Powerdial companion)
            Any other API key, Telegram, speech and text in a conversation never approve.
  use       When the run continues, ``check`` works the digest out again from the call
            and turns approved into used, in the transaction that records the action as
            started. A second use, a changed call, policy, server or user, a revoked
            device or a passed deadline don't match, and nothing runs.

Every change locks the run first and then the approval, so a decision, a cancel and an
executor can't overtake each other. Times come from the database.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select, text, update

from app.core import action_policy as policy
from app.core import gate_stats
from app.core.redact import redact, redact_text
from app.core.runs import store
from app.middleware.correlation import get_request_id
from app.models.action_approval import ActionApproval, ApprovalDevice
from app.models.agent_run import AgentRun, RunEffect
from app.models.audit import AuditLog

VALID_MINUTES = 10
MAX_PER_RUN = 20
SESSION, SCREEN, DEVICE, API_KEY, TELEGRAM = "session", "screen", "device", "api_key", "telegram"

_now = func.clock_timestamp  # now() is the start of the transaction, which may have waited for a lock


class Denied(Exception):
    """The decision can't be accepted (HTTP ``status``)."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Answer:
    """What ``check`` found: go ahead, wait for a person, or tell the model why not."""

    go: bool = False
    waiting_for: str | None = None
    refusal: str | None = None


# ── The run's side ───────────────────────────────────────────────────────────


def _refuse(action: policy.Action, reason: str) -> Answer:
    """Nobody was asked, or the answer doesn't count. What a person rejected is counted as that."""
    gate_stats.count(action.tool, action.kind, "refused")
    return Answer(refusal=reason)


async def check(db: Any, run: AgentRun, call_key: str, action: policy.Action) -> Answer:
    """May this call start now? The caller holds the run's lock and records the start in the same transaction."""
    if run.tentative or (run.request or {}).get("tentative"):
        return _refuse(action, "it can't be used before the request is finished")
    try:
        digest = policy.digest(action, user_id=run.user_id, agent_id=run.agent_id, run_id=run.id)
    except (TypeError, ValueError):
        return _refuse(action, "its arguments can't be shown to the user exactly")
    found = (await db.execute(select(ActionApproval).where(
        ActionApproval.run_id == run.id, ActionApproval.call_key == call_key, ActionApproval.status != "superseded",
    ).with_for_update())).scalar_one_or_none()
    if found is not None and found.digest != digest and found.status in ("pending", "approved"):
        found.status = "superseded"  # the rules or the server changed since
        store.add_event(db, run, "approval_superseded", {"approval_id": found.id, "tool": found.tool})
        await db.flush()
        found = None
    if found is None:
        return await _ask(db, run, call_key, action, digest)
    if found.status in ("pending", "approved") and await _passed(db, found):
        _expire(db, run, found)
    if found.status == "pending":
        return Answer(waiting_for=found.id)
    if found.status == "approved":
        if problem := await _approver_problem(db, run, found):
            found.status = "rejected"
            return _refuse(action, problem)
        found.status, found.used_at = "used", _now()
        store.add_event(db, run, "approval_used", {"approval_id": found.id, "tool": found.tool})
        return Answer(go=True)
    return Answer(refusal={
        "rejected": "the user did not approve it",
        "expired": f"the user didn't answer within {VALID_MINUTES} minutes",
    }.get(found.status, "its approval was already used"))


async def _ask(db, run: AgentRun, call_key: str, action: policy.Action, digest: str) -> Answer:
    asked = (await db.execute(
        select(func.count()).select_from(ActionApproval).where(ActionApproval.run_id == run.id))).scalar_one()
    if asked >= MAX_PER_RUN:
        return _refuse(action, "this task has asked for too many approvals")
    before = (await db.execute(
        select(RunEffect.tool).where(RunEffect.run_id == run.id).order_by(RunEffect.created_at))).scalars()
    shown = redact(action.arguments)
    approval = ActionApproval(
        run_id=run.id, call_key=call_key, user_id=run.user_id, agent_id=run.agent_id, tool=action.tool,
        kind=action.kind, touch_id=action.touch_id, digest=digest, policy_version=policy.policy_version(),
        target=redact_text(action.target), arguments=shown, hidden=shown != action.arguments,
        already_used=list(dict.fromkeys(before)),
        expires_at=_now() + text(f"interval '{VALID_MINUTES} minutes'"),
    )
    db.add(approval)
    run.enforced = True  # a rejected action mustn't run because the setting was changed meanwhile
    await db.flush()
    store.add_event(db, run, "approval_requested", {
        "approval_id": approval.id, "tool": action.tool, "kind": action.kind, "touch_id": action.touch_id})
    gate_stats.count(action.tool, action.kind, "asked")
    return Answer(waiting_for=approval.id)


async def _passed(db, approval: ActionApproval) -> bool:
    return (await db.execute(
        select(ActionApproval.expires_at <= _now()).where(ActionApproval.id == approval.id))).scalar_one()


def _expire(db, run: AgentRun, approval: ActionApproval) -> None:
    approval.status = "expired"
    gate_stats.count(approval.tool, approval.kind, "expired")
    store.add_event(db, run, "approval_expired", {"approval_id": approval.id, "tool": approval.tool})


async def _approver_problem(db, run: AgentRun, approval: ActionApproval) -> str | None:
    """Whoever approved may have lost the right to since."""
    from app.models.user import User

    user = await db.get(User, approval.decided_by, populate_existing=True) if approval.decided_by else None
    if user is None or not user.is_active or user.id != run.user_id:
        return "the person who approved it can't approve any more"
    if approval.touch_id or approval.decided_via == DEVICE:
        device = await db.get(ApprovalDevice, approval.device_id, populate_existing=True) if approval.device_id else None
        if device is None or device.status != "active" or device.user_id != user.id:
            return "the device that approved it was removed"
    return None


async def still_pending(db, ids: set[str]) -> bool:
    """Whether a run that stopped to ask still has to wait for all of these."""
    open_ = (await db.execute(select(func.count()).select_from(ActionApproval).where(
        ActionApproval.id.in_(ids), ActionApproval.status == "pending"))).scalar_one()
    return open_ == len(ids)


async def withdraw(db, run_id: str) -> None:
    """The run ended: nothing of it may be approved or used any more."""
    await db.execute(update(ActionApproval).where(
        ActionApproval.run_id == run_id, ActionApproval.status.in_(("pending", "approved"))).values(status="withdrawn"))


async def expire() -> int:
    """Close questions nobody answered, and let their runs go on without the action."""
    async with store.session() as db:
        due = (await db.execute(select(ActionApproval.id, ActionApproval.run_id).where(
            ActionApproval.status == "pending", ActionApproval.expires_at <= _now()).limit(50))).all()
    done = 0
    for approval_id, run_id in due:
        async with store.locking() as db:
            run = (await db.execute(select(AgentRun).where(AgentRun.id == run_id).with_for_update())).scalar_one_or_none()
            approval = await _locked(db, approval_id)
            if run is None or approval is None or approval.status != "pending":
                continue
            _expire(db, run, approval)
            store.continue_waiting(db, run)
            await db.commit()
            done += 1
        store.notify(run_id)
    return done


# ── The person's side ────────────────────────────────────────────────────────


async def _locked(db, approval_id: str) -> ActionApproval | None:
    return (await db.execute(select(ActionApproval).where(
        ActionApproval.id == approval_id).with_for_update())).scalar_one_or_none()


async def list_open(user_id: str, run_id: str | None = None) -> list[ActionApproval]:
    async with store.session() as db:
        query = select(ActionApproval).where(
            ActionApproval.user_id == user_id, ActionApproval.status == "pending", ActionApproval.expires_at > _now())
        if run_id:
            query = query.where(ActionApproval.run_id == run_id)
        return list((await db.execute(query.order_by(ActionApproval.created_at))).scalars())


async def get(approval_id: str, user_id: str) -> ActionApproval | None:
    async with store.session() as db:
        found = await db.get(ActionApproval, approval_id)
        return found if found is not None and found.user_id == user_id else None


async def agent_of(approval_id: str) -> str | None:
    async with store.session() as db:
        found = await db.get(ActionApproval, approval_id)
        return found.agent_id if found else None


async def user_of(approval_id: str) -> str | None:
    async with store.session() as db:
        found = await db.get(ActionApproval, approval_id)
        return found.user_id if found else None


def signed_text(approval: ActionApproval) -> bytes:
    """What a device signs. One approval takes one decision, so a copy of the signature is worthless."""
    return f"sutra-approve-v1\n{approval.id}\n{approval.digest}\n{int(approval.expires_at.timestamp())}".encode()


async def decide(
    approval_id: str, user_id: str, approve: bool, digest: str | None, *, via: str,
    device_id: str | None = None, signature: str | None = None,
) -> ActionApproval:
    """Answer a pending question. ``digest`` is what the person was shown; only a reject may leave it out."""
    async with store.session() as db:
        seen = await db.get(ActionApproval, approval_id)
        if seen is None or seen.user_id != user_id:
            raise Denied("Approval not found", 404)
        run_id = seen.run_id
    async with store.locking() as db:
        run = (await db.execute(select(AgentRun).where(AgentRun.id == run_id).with_for_update())).scalar_one_or_none()
        approval = await _locked(db, approval_id)
        if run is None or approval is None:
            raise Denied("Approval not found", 404)
        if approval.status != "pending":
            raise Denied(f"This was already answered ({approval.status}).")
        if await _passed(db, approval):
            _expire(db, run, approval)
            store.continue_waiting(db, run)
            await db.commit()
            store.notify(run_id)
            raise Denied("This request has expired. The agent can ask again.", 410)
        if digest is not None and digest != approval.digest:
            raise Denied("The action isn't the one that was shown.")
        if approve:
            if digest is None:
                raise Denied("An approval has to name the action that was shown.", 422)
            if signature or device_id:
                await _verify(db, approval, device_id, signature)
                via = DEVICE
            elif approval.touch_id:
                raise Denied("This action needs Touch ID on your Mac.", 403)
            elif via not in (SESSION, SCREEN):
                raise Denied("This action can only be approved by a signed-in person or with Touch ID.", 403)
        approval.status = "approved" if approve else "rejected"
        approval.decided_by, approval.decided_via, approval.decided_at = user_id, via, _now()
        approval.device_id = device_id if via == DEVICE else None
        approval.signature = signature if via == DEVICE and approval.kind == policy.DESKTOP else None
        store.add_event(db, run, "approval_decided", {
            "approval_id": approval.id, "tool": approval.tool, "approved": approve, "via": via})
        store.continue_waiting(db, run)
        audit(db, user_id, f"action.{approval.status}", "action_approval", approval.id, {
            "tool": approval.tool, "kind": approval.kind, "run_id": approval.run_id, "digest": approval.digest,
            "via": via, "device_id": approval.device_id})
        await db.commit()
        await db.refresh(approval)
    gate_stats.count(approval.tool, approval.kind, approval.status)
    store.notify(run_id)
    return approval


def audit(db, user_id: str | None, action: str, resource_type: str, resource_id: str, details: dict | None = None) -> None:
    """Unlike record_audit this can fail: a decision without its record must not happen."""
    db.add(AuditLog(
        actor_type="user", actor_id=user_id, action=action, resource_type=resource_type, resource_id=resource_id,
        details=json.dumps(details) if details else None, request_id=get_request_id() or None,
        created_at=datetime.now(timezone.utc)))


# ── Devices ──────────────────────────────────────────────────────────────────


def _public_key(encoded: str):
    from cryptography.hazmat.primitives.asymmetric import ec

    raw = base64.b64decode(encoded, validate=True)
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)


def fingerprint(public_key: str) -> str:
    """Eight characters shown by the Mac and typed by the person who confirms it."""
    return hashlib.sha256(base64.b64decode(public_key)).hexdigest()[:8].upper()


async def _verify(db, approval: ActionApproval, device_id: str | None, signature: str | None) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    device = await db.get(ApprovalDevice, device_id) if device_id else None
    if device is None or device.user_id != approval.user_id or device.status != "active":
        raise Denied("This Mac isn't confirmed for approvals.", 403)
    try:
        _public_key(device.public_key).verify(
            base64.b64decode(signature or "", validate=True), signed_text(approval), ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError, binascii.Error) as e:
        raise Denied("The Touch ID confirmation doesn't match this action.", 403) from e
    device.last_used_at = _now()


async def add_device(user_id: str, name: str, public_key: str) -> ApprovalDevice:
    """A Mac introduces itself. It can't approve anything until a signed-in person confirms it."""
    try:
        _public_key(public_key)
    except (ValueError, binascii.Error) as e:
        raise Denied("Not a P-256 public key.", 422) from e
    async with store.session() as db:
        found = (await db.execute(
            select(ApprovalDevice).where(ApprovalDevice.public_key == public_key))).scalar_one_or_none()
        if found is not None:
            if found.user_id != user_id or found.status == "revoked":
                raise Denied("This key can't be used.", 403)
            return found
        waiting = (await db.execute(select(func.count()).select_from(ApprovalDevice).where(
            ApprovalDevice.user_id == user_id, ApprovalDevice.status == "pending"))).scalar_one()
        if waiting >= 5:
            raise Denied("Too many unconfirmed devices. Remove some first.", 429)
        device = ApprovalDevice(user_id=user_id, name=name[:100], public_key=public_key)
        db.add(device)
        await db.commit()
        return device


async def devices(user_id: str) -> list[ApprovalDevice]:
    async with store.session() as db:
        return list((await db.execute(select(ApprovalDevice).where(
            ApprovalDevice.user_id == user_id).order_by(ApprovalDevice.created_at))).scalars())


async def change_device(user_id: str, device_id: str, status: str, code: str | None = None) -> ApprovalDevice:
    """Confirm (``active``) or remove (``revoked``). Removal is final; the Mac makes a new key."""
    async with store.session() as db:
        device = (await db.execute(select(ApprovalDevice).where(
            ApprovalDevice.id == device_id, ApprovalDevice.user_id == user_id).with_for_update())).scalar_one_or_none()
        if device is None:
            raise Denied("Device not found", 404)
        if status == "active":
            if device.status != "pending":
                raise Denied(f"This device is already {device.status}.")
            if (code or "").strip().upper() != fingerprint(device.public_key):
                raise Denied("The code doesn't match the one on the Mac.", 403)
            device.confirmed_at = _now()
        device.status = status
        audit(db, user_id, f"approval_device.{status}", "approval_device", device.id)
        await db.commit()
        await db.refresh(device)
        return device
