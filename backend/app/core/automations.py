"""Durable automations: jobs, workflows, triggers and check-ins that survive restarts and can wait.

An execution is a row in ``automation_runs``. Its steps run an ordinary coroutine (``STEPS``) that
asks ``Flow.agent`` for an agent's answer. The answer comes from a durable run (app/core/runs) whose
key is fixed by the execution and the step, so asking again finds the same run. While that run
hasn't ended, ``Flow.agent`` raises ``Waiting``: the coroutine ends and only the row stays, so an
approval that takes minutes, or a gate that takes a day, holds no model, task or lease. When the
run has ended the coroutine starts again from its saved state and gets the answer.

What a step may do, in this order:
  1. read; 2. ``flow.agent(...)``; 3. ``flow.save()`` what came out of it;
  4. ``flow.once(name)`` right before an effect outside Sutra that no agent run covers. If the
     process dies during that effect, the execution ends as ``outcome_unknown``; it isn't repeated;
  5. ``flow.finish(...)``, whose changes are stored in the same transaction as the end.

New automations use this, and all of them once the gate is enforced (``wanted``). Those from before
S3 keep running in memory until then, so that nothing changes for them during the audit.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.core import action_policy, vault
from app.core.execution_profile import agent_is_private, held_capabilities, is_private, profile_scope
from app.core.priority import background_scope
from app.core.redact import redact_text
from app.core.runs import store
from app.models.agent_run import AgentRun, RunEffect
from app.models.automation import FINISHED, AutomationRun
from app.models.base import generate_uuid

logger = logging.getLogger(__name__)

_POLL_SECONDS = 2.0
_MAX_CRASHES = 3
_AT_ONCE = 4
_WHILE_RUNNING = ("queued", "running", "waiting", "waiting_gate")

STEPS: dict[str, Callable[[Flow], Awaitable[None]]] = {}


class Waiting(BaseException):
    """The step can't go on until these runs have ended. Not an Exception, so no step catches it by accident."""

    def __init__(self, runs: set[str]):
        super().__init__("waiting for agent runs")
        self.runs = runs


class Stop(Exception):
    """The execution ends here, with this status."""

    def __init__(self, message: str, status: str = "failed"):
        super().__init__(message)
        self.status = status


class LeaseLost(BaseException):
    """Another process has the execution now, or it was cancelled."""


@dataclass(frozen=True)
class Answer:
    ok: bool
    text: str


# The execution a coroutine belongs to, for code that also runs outside of one.
current: ContextVar[Flow | None] = ContextVar("automation", default=None)
# The user for whom an agent is acting, so that what it creates belongs to them.
acting_for: ContextVar[str | None] = ContextVar("acting_for", default=None)


def wanted(enforce_approvals: bool) -> bool:
    """Without the executors it runs in memory, where actions that need approval are refused."""
    from app.core.runs.executor import run_executor

    return (bool(enforce_approvals) or action_policy.enforced()) and executor.running and run_executor.running


async def owner(db: Any, user_id: str | None) -> str:
    """Who is asked for approvals: whoever set it up, else the first administrator or user."""
    from app.models.user import User

    if user_id:
        return user_id  # even if inactive: then its runs are refused, not given to someone else
    found = (await db.execute(select(User.id).where(User.is_active).order_by(
        text("(role::text = 'admin') DESC"), User.created_at, User.id).limit(1))).scalar_one_or_none()
    if found is None:
        raise Stop("There is no user who could approve its actions.")
    return found


# ── Starting and stopping ────────────────────────────────────────────────────


async def start(
    kind: str, source_id: str, name: str, state: dict, *, user_id: str | None, private: bool,
    key: str | None = None, unless_running: bool = False, prepare: Callable[[Any], Awaitable[dict]] | None = None,
    gate_approved: bool = False, db: Any = None,
) -> str | None:
    """Start an execution. Returns its id, or None if the key was used or one is still under way.

    ``key``: one time of a schedule, so that a restart or a second process can't start it again.
    ``prepare``: changes the state in the transaction that creates the row.
    """
    if db is None:
        async with store.session() as db:
            out = await start(kind, source_id, name, state, user_id=user_id, private=private, key=key,
                              unless_running=unless_running, prepare=prepare, gate_approved=gate_approved, db=db)
            await db.commit()
        executor.wake()
        return out
    if unless_running:
        # Two starts of the same automation wait for each other here.
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"{kind}:{source_id}", 0))))
        if (await db.execute(select(AutomationRun.id).where(
                AutomationRun.kind == kind, AutomationRun.source_id == source_id,
                AutomationRun.status.in_(_WHILE_RUNNING)).limit(1))).first():
            logger.info("%s %s is still under way, so it isn't started again", kind, source_id)
            return None
    id_ = (await db.execute(insert(AutomationRun).values(
        id=generate_uuid(), kind=kind, source_id=source_id, name=name[:200], user_id=await owner(db, user_id),
        idempotency_key=key or f"{kind}:{source_id}:{uuid.uuid4().hex}", private=private or is_private(),
        status="queued", waiting_on=[], gate_approved=gate_approved, lease_token=0, crashes=0,
    ).on_conflict_do_nothing(index_elements=["idempotency_key"]).returning(AutomationRun.id))).scalar_one_or_none()
    if id_ is None:
        return None
    if prepare:
        state = await prepare(db)
    await db.execute(update(AutomationRun).where(AutomationRun.id == id_).values(state=_seal(state)))
    return id_


