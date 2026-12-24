"""Leases, fenced writes, events and API operations for durable runs.

Every write by an executor goes through ``fenced``: it locks the run's row and
checks that the executor still holds the current lease token. Claiming a run
raises the token, so an executor that was asleep or cut off can neither write
nor start another tool once someone else has taken over. Times come from the
database: a process clock can stop while the Mac sleeps.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from app.core import action_policy
from app.core.conversation_window import PrivateConversation
from app.core.turn_run import UnsafeToRetry
from app.db.session import async_session_factory
from app.models.action_approval import ActionApproval
from app.models.agent_run import (
    FINISHED,
    AgentRun,
    RunCheckpoint,
    RunCheckpointWrite,
    RunEffect,
    RunEvent,
)
from app.models.base import generate_uuid
from app.models.conversation import Conversation

UNRESOLVED = ("intended", "unknown")


class LeaseLost(UnsafeToRetry):
    """Another executor owns the run now, or it was ended."""


class RunConflict(Exception):
    """The request can't be applied to the run as it stands (HTTP ``status``)."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Lease:
    run_id: str
    token: int


def setting(key: str) -> Any:
    from app.core.system_settings import sys_settings

    return sys_settings.get(key)


def session():
    return async_session_factory()


@asynccontextmanager
async def locking():
    """A session for changing runs. Its lock can't outlive a process that stops responding:
    the database ends a transaction in which nothing happens for two leases."""
    async with session() as db:
        limit = round(float(setting("runs_lease_seconds")) * 2000)
        await db.execute(select(func.set_config("idle_in_transaction_session_timeout", str(limit), True)))
        yield db


# ── Wake-ups within this process (other processes poll) ──────────────────────

_listeners: dict[str, set[asyncio.Event]] = defaultdict(set)


@asynccontextmanager
async def listen(run_id: str):
    """An event set whenever this process changes the run."""
    event = asyncio.Event()
    _listeners[run_id].add(event)
    try:
        yield event
    finally:
        _listeners[run_id].discard(event)
        if not _listeners[run_id]:
            _listeners.pop(run_id, None)


def notify(run_id: str) -> None:
    for event in _listeners.get(run_id, ()):
        event.set()


def control(run_id: str) -> str:
    """Listener key for pause and cancel requests only."""
    return f"control:{run_id}"


# ── Events ───────────────────────────────────────────────────────────────────


def add_event(db, run: AgentRun, type_: str, data: dict | None = None, content: str | None = None) -> int:
    """Append an event. The caller holds the run's row lock, so numbers follow commit order."""
    run.last_seq += 1
    db.add(RunEvent(run_id=run.id, seq=run.last_seq, type=type_, data=data or {}, content=content))
    return run.last_seq


async def events_after(run_id: str, after: int, limit: int = 500) -> list[RunEvent]:
    async with session() as db:
        return list((await db.execute(
            select(RunEvent).where(RunEvent.run_id == run_id, RunEvent.seq > after)
            .order_by(RunEvent.seq).limit(limit)
        )).scalars())


# ── Leases ───────────────────────────────────────────────────────────────────


@asynccontextmanager
async def fenced(lease: Lease):
    """Yield (db, run) with the run locked; commits on success, raises LeaseLost if stale."""
    async with locking() as db:
        run = (await db.execute(
            select(AgentRun).where(
                AgentRun.id == lease.run_id, AgentRun.lease_token == lease.token, AgentRun.status == "running",
            ).with_for_update()
        )).scalar_one_or_none()
        if run is None:
            raise LeaseLost("this run is no longer held by this executor")
        yield db, run
        await db.commit()
    notify(lease.run_id)


async def claim(
    owner: str, interactive: bool = True, background: bool = True, holding: Iterable[str] = (),
) -> AgentRun | None:
    """Take the next waiting run, or one whose executor stopped renewing its lease.

    ``holding``: runs this executor is still working on. After the Mac wakes their
    leases look expired until they are renewed, and must not count as crashed.
    """
    other = aliased(AgentRun)
    kinds = [flag for flag, wanted in ((False, interactive), (True, background)) if wanted]
    if not kinds:
        return None
    async with locking() as db:
        run = (await db.execute(
            select(AgentRun).where(
                AgentRun.background.in_(kinds),
                AgentRun.id.not_in(list(holding)),
                or_(AgentRun.status == "queued",
                    (AgentRun.status == "running") & (AgentRun.lease_expires_at < func.now())),
                or_(AgentRun.conversation_id.is_(None), ~exists().where(
                    other.conversation_id == AgentRun.conversation_id, other.status == "running",
                    other.id != AgentRun.id,
                )),
            )
            .order_by(AgentRun.background, AgentRun.created_at, AgentRun.id)
            .limit(1).with_for_update(skip_locked=True)
        )).scalar_one_or_none()
        if run is None:
            return None
        run.crashes += run.status == "running"
        run.status, run.lease_owner = "running", owner
        run.lease_token += 1
        run.lease_expires_at = func.now() + timedelta(seconds=float(setting("runs_lease_seconds")))
        run.attempt += 1
        if run.attempt == 1 and run.deadline_at and (run.request or {}).get("automation"):
            run.deadline_at = func.now() + (run.deadline_at - run.created_at)  # the queue isn't the step's fault
        run.started_at = run.started_at or func.now()
        add_event(db, run, "started" if run.attempt == 1 else "resumed",
                  {"attempt": run.attempt, "keep_text_through_seq": run.safe_seq})
        try:
            await db.commit()
        except IntegrityError:  # another executor started this conversation's other run
            return None
        await db.refresh(run)
    notify(run.id)
    return run


