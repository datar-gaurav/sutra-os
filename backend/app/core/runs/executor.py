"""Claims durable runs and drives the orchestrator for them."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone

from sqlalchemy import select

from app.core.agent_manager import agent_manager
from app.core.execution_profile import (
    agent_is_private,
    capability_limit,
    held_capabilities,
    profile_scope,
    tool_limit,
    turn_allowlist,
)
from app.core.orchestrator import orchestrator
from app.core.priority import background_scope
from app.core.runs import store
from app.core.runs.turn import DurableTurn, NotDurable, OutcomeUnknown, RunStopped
from app.core.thinking import VOICE, request_kind
from app.models.agent import Agent
from app.models.agent_run import AgentRun, RunEvent
from app.models.conversation import Message
from app.models.user import User

logger = logging.getLogger(__name__)

_POLL_SECONDS = 2.0
_FLUSH_SECONDS = 0.1  # streamed text is stored at most this often
_PURGE_EVERY_SECONDS = 3600.0
_MAX_CRASHES = 3


class Refused(Exception):
    """The run may not start or continue."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Reply:
    """The text streamed so far, stored as events in small batches."""

    def __init__(self, turn: DurableTurn):
        self.lease = turn.lease
        self._turn = turn
        self._later: asyncio.Task | None = None
        self.parts: list[tuple[int, str]] = []
        self._buffer = ""
        self._lock = asyncio.Lock()
        self._flushed = 0.0

    @property
    def text(self) -> str:
        return "".join(t for _, t in self.parts) + self._buffer

    async def load(self) -> None:
        """Rebuild the text from the events, the way a client does."""
        async with store.session() as db:
            events = (await db.execute(select(RunEvent).where(
                RunEvent.run_id == self.lease.run_id, RunEvent.type.in_(("token", "resumed", "text_reset")),
            ).order_by(RunEvent.seq))).scalars()
            for event in events:
                if event.type == "token":
                    self.parts.append((event.seq, event.content or ""))
                else:  # text after that point came from a model call that was given up
                    keep = event.data["keep_text_through_seq"]
                    self.parts = [p for p in self.parts if p[0] <= keep]
        await self._match_saved_steps()

    async def _match_saved_steps(self) -> None:
        """Show exactly what the saved steps say.

        Events can't tell: the last words before a tool may have been lost in the
        crash, or stored after the step that contains them.
        """
        said = await self._turn.saved_text()
        if said == self.text:
            return
        async with store.fenced(self.lease) as (db, run):
            store.add_event(db, run, "text_reset", {"keep_text_through_seq": 0})
            self.parts = [(store.add_event(db, run, "token", content=said), said)] if said else []
            run.safe_seq = run.last_seq

    async def add(self, piece: str) -> None:
        self._buffer += piece
        if time.monotonic() - self._flushed >= _FLUSH_SECONDS:
            await self.flush()
        elif self._later is None or self._later.done():
            # The model may be about to wait for a tool; don't hold its last words back until then.
            self._later = asyncio.create_task(self._flush_soon())

    async def _flush_soon(self) -> None:
        await asyncio.sleep(_FLUSH_SECONDS)
        try:
            await self.flush()
        except store.LeaseLost:
            pass  # the lease watcher stops the run

    async def close(self) -> None:
        """Let a late flush finish, so nothing is written after the run's last event."""
        if self._later:
            await asyncio.gather(self._later, return_exceptions=True)

    async def flush(self) -> None:
        async with self._lock:
            piece, self._buffer = self._buffer, ""
            if not piece:
                return
            async with store.fenced(self.lease) as (db, run):
                seq = store.add_event(db, run, "token", content=piece)
            self.parts.append((seq, piece))
            self._flushed = time.monotonic()

    async def reset(self) -> None:
        """A fallback model starts its answer again."""
        async with self._lock:
            self._buffer = ""
            async with store.fenced(self.lease) as (db, run):
                keep = run.safe_seq
                store.add_event(db, run, "text_reset", {"keep_text_through_seq": keep})
            self.parts = [p for p in self.parts if p[0] <= keep]
        await self._match_saved_steps()