_tasks: set[asyncio.Task] = set()


async def begin(enforce_approvals: bool, work: Awaitable) -> None:
    """For requests that start something: a durable one is stored before they are answered, others run on by themselves."""
    if wanted(enforce_approvals):
        await work
        return
    task = asyncio.create_task(work)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def this_minute(kind: str, source_id: str) -> str:
    """Key for a start by the scheduler. Cron and interval times are whole minutes apart."""
    return f"{kind}:{source_id}:{int(time.time() // 60)}"


async def cancel(id_: str, user_id: str) -> AutomationRun | None:
    async with store.session() as db:
        row = (await db.execute(select(AutomationRun).where(
            AutomationRun.id == id_, AutomationRun.user_id == user_id).with_for_update())).scalar_one_or_none()
        if row is None or row.status in FINISHED:
            return row
        _end(row, "cancelled", "Cancelled.")
        await db.commit()
        await db.refresh(row)
        runs = (await db.execute(select(AgentRun.id, AgentRun.status).where(
            AgentRun.user_id == user_id, AgentRun.idempotency_key.startswith(_run_key(id_, "")[:41]),
            AgentRun.status.not_in(("succeeded", "failed", "cancelled", "outcome_unknown"))))).all()
        from app.models.approval_request import ApprovalRequest, ApprovalStatus
        from app.models.workflow import Workflow

        gates = (await db.execute(update(ApprovalRequest).where(
            ApprovalRequest.status == ApprovalStatus.pending.value,
            ApprovalRequest.context["automation"].as_string() == id_,
        ).values(status=ApprovalStatus.expired.value).returning(ApprovalRequest.workflow_id))).scalars().all()
        await db.execute(update(Workflow).where(Workflow.id.in_(gates)).values(last_run_status="cancelled"))
        await db.commit()
    for run_id, _ in runs:
        try:
            await store.request_stop(run_id, user_id, "cancel")
        except store.RunConflict:
            pass  # it has just ended
    await _ended(row)
    return row


async def settle(id_: str, user_id: str, outcome: str) -> AutomationRun | None:
    """It was cut off during an effect and has ended. A person says whether that happened; nothing starts again."""
    async with store.session() as db:
        row = (await db.execute(select(AutomationRun).where(
            AutomationRun.id == id_, AutomationRun.user_id == user_id, AutomationRun.status == "outcome_unknown",
        ).with_for_update())).scalar_one_or_none()
        if row is not None and row.settled != outcome:
            from app.core.action_approvals import audit

            row.settled, row.settled_at = outcome, func.now()
            audit(db, user_id, "automation.settled", "automation", id_, {"outcome": outcome})
            await db.commit()
            await db.refresh(row)
        return row


async def give_up(id_: str, user_id: str, reason: str) -> None:
    """End one that waits for an agent run that can't go on."""
    async with store.session() as db:
        row = (await db.execute(select(AutomationRun).where(
            AutomationRun.id == id_, AutomationRun.user_id == user_id, AutomationRun.status == "waiting",
        ).with_for_update())).scalar_one_or_none()
        if row is not None:
            _end(row, "failed", reason)
            await _show_end(db, row)
            await db.commit()


async def answered(db: Any, id_: str, approved: bool, reason: str) -> None:
    """A person answered the gate, or its time ran out. In the transaction that records the answer."""
    row = (await db.execute(select(AutomationRun).where(AutomationRun.id == id_).with_for_update())).scalar_one_or_none()
    if row is None or row.status != "waiting_gate":
        return
    if approved:
        row.status, row.gate_approved = "queued", True
    else:
        _end(row, "cancelled", reason)
        await _show_end(db, row)


