"""Runs background model work from a durable Postgres queue.

Jobs survive a restart. One runs at a time, only when nobody is using the
assistant, and stops at once when they are: the running handler is cancelled
(which closes its model request, freeing the slot) and its jobs go back to
pending. A handler's writes commit in the same transaction that marks its jobs
done, so an interrupted job leaves nothing half-written and repeats nothing.

Handlers are ``async def handler(jobs, db)``. ``db`` takes no connection until
first used, so call the model before touching it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.priority import CRITICAL, WARNING, background_scope, memory_pressure_level, priority_gate
from app.db.session import async_session_factory
from app.models.background_job import BackgroundJob

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
KEEP_DONE = timedelta(days=7)
_LONGEST_WAIT = timedelta(hours=6)
_POLL_SECONDS = 1.0
_EMPTY_POLL_SECONDS = 30.0
_LEADER_LOCK = 0x5355_5452  # "SUTR"

Handler = Callable[[list[BackgroundJob], AsyncSession], Awaitable[None]]


@dataclass(frozen=True)
class JobKind:
    handler: Handler
    idle_setting: str       # setting holding the quiet period required first
    batch: int = 1          # most jobs of one group handled together
    uses_llm: bool = True   # deferred further while memory is tight
    attempts: int = MAX_ATTEMPTS  # 14 go on for about two days


KINDS: dict[str, JobKind] = {}


def register(kind: str, **options) -> Callable[[Handler], Handler]:
    def _add(handler: Handler) -> Handler:
        KINDS[kind] = JobKind(handler=handler, **options)
        return handler

    return _add


async def enqueue(
    db: AsyncSession, kind: str, payload: dict, group_key: str | None = None, unique: bool = False
) -> None:
    """Queue a job in the caller's transaction. ``unique`` keeps one pending per group."""
    if unique:
        existing = await db.execute(
            select(BackgroundJob.id).where(
                BackgroundJob.kind == kind,
                BackgroundJob.status == "pending",
                BackgroundJob.group_key.is_not_distinct_from(group_key),
            ).limit(1)
        )
        if existing.first():
            return
    db.add(BackgroundJob(kind=kind, payload=payload, group_key=group_key))
    await db.flush()
    job_runner.wake()


def _setting(key: str):
    from app.core.system_settings import sys_settings

    return sys_settings.get(key)