class RunExecutor:
    def __init__(self):
        self.owner = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._loop_task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._active: dict[asyncio.Task, tuple[AgentRun, DurableTurn]] = {}
        self._purged_at: float | None = None
        self.stats = {"started": 0, "lease_lost": 0}

    async def start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Stop claiming and put unfinished runs back in the queue with their saved steps."""
        if self._loop_task is None:
            return
        self._loop_task.cancel()
        await asyncio.gather(self._loop_task, return_exceptions=True)
        self._loop_task = None
        for run, turn in self._active.values():
            turn.stopping = turn.stopping or "shutdown"
            store.notify(store.control(run.id))
        if self._active:
            await asyncio.wait(list(self._active), timeout=float(store.setting("runs_cancel_grace_seconds")) + 5)

    @property
    def running(self) -> bool:
        return self._loop_task is not None and not self._loop_task.done()

    def wake(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                self._wake.clear()
                if await self.claim_one():
                    continue
                if self._purged_at is None or time.time() - self._purged_at > _PURGE_EVERY_SECONDS:
                    self._purged_at = time.time()  # wall clock: the monotonic one stops during sleep
                    await store.purge()
                try:
                    await asyncio.wait_for(self._wake.wait(), _POLL_SECONDS)
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Run executor loop error")
                await asyncio.sleep(_POLL_SECONDS)

    async def claim_one(self) -> bool:
        if len(self._active) >= int(store.setting("runs_max_concurrent")):
            return False
        active = [run for run, _ in self._active.values()]
        run = await store.claim(
            self.owner, background=not any(r.background for r in active), holding=[r.id for r in active])
        if run is None:
            return False
        turn = DurableTurn(store.Lease(run.id, run.lease_token))
        task = asyncio.create_task(self._run(run, turn))
        self._active[task] = (run, turn)
        task.add_done_callback(self._done)
        self.stats["started"] += 1
        return True

    def _done(self, task: asyncio.Task) -> None:
        self._active.pop(task, None)
        self.wake()  # its conversation's next run may start
        if not task.cancelled() and task.exception():
            # The lease runs out and the run is picked up again.
            logger.error("Run bookkeeping failed: %s", type(task.exception()).__name__)

    # ── One run ──────────────────────────────────────────────────────────

    async def _run(self, run: AgentRun, turn: DurableTurn) -> None:
        reply = Reply(turn)
        turn.before_event = reply.flush
        drive = asyncio.create_task(self._drive(run, turn, reply))
        watch = asyncio.create_task(self._watch(turn, drive))
        await asyncio.wait([drive])
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)
        await reply.close()
        try:
            await self._settle(run, turn, reply, drive)
        except store.LeaseLost:
            self.stats["lease_lost"] += 1
            logger.warning("Run %s was taken over by another executor", run.id)

    async def _watch(self, turn: DurableTurn, drive: asyncio.Task) -> None:
        """Keep the lease, and stop the run when asked to."""
        interval = min(2.0, float(store.setting("runs_lease_seconds")) / 3)
        stopping_since, confirmed = None, time.time()
        async with store.listen(store.control(turn.lease.run_id)) as changed:
            while True:
                try:
                    run = await store.renew(turn.lease)
                    confirmed = time.time()
                except Exception:
                    logger.warning("Could not renew the lease of run %s", turn.lease.run_id)
                    if time.time() - confirmed < float(store.setting("runs_lease_seconds")):
                        await asyncio.sleep(interval)
                        continue
                    run = None  # cut off for too long: assume someone else has it
                if run is None:
                    turn.problem = store.LeaseLost("lease lost")
                    drive.cancel()
                    return
                late = run.deadline_at and run.deadline_at < datetime.now(timezone.utc)
                if kind := run.stop_requested or turn.stopping or ("deadline" if late else None):
                    turn.stopping = kind
                    stopping_since = stopping_since or time.monotonic()
                    # An action under way gets time to finish, so that its outcome is known.
                    grace = float("inf") if kind == "pause" and not late \
                        else float(store.setting("runs_cancel_grace_seconds"))
                    if not turn.acting or time.monotonic() - stopping_since >= grace:
                        drive.cancel()
                        return
                changed.clear()
                try:
                    await asyncio.wait_for(changed.wait(), 0.2 if stopping_since else interval)
                except asyncio.TimeoutError:
                    pass

    async def _allowed(self, run: AgentRun, turn: DurableTurn) -> tuple[dict, bool, list[str] | None]:
        """Check permissions again: (agent config, private, capability limit)."""
        if run.crashes > _MAX_CRASHES:
            raise Refused("too_many_crashes", "The run was interrupted too many times and was given up.")
        async with store.session() as db:
            user = await db.get(User, run.user_id)
        if user is None or not user.is_active:
            raise Refused("user_inactive", "The user who started this run is no longer active.")
        info = agent_manager.get_info(run.agent_id)
        if not info:
            raise Refused("agent_not_running", "The agent isn't running.")
        private = run.private or agent_is_private(info)
        with profile_scope(private):
            now = held_capabilities(info)
        before = run.capabilities if run.capabilities is not None else now
        if turn.has_steps and "memory_read" in before and "memory_read" not in now:
            raise Refused("permission_withdrawn", "The agent lost access to memories that this run had already read.")
        return info, private, None if set(before) == set(now) else sorted(set(before) & set(now))

    async def _drive(self, run: AgentRun, turn: DurableTurn, reply: Reply) -> str | None:
        await turn.load()
        info, private, limit = await self._allowed(run, turn)
        if private != run.private:
            async with store.fenced(turn.lease) as (_db, locked):
                locked.private = run.private = True
        await reply.load()
        if (done := turn.finished_text()) is not None:
            return reply.text if reply.text.strip() else done
        request = run.request or {}
        voice = request_kind(VOICE) if request.get("input_mode") == "voice" else nullcontext()
        with (background_scope() if run.background else nullcontext()), voice, profile_scope(private), \
                (capability_limit(limit) if limit is not None else nullcontext()), \
                tool_limit(turn_allowlist(request.get("input_mode"), request.get("tool_allowlist"))):
            message = await self._begin(run, turn)
            from app.core.browser_session_manager import current_conversation_id

            current_conversation_id.set(str(run.conversation_id))
            async with store.session() as db:
                history = []
                if not turn.has_steps and run.conversation_id:
                    from app.core.conversation_window import get_windowed_history

                    history = await get_windowed_history(db, run.conversation_id, exclude_last=True)
                error = None
                async for chunk in orchestrator.stream_message(
                    agent_id=run.agent_id, message=message, chat_history=history, db=db,
                    purpose_override_id=request.get("purpose_override_id"), turn=turn,
                ):
                    if chunk["type"] == "token":
                        await reply.add(chunk["content"])
                    elif chunk["type"] == "fallback":
                        await reply.reset()
                    elif chunk["type"] == "error":
                        error = chunk["content"]
                await reply.flush()
        if turn.problem:
            raise turn.problem
        if error:
            raise Refused("agent_error", error)
        return reply.text

    async def _begin(self, run: AgentRun, turn: DurableTurn) -> str:
        """Add the user's message to the conversation, once. Returns the text for the model."""
        request = run.request or {}
        if run.user_message_id is None:
            from app.core.memory_extraction import save_explicit_fact
            from app.core.project_memory_service import (
                detect_project_switch,
                get_active_project,
                handle_project_switch,
            )

            async with store.fenced(turn.lease) as (db, locked):
                message = Message(conversation_id=locked.conversation_id, role="user", content=request["message"])
                db.add(message)
                await db.flush()
                notice = ""
                project = await get_active_project(db, run.agent_id)
                new = await detect_project_switch(db, request["message"])
                if new and new != project:
                    notice, project = await handle_project_switch(db, run.agent_id, project, new), new
                    store.add_event(db, locked, "project_switch", {"project_id": new})
                agent = await db.get(Agent, run.agent_id)
                await save_explicit_fact(db, agent, request["message"])
                locked.user_message_id = message.id
                locked.request = {**request, "notice": notice, "project_id": project}
                await db.flush()
                run.user_message_id, run.request = message.id, locked.request
                request = run.request
        if request.get("notice"):
            return f"[System: {request['notice']}]\n\n{request['message']}"
        return request["message"]

    async def _settle(self, run: AgentRun, turn: DurableTurn, reply: Reply, drive: asyncio.Task) -> None:
        """Record how the run ended, with its reply, in one transaction."""
        if isinstance(turn.problem, store.LeaseLost):
            raise turn.problem
        problem = None if drive.cancelled() else drive.exception()
        status, code, error = "succeeded", None, None
        kind = turn.stopping if drive.cancelled() else problem.kind if isinstance(problem, RunStopped) else None
        if kind:
            status, code, error = {
                "pause": ("paused", None, None),
                "shutdown": ("queued", None, None),
                "deadline": ("failed", "deadline", "The run took too long and was stopped."),
            }.get(kind, ("cancelled", None, "Cancelled."))
        elif drive.cancelled():
            status = "queued"
        elif isinstance(problem, store.LeaseLost):
            raise problem
        elif isinstance(problem, OutcomeUnknown):
            status, code, error = "outcome_unknown", "outcome_unknown", f"Stopped: {problem}."
        elif isinstance(problem, NotDurable):
            status, code, error = "failed", "not_durable", str(problem)
        elif isinstance(problem, Refused):
            status, code, error = "failed", problem.code, str(problem)
        elif problem is not None:
            logger.error("Run %s failed: %s", run.id, type(problem).__name__)
            status, code, error = "failed", "internal", f"The run failed ({type(problem).__name__})."

        text = reply.text if status != "succeeded" else drive.result()
        extract = False
        async with store.fenced(turn.lease) as (db, locked):
            ended = status not in ("paused", "queued")
            if ended and locked.conversation_id:
                content = text if status == "succeeded" else f"{text}\n\n[{error}]".strip()
                steps = [{"type": "tool_start", "content": e.tool, "input": json.dumps(e.arguments, default=str)}
                         for e in await store.effects_of(db, run.id)]
                db.add(Message(conversation_id=locked.conversation_id, role="assistant", content=content,
                               tool_calls={"steps": steps} if steps else None))
                agent = await db.get(Agent, run.agent_id)
                if status == "succeeded" and agent:
                    from app.core.memory_extraction import after_turn

                    extract = await after_turn(db, agent, run.request["message"], text, locked.conversation_id,
                                               run.request.get("project_id"))
            await store.end(db, locked, status, error=error, code=code, text_=text if ended else None)
        if extract:
            from app.api.routes.chat import _auto_extract_memories
            from app.core.memory_extraction import extract_now

            extract_now(_auto_extract_memories(
                agent_id=agent.id, user_message=run.request["message"], assistant_response=text,
                llm_provider=agent.llm_provider, llm_model=agent.llm_model,
                project_id=run.request.get("project_id"), conversation_id=run.conversation_id))


run_executor = RunExecutor()