async def wait(id_: str, seconds: float) -> AutomationRun:
    """For callers that need the outcome. Holds nothing but this coroutine."""
    async with asyncio.timeout(seconds):
        while True:
            async with store.session() as db:
                row = await db.get(AutomationRun, id_)
            if row is None or row.status in FINISHED:
                return row
            await asyncio.sleep(0.5)


async def of_runs(run_ids: list[str]) -> dict[str, dict]:
    """Which executions these agent runs belong to: {run id: {id, name}}."""
    async with store.session() as db:
        keys = dict((await db.execute(select(AgentRun.id, AgentRun.idempotency_key).where(
            AgentRun.id.in_(run_ids), AgentRun.idempotency_key.startswith("auto-")))).all())
        owners = {run: key[5:41] for run, key in keys.items()}
        names = dict((await db.execute(select(AutomationRun.id, AutomationRun.name).where(
            AutomationRun.id.in_(owners.values())))).all())
    return {run: {"id": id_, "name": names[id_]} for run, id_ in owners.items() if id_ in names}


def kept(row: AutomationRun) -> dict:
    return json.loads(vault.unseal(row.state.encode())) if row.state else {}


def _seal(state: dict) -> str:
    return vault.seal(json.dumps(state).encode()).decode()


def _run_key(id_: str, path: str) -> str:
    return f"auto-{id_}-{hashlib.sha256(path.encode()).hexdigest()[:32]}"


def _end(row: AutomationRun, status: str, error: str | None) -> None:
    row.status, row.error, row.finished_at = status, redact_text(error) if error else None, func.now()
    row.state, row.lease_expires_at, row.waiting_on = None, None, []
    row.lease_token += 1  # whoever still works on it can't write any more


async def _show_end(db: Any, row: AutomationRun) -> None:
    """Show on the job or workflow itself that it ended without finishing its steps."""
    from app.models.job import Job
    from app.models.trigger import AgentTrigger
    from app.models.workflow import Workflow

    if row.kind in ("job", "workflow"):
        source = await db.get(Job if row.kind == "job" else Workflow, row.source_id)
        if source:
            source.last_run_status = row.status
    elif row.kind == "trigger" and (trigger := await db.get(AgentTrigger, row.source_id)):
        trigger.last_error = row.error


async def _ended(row: AutomationRun) -> None:
    async with store.session() as db:
        await _show_end(db, row)
        await db.commit()


# ── What a step can do ───────────────────────────────────────────────────────