async def renew(lease: Lease) -> AgentRun | None:
    """Extend the lease; None once someone else holds the run.

    An expired lease nobody took (the whole Mac slept) is simply extended: the
    token is unchanged, so no other executor has touched the run.
    """
    async with locking() as db:
        run = (await db.execute(
            update(AgentRun)
            .where(AgentRun.id == lease.run_id, AgentRun.lease_token == lease.token, AgentRun.status == "running")
            .values(lease_expires_at=func.now() + timedelta(seconds=float(setting("runs_lease_seconds"))))
            .returning(AgentRun)
        )).scalar_one_or_none()
        await db.commit()
        return run


# ── API operations ───────────────────────────────────────────────────────────


def request_hash(request: dict) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _same(run: AgentRun, request: dict) -> AgentRun:
    if run.request_hash != request_hash(request):
        raise RunConflict("This Idempotency-Key was already used for a different request.", 422)
    return run


async def find(user_id: str, key: str, request: dict) -> AgentRun | None:
    """The run this user already made with the key, if any."""
    async with session() as db:
        run = (await db.execute(
            select(AgentRun).where(AgentRun.user_id == user_id, AgentRun.idempotency_key == key)
        )).scalar_one_or_none()
    return _same(run, request) if run else None


async def create(
    user_id: str, key: str, request: dict, *, private: bool, capabilities: list[str], enforced: bool = False
) -> tuple[AgentRun, bool]:
    """Create a run, or return the one this user already made with the key: (run, created)."""
    seconds = request.get("deadline_seconds") or int(setting("runs_deadline_seconds"))
    async with session() as db:
        run_id = (await db.execute(
            insert(AgentRun).values(
                id=generate_uuid(), user_id=user_id, idempotency_key=key, request_hash=request_hash(request),
                agent_id=request["agent_id"], request=request, background=bool(request.get("background")),
                tentative=bool(request.get("tentative")),
                private=private, capabilities=capabilities,
                enforced=enforced or bool(request.get("background")) or action_policy.enforced(),
                deadline_at=func.now() + timedelta(seconds=seconds),
            ).on_conflict_do_nothing(constraint="uq_agent_runs_user_key").returning(AgentRun.id)
        )).scalar_one_or_none()
        if run_id is None:
            run = (await db.execute(
                select(AgentRun).where(AgentRun.user_id == user_id, AgentRun.idempotency_key == key)
            )).scalar_one()
            return _same(run, request), False
        run = (await db.execute(select(AgentRun).where(AgentRun.id == run_id).with_for_update())).scalar_one()
        conversation = None
        if request.get("conversation_id"):
            conversation = await db.get(Conversation, request["conversation_id"])
            # Another agent's conversation may hold what this agent must not see.
            if conversation is None or conversation.agent_id != run.agent_id:
                raise RunConflict("Conversation not found", 404)
            if conversation.private and not private:
                raise RunConflict(str(PrivateConversation()))
        elif not request.get("automation"):  # its steps aren't conversations
            conversation = Conversation(agent_id=run.agent_id, title=request["message"][:100], source="ui",
                                        private=private)
            db.add(conversation)
            await db.flush()
        if conversation is not None and (request.get("untrusted") or conversation.untrusted):
            conversation.untrusted = run.enforced = True
        run.conversation_id = conversation.id if conversation else None
        add_event(db, run, "queued", {"conversation_id": run.conversation_id})
        await db.commit()
        await db.refresh(run)
        return run, True


async def holds_foreign_text(conversation_id: str | None) -> bool:
    """Whether another agent's text is in it, so that a request there may not be the person's own."""
    async with session() as db:
        return bool((await db.execute(select(Conversation.untrusted).where(Conversation.id == conversation_id))).scalar())


