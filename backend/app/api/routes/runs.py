"""Durable runs: start a turn, follow it, and stop, resume or settle it.

Everything is limited to the runs of the signed-in user. See app/core/runs.
"""

import asyncio
import json
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import ChatRequest
from app.config import settings
from app.core.agent_manager import agent_manager
from app.core.cli_agent_executor import CLI_PROVIDERS
from app.core.execution_profile import agent_is_private, held_capabilities, profile_scope
from app.core.rate_limiter import limiter
from app.core import desktop
from app.core.runs import store
from app.core.runs.conversation import confirm
from app.core.runs.executor import run_executor
from app.core.security import get_current_user
from app.db.session import get_db
from app.models.agent import Agent
from app.models.agent_run import FINISHED, AgentRun, RunEffect, RunEvent

router = APIRouter(prefix="/runs", tags=["runs"])

_KEEPALIVE_SECONDS = 15.0
_POLL_SECONDS = 0.5  # notices another process's events


class RunRequest(ChatRequest):
    # A field this version doesn't know may be a restriction, so it is refused, not ignored.
    model_config = ConfigDict(extra="forbid")

    background: bool = False  # waits for interactive turns
    deadline_seconds: int | None = Field(default=None, ge=1, le=86400)
    # The person may go on speaking. The run has no tools and saves nothing unless it is confirmed.
    tentative: bool = False
    # The message quotes what another agent wrote. Actions need approval from now on in this conversation.
    untrusted: bool = False

    # A spoken request about the Mac. It adds desktop_dry_run and desktop_act to what the list names, and only
    # then: the person has finished speaking, nothing else is in the conversation, and only a person's
    # Touch ID can let the second one do anything. ``desktop_home``: where the model finds the user's folders.
    desktop_request: bool = False
    desktop_home: str | None = Field(default=None, pattern=r"^/(Users/[A-Za-z0-9._-]{1,64})$")

    @model_validator(mode="after")
    def _tentative_has_no_tools(self):
        if self.tentative and (self.tool_allowlist or self.background):
            raise ValueError("a tentative run can't have tools or run in the background")
        if self.desktop_request:
            if self.tentative or self.background or self.untrusted or self.input_mode != "voice":
                raise ValueError("a request about the Mac is spoken, finished, in the foreground and from the person alone")
            if not set(self.tool_allowlist or []) >= {"desktop_dry_run", "desktop_act"}:
                raise ValueError("a request about the Mac names both desktop tools")
        elif self.desktop_home is not None:
            raise ValueError("desktop_home belongs to a request about the Mac")
        return self


class Resolution(BaseModel):
    outcome: Literal["applied", "not_applied"]
    note: str | None = Field(default=None, max_length=2000)
    resume: bool = False


def _enabled() -> None:
    if not settings.runs_api_enabled:
        raise HTTPException(404, "Durable runs are turned off (RUNS_API_ENABLED).")


def _run(run: AgentRun, effects: list[RunEffect] | None = None) -> dict:
    out = {
        "id": run.id, "status": run.status, "agent_id": run.agent_id, "conversation_id": run.conversation_id,
        "background": run.background, "private": run.private, "attempt": run.attempt,
        "stop_requested": run.stop_requested, "tentative": run.tentative, "last_seq": run.last_seq, "result": run.result,
        "error": run.error, "error_code": run.error_code, "content_expired": run.content_purged_at is not None,
        "created_at": run.created_at, "started_at": run.started_at, "finished_at": run.finished_at,
        "deadline_at": run.deadline_at,
    }
    if effects is not None:
        out["effects"] = [
            {"id": e.id, "tool": e.tool, "read_only": e.read_only, "status": e.status, "arguments": e.arguments,
             "resolution": e.resolution, "note": e.note, "created_at": e.created_at}
            for e in effects
        ]
    return out


def _event(event: RunEvent) -> dict:
    return {"seq": event.seq, "type": event.type, **event.data,
            **({"content": event.content} if event.content is not None else {})}


async def _owned(run_id: str, user) -> AgentRun:
    run = await store.get(run_id, user.id)
    if run is None:
        raise HTTPException(404, "Run not found")
    return run


def _conflict(e: store.RunConflict) -> HTTPException:
    return HTTPException(e.status, str(e))


@router.get("/capabilities")
async def capabilities():
    """Whether runs are available, so a client never has to guess from a failure."""
    return {
        "enabled": settings.runs_api_enabled and run_executor.running,
        "version": 1,
        "operations": ["cancel", "pause", "resume", "resolve_effect", "confirm"],
        "tentative": True,
        "untrusted": True,
        "voice_desktop": desktop.enabled(),
    }