class JobRunner:
    def __init__(self):
        self._loop_task: asyncio.Task | None = None
        self._current: asyncio.Task | None = None
        self._preempted = False
        self._wake = asyncio.Event()
        self._lock_engine = None
        self._lock_conn = None
        self.stats = {"done": 0, "failed": 0, "preempted": 0}
        priority_gate.on_foreground(self.preempt)

    # ── Lifecycle ────────────────────────────────────────────────────────

    async def start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._loop_task:
            self._loop_task.cancel()
            await asyncio.gather(self._loop_task, return_exceptions=True)
            self._loop_task = None
        if self._lock_conn is not None:
            await self._lock_conn.close()
            await self._lock_engine.dispose()
            self._lock_conn = None

    def wake(self) -> None:
        self._wake.set()

    def preempt(self) -> None:
        """Give the model back now. Called when an interactive turn starts."""
        if self._current and not self._current.done() and not self._preempted:
            self._preempted = True
            self._current.cancel()

    async def _become_leader(self) -> bool:
        """Only one process runs jobs; its lock also proves 'running' rows are orphans."""
        if self._lock_conn is not None:
            return True
        from app.config import settings

        engine = create_async_engine(settings.database_url, poolclass=NullPool)
        conn = None
        try:
            conn = await engine.connect()
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            if (await conn.execute(text(f"SELECT pg_try_advisory_lock({_LEADER_LOCK})"))).scalar():
                self._lock_engine, self._lock_conn = engine, conn
                return True
        except Exception:
            logger.debug("Could not take the job runner lock", exc_info=True)
        if conn is not None:
            await conn.close()
        await engine.dispose()
        return False

    async def recover(self) -> None:
        """Requeue jobs interrupted by a restart and drop old finished ones."""
        async with async_session_factory() as db:
            await db.execute(
                update(BackgroundJob).where(BackgroundJob.status == "running").values(status="pending")
            )
            await db.execute(
                delete(BackgroundJob).where(
                    BackgroundJob.status == "done",
                    BackgroundJob.updated_at < datetime.now(timezone.utc) - KEEP_DONE,
                )
            )
            await db.commit()

    async def _loop(self) -> None:
        recovered = False
        while True:
            try:
                if not await self._become_leader():
                    await asyncio.sleep(_EMPTY_POLL_SECONDS)
                    continue
                if not recovered:
                    await self.recover()
                    recovered = True
                self._wake.clear()
                if await self.run_once():
                    continue
                if await self._has_pending():
                    await asyncio.sleep(_POLL_SECONDS)
                else:
                    try:
                        async with asyncio.timeout(_EMPTY_POLL_SECONDS):  # not wait_for: on 3.11 it can swallow a cancel
                            await self._wake.wait()
                    except asyncio.TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Job runner loop error")
                await asyncio.sleep(_EMPTY_POLL_SECONDS)

    # ── Running ──────────────────────────────────────────────────────────

    def _runnable_kinds(self) -> tuple[list[str], list[str]]:
        """(kinds allowed now, kinds allowed only if they have waited long enough)."""
        if priority_gate.active or priority_gate.background_runs:
            return [], []
        pressure = memory_pressure_level()
        if pressure >= CRITICAL:
            return [], []
        idle = priority_gate.idle_seconds()
        ready = [k for k, v in KINDS.items() if idle >= float(_setting(v.idle_setting))]
        if pressure >= WARNING:
            return [k for k in ready if not KINDS[k].uses_llm], [k for k in ready if KINDS[k].uses_llm]
        return ready, []

    async def _has_pending(self) -> bool:
        async with async_session_factory() as db:
            return bool((await db.execute(
                select(BackgroundJob.id).where(BackgroundJob.status == "pending").limit(1)
            )).first())

    async def _claim(self) -> list[BackgroundJob]:
        ready, aged = self._runnable_kinds()
        if not ready and not aged:
            return []
        now = datetime.now(timezone.utc)
        # A Mac under steady memory pressure must not postpone this forever.
        old = now - timedelta(minutes=float(_setting("background_max_defer_minutes")))
        async with async_session_factory() as db:
            first = (await db.execute(
                select(BackgroundJob)
                .where(
                    BackgroundJob.status == "pending",
                    BackgroundJob.not_before <= now,
                    BackgroundJob.kind.in_(ready)
                    | (BackgroundJob.kind.in_(aged) & (BackgroundJob.created_at < old)),
                )
                .order_by(BackgroundJob.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )).scalars().first()
            if not first:
                return []
            jobs = [first]
            # Shrink the batch after each interruption, so a busy user still
            # leaves room for it to finish.
            limit = max(1, KINDS[first.kind].batch >> first.preemptions)
            if first.group_key is not None and limit > 1:
                jobs += (await db.execute(
                    select(BackgroundJob)
                    .where(
                        BackgroundJob.status == "pending",
                        BackgroundJob.not_before <= now,
                        BackgroundJob.kind == first.kind,
                        BackgroundJob.group_key == first.group_key,
                        BackgroundJob.id != first.id,
                    )
                    .order_by(BackgroundJob.created_at)
                    .limit(limit - 1)
                    .with_for_update(skip_locked=True)
                )).scalars().all()
            for job in jobs:
                job.status = "running"
            await db.commit()
            return jobs

    async def _execute(self, jobs: list[BackgroundJob]) -> None:
        async with async_session_factory() as db:
            with background_scope():
                await KINDS[jobs[0].kind].handler(jobs, db)
            await db.execute(
                update(BackgroundJob)
                .where(BackgroundJob.id.in_([j.id for j in jobs]))
                .values(status="done", payload={}, last_error=None)
            )
            await db.commit()

    async def run_once(self) -> bool:
        """Claim and run one batch. Returns False if there was nothing to run."""
        jobs = await self._claim()
        if not jobs:
            return False
        self._preempted = False
        self._current = asyncio.create_task(self._execute(jobs))
        if priority_gate.active or priority_gate.background_runs:
            self.preempt()  # a turn began while the claim was committing
        try:
            # wait() rather than await: it tells the job's cancellation from ours.
            await asyncio.wait([self._current])
        except asyncio.CancelledError:
            self._current.cancel()
            await asyncio.gather(self._current, return_exceptions=True)
            raise
        task, self._current = self._current, None
        if task.cancelled():
            self.stats["preempted"] += 1
            await self._reschedule(jobs, preempted=True)
        elif task.exception():
            await self._reschedule(jobs, error=task.exception())
        else:
            self.stats["done"] += len(jobs)
        return True

    async def _reschedule(
        self, jobs: list[BackgroundJob], preempted: bool = False, error: BaseException | None = None
    ) -> None:
        now = datetime.now(timezone.utc)
        async with async_session_factory() as db:
            for claimed in jobs:
                job = await db.get(BackgroundJob, claimed.id)
                if job is None or job.status != "running":
                    continue
                job.status = "pending"
                if preempted:
                    job.preemptions += 1
                    continue
                job.attempts += 1
                job.last_error = f"{type(error).__name__}: {error}"[:500]
                job.not_before = now + min(timedelta(seconds=30 * 2**job.attempts), _LONGEST_WAIT)
                if job.attempts >= KINDS[job.kind].attempts:
                    job.status = "failed"
                    self.stats["failed"] += 1
            await db.commit()
        if error:
            logger.warning("Background job %s failed: %s", jobs[0].kind, type(error).__name__)

    async def status(self, db: AsyncSession) -> dict:
        rows = await db.execute(
            select(BackgroundJob.kind, BackgroundJob.status, func.count()).group_by(
                BackgroundJob.kind, BackgroundJob.status
            )
        )
        counts: dict[str, dict[str, int]] = {}
        for kind, state, n in rows.all():
            counts.setdefault(kind, {})[state] = n
        return {"leader": self._lock_conn is not None, "jobs": counts, "since_start": dict(self.stats)}


job_runner = JobRunner()