async def get(run_id: str, user_id: str) -> AgentRun | None:
    async with session() as db:
        return (await db.execute(
            select(AgentRun).where(AgentRun.id == run_id, AgentRun.user_id == user_id)
        )).scalar_one_or_none()


async def effects_of(db, run_id: str) -> list[RunEffect]:
    return list((await db.execute(
        select(RunEffect).where(RunEffect.run_id == run_id).order_by(RunEffect.created_at, RunEffect.id)
    )).scalars())


async def _locked(db, run_id: str, user_id: str) -> AgentRun:
    run = (await db.execute(
        select(AgentRun).where(AgentRun.id == run_id, AgentRun.user_id == user_id).with_for_update()
    )).scalar_one_or_none()
    if run is None:
        raise RunConflict("Run not found", 404)
    return run


async def request_stop(run_id: str, user_id: str, kind: str) -> AgentRun:
    """Pause or cancel. Takes effect at once unless a tool with effects is running."""
    target = {"pause": "paused", "cancel": "cancelled"}[kind]
    async with locking() as db:
        run = await _locked(db, run_id, user_id)
        if run.status == target:
            return run
        if run.tentative and kind == "cancel" and run.status != "running":
            from app.core.runs.conversation import forget

            await end(db, run, target)
            await forget(db, run)
        elif run.status in FINISHED:
            raise RunConflict(f"The run has already ended ({run.status}).")
        elif run.status == "running":
            if run.stop_requested != "cancel":  # a cancel is never weakened to a pause
                run.stop_requested = kind
                add_event(db, run, f"{kind}_requested")
        else:
            await end(db, run, target)
        await db.commit()
        await db.refresh(run)
    notify(run_id)
    notify(control(run_id))
    return run


async def resume(run_id: str, user_id: str) -> AgentRun:
    async with locking() as db:
        run = await _locked(db, run_id, user_id)
        if run.status in ("queued", "running") and run.stop_requested is None:
            return run
        if run.status != "paused":
            raise RunConflict(f"Only a paused run can be resumed (this one is {run.status}).")
        _requeue(db, run)
        await db.commit()
        await db.refresh(run)
    notify(run_id)
    return run


def _requeue(db, run: AgentRun) -> None:
    now = datetime.now(timezone.utc)
    since = run.paused_at or run.finished_at
    if run.deadline_at and since:
        run.deadline_at += now - since  # waiting for a person doesn't use up the run's time
    run.status, run.paused_at, run.finished_at, run.stop_requested = "queued", None, None, None
    run.error = run.error_code = None
    add_event(db, run, "queued", {"again": True})


def continue_waiting(db, run: AgentRun) -> None:
    """A question was answered, or nobody did in time."""
    if run.status == "waiting_approval":
        _requeue(db, run)


async def resolve_effect(
    run_id: str, effect_id: str, user_id: str, outcome: str, note: str | None, resume_run: bool
) -> AgentRun:
    """A person says whether an uncertain action happened. Optionally continue the run after the last one."""
    async with locking() as db:
        run = await _locked(db, run_id, user_id)
        effect = await db.get(RunEffect, effect_id)
        if effect is None or effect.run_id != run_id:
            raise RunConflict("Effect not found", 404)
        if effect.status != "resolved" or effect.resolution != outcome:
            if effect.status != "unknown":
                raise RunConflict(f"This action isn't waiting for an answer ({effect.status}).")
            effect.status, effect.resolution, effect.note = "resolved", outcome, note
            effect.resolved_by, effect.resolved_at = user_id, func.now()
            add_event(db, run, "effect_resolved", {"effect_id": effect.id, "tool": effect.tool, "outcome": outcome})
            await db.flush()
        if resume_run and run.status == "outcome_unknown":
            if await unresolved(db, run_id):
                raise RunConflict("Other actions of this run still need an answer.")
            if not await _has_steps(db, run_id):
                raise RunConflict("The run's saved steps were deleted, so it can't continue.")
            _requeue(db, run)
        await db.commit()
        await db.refresh(run)
    notify(run_id)
    return run


async def unresolved(db, run_id: str) -> int:
    return (await db.execute(
        select(func.count()).select_from(RunEffect).where(
            RunEffect.run_id == run_id, RunEffect.status.in_(UNRESOLVED), RunEffect.read_only.is_(False))
    )).scalar_one()


async def _has_steps(db, run_id: str) -> bool:
    return (await db.execute(
        select(RunCheckpoint.run_id).where(RunCheckpoint.run_id == run_id).limit(1)
    )).first() is not None