class Flow:
    def __init__(self, row: AutomationRun):
        self.id, self.kind, self.source_id, self.user_id = row.id, row.kind, row.source_id, row.user_id
        self.token, self.private, self.gate_approved = row.lease_token, row.private, row.gate_approved
        try:
            self.state: dict = json.loads(vault.unseal(row.state.encode())) if row.state else {}
        except Exception as e:
            raise Stop("Its saved state can't be decrypted, so it can't go on.") from e
        self.ended = False

    @asynccontextmanager
    async def _fenced(self):
        async with store.locking() as db:
            row = (await db.execute(select(AutomationRun).where(
                AutomationRun.id == self.id, AutomationRun.lease_token == self.token,
                AutomationRun.status == "running").with_for_update())).scalar_one_or_none()
            if row is None:
                raise LeaseLost
            yield db, row
            await db.commit()

    async def save(self) -> None:
        async with self._fenced() as (_, row):
            row.state, row.gate_approved = _seal(self.state), False
        self.gate_approved = False

    async def keep_private(self) -> None:
        if not self.private:
            async with self._fenced() as (_, row):
                row.private = self.private = True

    async def once(self, name: str) -> None:
        """Call right before an effect. A second call means that the first one was cut off."""
        begun = self.state.setdefault("begun", [])
        if name in begun:
            raise Stop(f"It was interrupted during '{name}', which may have taken effect. It isn't repeated.",
                       "outcome_unknown")
        begun.append(name)
        await self.save()

    async def finish(self, status: str = "succeeded", error: str | None = None,
                     apply: Callable[[Any], Awaitable[None]] | None = None, keep: dict | None = None) -> None:
        """``keep``: for whoever waits for the result; deleted like the content of agent runs."""
        async with self._fenced() as (db, row):
            if apply:
                await apply(db)
            _end(row, status, error)
            row.state = _seal(keep) if keep else None
        self.ended = True

    async def ask(self, request: Any) -> None:
        """Stop at a gate. ``request`` is the ApprovalRequest, stored together with the state."""
        async with self._fenced() as (db, row):
            row.state, row.gate_approved, row.status, row.lease_expires_at = _seal(self.state), False, "waiting_gate", None
            db.add(request)
        self.ended = True

    async def wait_outside(self, still_open: Callable[[Any], Awaitable[bool]]) -> bool:
        """Stop until ``answered`` continues it. False if ``still_open`` says that the answer is there already."""
        async with self._fenced() as (db, row):
            if not await still_open(db):
                return False
            row.state, row.status, row.lease_expires_at = _seal(self.state), "waiting_gate", None
        self.ended = True
        return True

    async def agent(
        self, path: str, agent_id: str, prompt: str, *, retries: int = 0, seconds: int = 0,
        conversation_id: str | None = None, memory: bool = False, tools: list[str] | None = None,
    ) -> Answer:
        """The answer of an agent. ``path`` names the step; the same path always gets the same run.

        ``tools``: only these, and only if they just read. An empty list means none.
        """
        from app.core.agent_manager import agent_manager

        for attempt in range(retries + 1):
            request = {"agent_id": agent_id, "message": prompt, "input_mode": "text", "background": True,
                       "conversation_id": conversation_id, "automation": self.id, "memory": memory,
                       **({"tool_allowlist": tools} if tools is not None else {}),
                       **({"deadline_seconds": min(seconds, 86400)} if seconds > 0 else {})}
            key = _run_key(self.id, f"{path}#{attempt}")
            try:
                run = await store.find(self.user_id, key, request)
            except store.RunConflict as e:
                raise Stop("What it was to do next changed while it ran. Start it again.") from e
            if run is None:
                await start_agent(agent_id)
                info = agent_manager.get_info(agent_id)
                if info is None:
                    return Answer(False, f"Agent {agent_id} is not running")
                private = is_private() or agent_is_private(info)
                with profile_scope(private):
                    held = held_capabilities(info)
                async with self._fenced():  # not by a process that has lost the execution
                    run, _ = await store.create(self.user_id, key, request, private=private, capabilities=held,
                                                enforced=True)
                from app.core.runs.executor import run_executor

                run_executor.wake()
            if run.status == "succeeded":
                if run.private and not self.private:
                    # What follows sees its answer, so from here on all of it is private.
                    await self.keep_private()
                    raise Waiting(set())
                if run.content_purged_at:
                    raise Stop("An earlier answer was deleted before it was used. Start it again.")
                return Answer(True, run.result or "")
            if run.status == "cancelled":
                raise Stop("A person stopped one of its agents.", "cancelled")
            if run.status != "failed":
                raise Waiting({run.id})  # also when an outcome is unknown: the run goes on once a person has answered
            if attempt < retries and await _acted(run.id):
                break
        return Answer(False, run.error or "The agent failed")


async def _acted(run_id: str) -> bool:
    async with store.session() as db:
        return bool((await db.execute(select(func.count()).select_from(RunEffect).where(
            RunEffect.run_id == run_id, RunEffect.read_only.is_(False),
            RunEffect.status != "failed"))).scalar_one())


async def together(*answers: Awaitable[Answer]) -> list[Answer]:
    """Several agents at a time: all of them are started before any is waited for."""
    results = await asyncio.gather(*answers, return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException) and not isinstance(r, Waiting):
            raise r
    if waiting := {run for r in results if isinstance(r, Waiting) for run in r.runs}:
        raise Waiting(waiting)
    return results


async def start_agent(agent_id: str) -> None:
    """Start the agent if it isn't running, as check-ins and triggers always did."""
    from app.core.agent_manager import agent_manager
    from app.models.agent import Agent

    if agent_manager.is_running(agent_id):
        return
    async with store.session() as db:
        agent = await db.get(Agent, agent_id)
        if agent is None or agent.is_archived:
            return
        config = agent_manager.config_of(agent)
    await agent_manager.start_agent(config)


# ── The executor ─────────────────────────────────────────────────────────────


