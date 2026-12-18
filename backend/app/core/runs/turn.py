"""One durable turn: what TurnRun does in memory, kept in Postgres.

Each tool call is recorded before it starts and after it returns. When a run
continues after a crash, LangGraph asks for the unfinished tools again and
``tool_call`` decides: a recorded result is replayed, a read-only tool runs
again, and any other tool that had started stops the run for a person to check.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timezone
from contextvars import ContextVar
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from sqlalchemy import select

from app.core import evaluation, turn_budget
from app.core import action_approvals, action_policy, gate_stats, vault
from app.core.execution_profile import PrivacyViolation, outside_limit
from app.core.read_only_tools import is_read_only
from app.core.redact import redact, redact_text
from app.core.runs import store
from app.core.runs.checkpoints import RunSaver
from app.core.turn_run import (
    NeedsApproval,
    NotStarted,
    TurnRun,
    UnsafeToRetry,
    count,
    inside_tool,
    lookup_failed,
    mark_tool_error,
    message_text,
    not_run,
    refusal,
    reply_text,
)
from app.models.agent_run import RunEffect

_MAX_EVENT_CHARS = 20_000


# (run id, call key) of the tool call under way, for a tool that has to name its approval.
current_call: ContextVar[tuple[str, str] | None] = ContextVar("current_call", default=None)


class OutcomeUnknown(UnsafeToRetry):
    """A tool may or may not have acted."""


class RunStopped(UnsafeToRetry):
    """The user paused or cancelled the run, or its time ran out."""

    def __init__(self, kind: str):
        super().__init__(f"run stopped: {kind}")
        self.kind = kind


class NotDurable(UnsafeToRetry):
    """This model can't be run durably; chat would be a silent downgrade."""


def _text(content: Any) -> str:
    return content if isinstance(content, str) else json.dumps(content, default=str)


def _seal(result: dict | None) -> dict | None:
    """What the tool returned is replayed to the model after a crash, so it is kept whole, but encrypted."""
    return {"sealed": vault.seal(json.dumps(result, default=str).encode()).decode()} if result else result


def _unseal(result: dict | None) -> dict | None:
    return json.loads(vault.unseal(result["sealed"].encode())) if result and "sealed" in result else result


def _base_length(messages: list[BaseMessage]) -> int:
    """How many messages the turn began with: everything up to the user's question."""
    return max((i for i, m in enumerate(messages) if isinstance(m, HumanMessage)), default=-1) + 1