@router.post("/", status_code=201, dependencies=[Depends(_enabled)])
@limiter.limit(lambda: settings.rate_limit_chat)
async def create_run(
    request: Request,
    response: Response,
    payload: RunRequest,
    idempotency_key: str = Header(min_length=8, max_length=200),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Start a run. The same key and request return the same run (200); a changed request is refused (422)."""
    user_id = user.id
    body = payload.model_dump()
    if not payload.untrusted:
        del body["untrusted"]  # so that keys from before this field still match their request
    if not payload.desktop_request:
        del body["desktop_request"], body["desktop_home"]  # the same
    try:
        earlier = await store.find(user_id, idempotency_key, body)
    except store.RunConflict as e:
        raise _conflict(e) from e
    if earlier:  # answered even if the agent has been stopped since
        response.status_code = 200
        return _run(earlier)
    agent = await db.get(Agent, payload.agent_id)
    if agent is None:
        raise HTTPException(404, "Agent not found (composed agents can't run durably)")
    info = agent_manager.get_info(payload.agent_id)
    if not info:
        raise HTTPException(400, "Agent is not running. Start it first.")
    if info.get("llm_provider") in CLI_PROVIDERS and not info.get("purpose_id"):
        raise HTTPException(422, "This agent's model runs as a command-line agent, which can't run durably.")
    if not run_executor.running:
        raise HTTPException(503, "The run executor isn't running.")
    await db.commit()  # return the connection; the store uses its own
    private = agent_is_private(info)
    with profile_scope(private):
        held = held_capabilities(info)
    try:
        run, created = await store.create(user_id, idempotency_key, body, private=private, capabilities=held)
    except store.RunConflict as e:
        raise _conflict(e) from e
    if not created:
        response.status_code = 200
    run_executor.wake()
    return _run(run)


@router.get("/{run_id}", dependencies=[Depends(_enabled)])
async def get_run(run_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    run = await _owned(run_id, user)
    return _run(run, await store.effects_of(db, run_id))


@router.get("/{run_id}/events", dependencies=[Depends(_enabled)])
async def run_events(
    run_id: str,
    after: int = Query(default=0, ge=0),
    stream: bool = True,
    last_event_id: int | None = Header(default=None, ge=0),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Events after number ``after``, then new ones until the run ends.

    Numbers have no gaps. A client remembers the last one it handled, asks for
    what follows after reconnecting, and ignores any number it has already seen.
    """
    await _owned(run_id, user)
    await db.commit()  # a long stream must not hold a database connection
    after = max(after, last_event_id or 0)
    if not stream:
        return [_event(e) for e in await store.events_after(run_id, after)]
    user_id = user.id

    async def generate():
        seen, quiet = after, 0.0
        async with store.listen(run_id) as changed:
            while True:
                changed.clear()
                run = await store.get(run_id, user_id)  # read before the events, so none are missed at the end
                if run is None:
                    return
                events = await store.events_after(run_id, seen)
                for event in events:
                    seen, quiet = event.seq, 0.0
                    yield f"id: {event.seq}\ndata: {json.dumps(_event(event), default=str)}\n\n"
                if events:
                    continue
                if run.status in FINISHED:
                    return
                try:
                    async with asyncio.timeout(_POLL_SECONDS):  # not wait_for: on 3.11 it can swallow a cancel
                        await changed.wait()
                except asyncio.TimeoutError:
                    quiet += _POLL_SECONDS
                    if quiet >= _KEEPALIVE_SECONDS:
                        quiet = 0.0
                        yield ": waiting\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def _change(operation) -> dict:
    try:
        run = await operation
    except store.RunConflict as e:
        raise _conflict(e) from e
    run_executor.wake()
    return _run(run)


@router.post("/{run_id}/cancel", dependencies=[Depends(_enabled)])
async def cancel_run(run_id: str, user=Depends(get_current_user)):
    """End the run. No further tool starts; one already acting gets a moment to finish."""
    return await _change(store.request_stop(run_id, user.id, "cancel"))


@router.post("/{run_id}/confirm", dependencies=[Depends(_enabled)])
async def confirm_run(run_id: str, user=Depends(get_current_user)):
    """Keep a tentative run. To withdraw one, cancel it: nothing of it remains in the conversation."""
    return await _change(confirm(run_id, user.id))


@router.post("/{run_id}/pause", dependencies=[Depends(_enabled)])
async def pause_run(run_id: str, user=Depends(get_current_user)):
    """Stop after any tool now acting. The steps so far are kept for ``resume``."""
    return await _change(store.request_stop(run_id, user.id, "pause"))


@router.post("/{run_id}/resume", dependencies=[Depends(_enabled)])
async def resume_run(run_id: str, user=Depends(get_current_user)):
    return await _change(store.resume(run_id, user.id))


@router.post("/{run_id}/effects/{effect_id}/resolve", dependencies=[Depends(_enabled)])
async def resolve_effect(run_id: str, effect_id: str, payload: Resolution, user=Depends(get_current_user)):
    """Record what a person found out about an action whose outcome was unknown."""
    return await _change(store.resolve_effect(
        run_id, effect_id, user.id, payload.outcome, payload.note, payload.resume))