class AutomationExecutor:
    def __init__(self):
        self._loop_task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._active: dict[asyncio.Task, str] = {}

    async def start(self) -> None:
        # The steps register themselves.
        import app.core.goal_engine  # noqa: F401
        import app.core.reviews  # noqa: F401
        import app.core.scheduler  # noqa: F401
        import app.core.workflow_engine  # noqa: F401

        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._loop_task is None:
            return
        tasks = [self._loop_task, *self._active]
        for task in tasks:
            task.cancel()  # a step that is cut off goes back to the queue, or is claimed when its lease ends
        await asyncio.gather(*tasks, return_exceptions=True)
        self._loop_task = None

    @property
    def running(self) -> bool:
        return self._loop_task is not None and not self._loop_task.done()

    def wake(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                self._wake.clear()
                if len(self._active) < _AT_ONCE and (row := await self._claim()):
                    task = asyncio.create_task(self._run(row))
                    self._active[task] = row.id
                    task.add_done_callback(self._done)
                    continue
                try:
                    async with asyncio.timeout(_POLL_SECONDS):
                        await self._wake.wait()
                except TimeoutError:
                    pass
            except Exception:
                logger.exception("Automation loop error")
                await asyncio.sleep(_POLL_SECONDS)

    def _done(self, task: asyncio.Task) -> None:
        self._active.pop(task, None)
        self._wake.set()
        if not task.cancelled() and task.exception():
            logger.error("Automation bookkeeping failed: %s", type(task.exception()).__name__)

    async def _claim(self) -> AutomationRun | None:
        lease = timedelta(seconds=float(store.setting("runs_lease_seconds")))
        unfinished = text(
            "NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.id IN "
            "(SELECT json_array_elements_text(automation_runs.waiting_on)) "
            "AND r.status NOT IN ('succeeded', 'failed', 'cancelled'))")
        async with store.locking() as db:
            row = (await db.execute(select(AutomationRun).where(
                AutomationRun.id.not_in(list(self._active.values())),
                or_(AutomationRun.status == "queued",
                    (AutomationRun.status == "running") & (AutomationRun.lease_expires_at < func.now()),
                    (AutomationRun.status == "waiting") & unfinished),
            ).order_by(AutomationRun.created_at).limit(1).with_for_update(skip_locked=True))).scalar_one_or_none()
            if row is None:
                return None
            row.crashes += row.status == "running"
            row.status, row.waiting_on = "running", []
            row.lease_token += 1
            row.lease_expires_at = func.now() + lease
            await db.commit()
            await db.refresh(row)
            return row

    async def _run(self, row: AutomationRun) -> None:
        step = asyncio.create_task(self._step(row))
        renew = asyncio.create_task(self._renew(row, step))
        status, error, waiting = "failed", None, set()
        try:
            flow = await step
            if flow.ended:
                return
            error = "It ended without a result."
        except Waiting as e:
            status, waiting = "waiting", e.runs
        except Stop as e:
            status, error = e.status, str(e)
        except LeaseLost:
            return
        except asyncio.CancelledError:
            step.cancel()
            await asyncio.gather(step, return_exceptions=True)
            status = "queued"  # shutting down; the next start goes on from the saved state
        except Exception as e:
            logger.exception("Automation %s failed", row.id)
            error = f"{type(e).__name__}: {e}"
        finally:
            renew.cancel()
        async with store.locking() as db:
            now = (await db.execute(select(AutomationRun).where(
                AutomationRun.id == row.id, AutomationRun.lease_token == row.lease_token,
                AutomationRun.status == "running").with_for_update())).scalar_one_or_none()
            if now is None:
                return
            if status in ("waiting", "queued"):
                now.status, now.waiting_on, now.lease_expires_at = status, sorted(waiting), None
            else:
                _end(now, status, error)
                await _show_end(db, now)
            await db.commit()

    async def _step(self, row: AutomationRun) -> Flow:
        if row.crashes > _MAX_CRASHES:
            raise Stop("It was interrupted too many times and was given up.")
        flow = Flow(row)
        current.set(flow)
        acting_for.set(row.user_id)
        with profile_scope(row.private), action_policy.enforced_scope(), \
                action_policy.origin_scope(action_policy.AUTONOMOUS), background_scope():
            await STEPS[row.kind](flow)
        return flow

    async def _renew(self, row: AutomationRun, step: asyncio.Task) -> None:
        seconds = float(store.setting("runs_lease_seconds"))
        confirmed = time.time()
        while True:
            await asyncio.sleep(seconds / 3)
            try:
                async with store.locking() as db:
                    held = (await db.execute(update(AutomationRun).where(
                        AutomationRun.id == row.id, AutomationRun.lease_token == row.lease_token,
                        AutomationRun.status == "running",
                    ).values(lease_expires_at=func.now() + timedelta(seconds=seconds)))).rowcount
                    await db.commit()
                confirmed = time.time()
            except Exception:
                held = time.time() - confirmed < seconds
            if not held and not step.done():
                step.cancel()  # cancelled by a person, or taken over
                return


executor = AutomationExecutor()


async def purge(db: Any, content_before: Any, before: Any) -> int:
    await db.execute(update(AutomationRun).where(
        AutomationRun.status.in_(FINISHED), AutomationRun.finished_at < content_before).values(state=None, error=None))
    return (await db.execute(
        AutomationRun.__table__.delete().where(
            AutomationRun.status.in_(FINISHED), AutomationRun.finished_at < before))).rowcount