async def end(db, run: AgentRun, status: str, *, error: str | None = None, code: str | None = None,
               text_: str | None = None) -> None:
    """Move a locked run to ``status``. An action without a known result decides the status."""
    for effect in (await db.execute(
        select(RunEffect).where(RunEffect.run_id == run.id, RunEffect.status == "intended")
    )).scalars():
        if status in ("queued", "paused", "waiting_approval"):
            continue  # decided when the run continues
        effect.status = "failed" if effect.read_only else "unknown"
        if not effect.read_only:
            add_event(db, run, "effect_unknown", {"effect_id": effect.id, "tool": effect.tool})
    await db.flush()
    if status in FINISHED and await unresolved(db, run.id):
        status = "outcome_unknown"
    run.status, run.lease_owner, run.lease_expires_at, run.stop_requested = status, None, None, None
    run.result, run.error, run.error_code = text_, error, code
    if status in ("paused", "waiting_approval"):
        run.paused_at = func.now()
    elif status in FINISHED:
        from app.core.action_approvals import withdraw

        await withdraw(db, run.id)
        run.finished_at = func.now()
        if status != "outcome_unknown":  # those can continue once a person has answered
            await drop_steps(db, run.id)
    add_event(db, run, status, {"error_code": code} if code else {},
              text_ if status == "succeeded" else error or text_)


async def drop_steps(db, run_id: str) -> None:
    for table in (RunCheckpointWrite, RunCheckpoint):
        await db.execute(delete(table).where(table.run_id == run_id))


# ── Retention ────────────────────────────────────────────────────────────────


async def purge() -> dict[str, int]:
    """Empty private content, then delete old metadata. Unresolved effects are always kept."""
    now = datetime.now(timezone.utc)
    content_before = now - timedelta(days=float(setting("runs_content_retention_days")))
    events_before = now - timedelta(days=float(setting("runs_event_retention_days")))
    out = {}
    async with session() as db:
        # An unfinished run still needs its request and steps; only its old events are emptied.
        out["events_emptied"] = (await db.execute(
            update(RunEvent).where(RunEvent.created_at < content_before, RunEvent.content.is_not(None))
            .values(content=None)
        )).rowcount
        old = select(AgentRun.id).where(
            AgentRun.status.in_(FINISHED), AgentRun.content_purged_at.is_(None),
            # Deleting a conversation deletes what its runs said, too.
            or_(AgentRun.finished_at < content_before,
                AgentRun.conversation_id.is_(None) & AgentRun.idempotency_key.not_like("auto-%")),
        )
        ids = list((await db.execute(old)).scalars())
        if ids:
            await db.execute(update(RunEvent).where(RunEvent.run_id.in_(ids)).values(content=None))
            await db.execute(update(RunEffect).where(
                RunEffect.run_id.in_(ids), RunEffect.status.not_in(UNRESOLVED)
            ).values(arguments=None, result=None, note=None))
            await db.execute(update(ActionApproval).where(ActionApproval.run_id.in_(ids)).values(
                arguments=None, target=None))
            for table in (RunCheckpointWrite, RunCheckpoint):
                await db.execute(delete(table).where(table.run_id.in_(ids)))
            await db.execute(update(AgentRun).where(AgentRun.id.in_(ids)).values(
                request=None, result=None, error=None, content_purged_at=func.now()))
        # Effects answered after the rest was emptied.
        await db.execute(update(RunEffect).where(
            RunEffect.status == "resolved", RunEffect.resolved_at < content_before,
            RunEffect.run_id.in_(select(AgentRun.id).where(AgentRun.content_purged_at.is_not(None))),
        ).values(arguments=None, result=None, note=None))
        out["runs_emptied"] = len(ids)
        waiting = exists().where(RunEffect.run_id == AgentRun.id, RunEffect.status.in_(UNRESOLVED),
                                 RunEffect.read_only.is_(False))
        out["events_deleted"] = (await db.execute(
            delete(RunEvent).where(RunEvent.created_at < events_before, RunEvent.run_id.in_(
                select(AgentRun.id).where(AgentRun.status.in_(FINISHED))))
        )).rowcount
        out["runs_deleted"] = (await db.execute(
            delete(AgentRun).where(AgentRun.status.in_(FINISHED), AgentRun.finished_at < events_before, ~waiting)
        )).rowcount
        from app.core import automations, reviews

        await reviews.purge(db, content_before, events_before)
        out["automations_deleted"] = await automations.purge(db, content_before, events_before)
        await db.commit()
    return out


async def counts() -> dict[str, int]:
    async with session() as db:
        rows = await db.execute(select(AgentRun.status, func.count()).group_by(AgentRun.status))
        return dict(rows.all())