class DurableTurn(TurnRun):
    def __init__(self, lease: store.Lease):
        self.lease = lease
        self.saver = RunSaver(lease)
        self._thread = lease.run_id
        self._started = False
        self._saved: list[BaseMessage] | None = None  # messages of the last saved step
        self.stopping: str | None = None  # set by the executor: pause, cancel, deadline, shutdown
        self.problem: UnsafeToRetry | None = None  # why the turn can't go on
        self.acting = 0  # tools with effects running now
        self._open = 0  # tool calls of the current step that haven't ended
        self._parked: set[str] = set()  # approvals that some of them are waiting for
        self.before_event = None  # flushes streamed text, so events stay in order

    async def load(self) -> None:
        """Pick up the last saved step, if any."""
        if saved := await self.saver.latest():
            self._thread = saved.config["configurable"]["thread_id"]
            self._saved = saved.checkpoint["channel_values"].get("messages") or None
            self._started = bool(self._saved)

    @property
    def has_steps(self) -> bool:
        return bool(self._saved)

    def finished_text(self) -> str | None:
        """The reply, if the model had already given it when the run was interrupted."""
        if self._saved:
            last = self._saved[-1]
            if isinstance(last, AIMessage) and not last.tool_calls:
                return reply_text(self._saved, _base_length(self._saved)) or None
        return None

    async def saved_text(self) -> str:
        """What the model said in the steps saved so far. Text streamed after them will be said again."""
        saved = await self.saver.latest()
        messages = (saved.checkpoint["channel_values"].get("messages") or []) if saved else []
        return "".join(redact_text(message_text(m)) for m in messages[_base_length(messages):] if isinstance(m, AIMessage))

    # ── TurnRun ──────────────────────────────────────────────────────────

    def config(self, **extra: Any) -> dict[str, Any]:
        # "sync": a step is saved before the next one starts.
        return {"configurable": {"thread_id": self._thread, "__pregel_durability": "sync"}, **extra}

    @property
    def _config(self) -> dict[str, Any]:
        return self.config()

    def start_over(self, **extra: Any) -> dict[str, Any]:
        if self.problem:
            raise self.problem
        self._thread = f"{self.lease.run_id}/{uuid.uuid4().hex[:8]}"
        self._started = True
        return self.config(**extra)

    async def starting_messages(self, messages: list[BaseMessage]) -> list[BaseMessage]:
        return self._saved[:_base_length(self._saved)] if self._saved else messages

    async def next_input(self, executor: Any, messages: list[BaseMessage]) -> dict | None:
        if getattr(executor, "acts_outside_graph", False):
            raise self._stop(NotDurable("This agent's model runs as a command-line agent, which can't run durably."))
        if self.problem:
            raise self.problem
        if not self._started or not hasattr(executor, "aget_state"):
            self._started = True
            return {"messages": messages}
        state = await executor.aget_state(self.config())
        # Unfinished tools are fine here: tool_call decides about each of them.
        return None if state.values.get("messages") else {"messages": messages}

    def _stop(self, problem: UnsafeToRetry) -> UnsafeToRetry:
        self.problem = self.problem or problem
        return problem

    # ── Tools ────────────────────────────────────────────────────────────

    async def tool_call(self, request: Any, execute: Any) -> Any:
        call = request.tool_call
        if request.tool is None:
            return await execute(request)  # not one of the agent's tools: an error message, nothing runs
        if outside_limit(call["name"]):
            count(request, action_policy.describe(call["name"], call["args"]), "refused")
            return refusal(call)  # nothing is recorded, because nothing starts
        if evaluation.holds(call["name"]):
            return evaluation.recorded(call)
        if (declined := turn_budget.tool_call(call)) is not None:
            return declined
        self._open += 1
        try:
            return await self._tool_call(request, execute)
        finally:
            self._open -= 1

    async def _tool_call(self, request: Any, execute: Any) -> Any:
        call = request.tool_call
        read_only = is_read_only(call["name"])
        key = self._key(request)
        try:
            if replay := await self._begin(key, call, read_only):
                return replay
        except store.LeaseLost as e:
            raise self._stop(e)
        self.acting += not read_only
        try:
            current_call.set((self.lease.run_id, key))
            with inside_tool(request):
                result = await execute(request)
        except NotStarted as e:
            result = not_run(call, str(e))
            await self._finish(key, "failed", {"content": result.content, "status": result.status})
            return result
        except Exception as e:
            # A tool that fails part-way may have acted, for example a request that timed out.
            await self._finish(key, "failed" if read_only else "unknown", {"error": type(e).__name__})
            if read_only:
                if not isinstance(e, PrivacyViolation):
                    return lookup_failed(call, e)
                mark_tool_error(e, call["name"])
                raise
            raise self._stop(OutcomeUnknown(f"'{call['name']}' failed and may already have taken effect")) from e
        else:
            failed = getattr(result, "status", None) == "error"  # bad arguments: the tool never started
            saved = {"content": result.content, "status": result.status} if isinstance(result, ToolMessage) else None
            await self._finish(key, "failed" if failed else "returned", saved)
            return result
        finally:
            self.acting -= not read_only

    @staticmethod
    def _key(request: Any) -> str:
        """Identifies the call across restarts. Some servers reuse call ids, so the message counts too."""
        state, call = request.state, request.tool_call
        messages = state.get("messages", []) if isinstance(state, dict) else getattr(state, "messages", [])
        asked_by = next((m.id for m in reversed(messages) if isinstance(m, AIMessage)), "")
        parts = [asked_by, call["id"], call["name"], call["args"]]
        return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()

    async def _begin(self, key: str, call: dict, read_only: bool) -> ToolMessage | None:
        """Record the intention to call a tool. Returns a message if it must not run."""
        if self.problem:  # whoever caught it and tried again: nothing runs after that
            raise self.problem
        action = action_policy.describe(call["name"], call["args"])
        gated, audited = action_policy.needs_approval(action), False
        if gated and action.kind != action_policy.DESKTOP and not action_policy.enforced():
            action_policy.note_audit(action)
            gated, audited = False, True
        if self.stopping:
            raise self._stop(RunStopped(self.stopping))
        if self.before_event:
            await self.before_event()
        unknown = None  # the tool whose outcome isn't known
        waiting_for = None  # the question this call has to wait for
        async with store.fenced(self.lease) as (db, run):
            if run.stop_requested:
                raise self._stop(RunStopped(run.stop_requested))
            if run.deadline_at and run.deadline_at < datetime.now(timezone.utc):
                raise self._stop(RunStopped("deadline"))
            effect = (await db.execute(
                select(RunEffect).where(RunEffect.run_id == run.id, RunEffect.call_key == key)
            )).scalar_one_or_none()
            if effect is None and not read_only and (open_ := await self._left_open(db, run)):
                # Asked for anew instead of continued. It may be the same action in other words.
                unknown = open_.tool
            elif effect is None and gated and not (
                    answer := await action_approvals.check(db, run, key, action)).go:
                if answer.refusal:
                    return not_run(call, answer.refusal)
                waiting_for = answer.waiting_for
            elif effect is None:
                # Same transaction as the approval's use: either both are recorded or neither.
                effect = RunEffect(run_id=run.id, call_key=key, tool=call["name"], read_only=read_only,
                                   arguments=redact(call["args"]), lease_token=self.lease.token)
                db.add(effect)
                await db.flush()
                if not audited:
                    gate_stats.count(action.tool, action.kind, "allowed")
            elif effect.status == "resolved":
                return self._message(call, _RESOLVED[effect.resolution])
            elif effect.status == "returned" or effect.status == "failed" and not read_only:
                saved = _unseal(effect.result) or {"content": "The result wasn't saved."}
                return self._message(call, saved.get("content", ""), saved.get("status", "success"))
            elif read_only and effect.read_only:
                effect.status, effect.lease_token = "intended", self.lease.token
            else:
                unknown = effect.tool
                self._mark_unknown(db, run, effect)
            if not unknown and not waiting_for:
                store.add_event(db, run, "tool_start",
                                {"effect_id": effect.id, "tool": effect.tool, "read_only": read_only},
                                json.dumps(redact(call["args"]), default=str)[:_MAX_EVENT_CHARS])
        if unknown:
            raise self._stop(OutcomeUnknown(f"'{unknown}' was interrupted and may already have taken effect"))
        if waiting_for:
            await self._park(waiting_for)
        return None

    async def _park(self, approval_id: str) -> None:
        """Stop the run to wait for a person, once the step's other tools have ended.

        Their results are saved as effects, so they aren't repeated when the run goes on.
        """
        self._parked.add(approval_id)
        while self._open > len(self._parked) and not self.problem and not self.stopping:
            await asyncio.sleep(0.02)
        if self.stopping:
            raise self._stop(RunStopped(self.stopping))
        raise self._stop(self.problem or NeedsApproval(self._parked))

    async def _left_open(self, db: Any, run: Any) -> RunEffect | None:
        """An action that an earlier executor started and nobody knows the end of."""
        effects = (await db.execute(select(RunEffect).where(
            RunEffect.run_id == run.id, RunEffect.read_only.is_(False),
            (RunEffect.status == "unknown")
            | (RunEffect.status == "intended") & (RunEffect.lease_token < self.lease.token),
        ))).scalars().all()
        for effect in effects:
            self._mark_unknown(db, run, effect)
        return effects[0] if effects else None

    @staticmethod
    def _mark_unknown(db: Any, run: Any, effect: RunEffect) -> None:
        if effect.status != "unknown":
            effect.status = "unknown"
            gate_stats.count(effect.tool, action_policy.classify(effect.tool, effect.arguments), "unknown")
            store.add_event(db, run, "effect_unknown",
                            {"effect_id": effect.id, "tool": effect.tool, "read_only": False})

    async def _finish(self, key: str, status: str, result: dict | None) -> None:
        async def _record():
            async with store.fenced(self.lease) as (db, run):
                effect = (await db.execute(
                    select(RunEffect).where(RunEffect.run_id == run.id, RunEffect.call_key == key)
                )).scalar_one()
                effect.status, effect.result = status, _seal(result)
                if status == "unknown":
                    gate_stats.count(effect.tool, action_policy.classify(effect.tool, effect.arguments), "unknown")
                store.add_event(db, run, "tool_end",
                                {"effect_id": effect.id, "tool": effect.tool, "status": status},
                                redact_text(_text((result or {}).get("content", "")))[:_MAX_EVENT_CHARS])

        try:
            # The tool has acted: a cancel arriving now must not lose the record.
            await asyncio.shield(asyncio.create_task(_record()))
        except store.LeaseLost as e:
            raise self._stop(e)

    @staticmethod
    def _message(call: dict, content: Any, status: str = "success") -> ToolMessage:
        return ToolMessage(content=content, name=call["name"], tool_call_id=call["id"], status=status)


_RESOLVED = {
    "applied": "This action was interrupted. The user has checked and confirms it DID take effect. Do not repeat it.",
    "not_applied": "This action was interrupted. The user has checked and confirms it did NOT take effect.",
}
