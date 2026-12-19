"""Chat API routes — synchronous and streaming."""

import asyncio
import json
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, select, func as sa_func
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import ChatRequest, ChatResponse
from app.composed_agents.runner import run_once as composed_run_once
from app.core import action_policy, desktop
from app.core.execution_profile import agent_is_private, allowed_tool_ids, profile_scope, tool_limit, turn_allowlist
from app.core.model_choice import about_reply, first_choice
from app.core.redact import redact, redact_text
from app.core.memory_extraction import after_turn, extract_now, save_explicit_fact
from app.core.system_settings import sys_settings
from app.core.thinking import VOICE, request_kind
from app.core.agent_manager import agent_manager
from app.core.conversation_window import PrivateConversation, get_windowed_history
from app.core.orchestrator import orchestrator
from app.config import settings
from app.core.rate_limiter import limiter
from app.db.session import async_session_factory, get_db
from app.models.agent import Agent
from app.models.composed_agent import ComposedAgent
from app.models.conversation import Conversation, Message
from app.models.guardrail_event import GuardrailEvent

router = APIRouter(prefix="/chat", tags=["chat"])


@contextmanager
def _turn_options(payload: ChatRequest, untrusted: bool = False):
    """What the request asks of its turn: how it was entered and which tools it may call."""
    kind = request_kind(VOICE) if payload.input_mode == "voice" else nullcontext()
    origin = action_policy.SPOKEN if payload.input_mode == "voice" else action_policy.TYPED
    if untrusted:  # another agent's text is in this conversation
        origin = action_policy.AUTONOMOUS
    with kind, action_policy.origin_scope(origin), action_policy.enforced_scope(untrusted), tool_limit(turn_allowlist(payload.input_mode, payload.tool_allowlist)):
        yield


@router.get("/capabilities")
async def chat_capabilities(agent_id: str, db: AsyncSession = Depends(get_db)):
    """What a chat request can ask for, and how this agent runs. Lets a client refuse instead of guess."""
    info = agent_manager.get_info(agent_id)
    tools = allowed_tool_ids(list(info.get("enabled_tools") or []), info) if info else []
    provider, model = await first_choice(info, info.get("purpose_id"), db) if info else (None, None)
    return {
        "provider": provider, "model": model,  # the first choice; a turn says if it gets another
        "tool_allowlist": True,
        "input_modes": ["text", "voice"],
        "running": info is not None,
        "private": agent_is_private(info) if info else None,
        "tools": tools,
        "voice_cloud_allowed": sys_settings.get("voice_cloud_allowed") is True,
        "voice_desktop": desktop.enabled() and {"desktop_dry_run", "desktop_act"} <= set(tools),
    }


async def _log_bg_error(exc: Exception, agent_id: str | None, task: str) -> None:
    """Fire-and-forget helper: persist a background error without crashing callers."""
    from app.core.error_logger import log_error
    await log_error(
        source="background_task",
        error=exc,
        severity="warning",
        agent_id=agent_id,
        context={"task": task},
    )


async def _auto_extract_memories(
    agent_id: str, user_message: str, assistant_response: str,
    llm_provider: str, llm_model: str,
    project_id: str | None = None,
    conversation_id: str | None = None,
):
    """Background task: extract and persist key facts from a conversation exchange.

    Used when memory_extraction_mode is "immediate".
    """
    try:
        from app.core.memory_service import memory_service
        async with async_session_factory() as db:
            await memory_service.auto_extract(
                db=db,
                agent_id=agent_id,
                user_message=user_message,
                assistant_response=assistant_response,
                llm_provider=llm_provider,
                llm_model=llm_model,
            )
            # Auto-extract decisions if project is active
            if project_id:
                from app.core.project_memory_service import auto_extract_decisions
                await auto_extract_decisions(
                    db=db,
                    project_id=project_id,
                    agent_id=agent_id,
                    user_message=user_message,
                    assistant_response=assistant_response,
                    llm_provider=llm_provider,
                    llm_model=llm_model,
                    conversation_id=conversation_id,
                )
            await db.commit()
    except Exception as exc:
        # Never crash the chat route, but do persist the error for Evolve visibility
        import asyncio
        from app.core.error_logger import log_error
        asyncio.create_task(log_error(
            source="background_task",
            error=exc,
            severity="warning",
            agent_id=agent_id,
            context={"task": "auto_extract_memories"},
        ))


async def _chat_with_composed_agent(
    composed: ComposedAgent,
    payload: ChatRequest,
    db: AsyncSession,
) -> ChatResponse:
    """Run a composed agent through the chat surface.

    Reuses the same Conversation / Message persistence as the monolithic path
    so chat history is uniform. Memory injection is intentionally skipped for
    this slice — the composed agent's graph_spec is the source of truth for
    behavior. Streaming returns the full response as a single chunk; LangGraph
    node-level streaming is a follow-up.
    """
    # Conversation lifecycle — mirror the monolithic path.
    if payload.conversation_id:
        conversation = await db.get(Conversation, payload.conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
    else:
        conversation = Conversation(
            agent_id=composed.id,
            title=payload.message[:100],
            source="ui",
        )
        db.add(conversation)
        await db.flush()
        await db.refresh(conversation)

    user_msg = Message(
        conversation_id=conversation.id,
        role="user",
        content=payload.message,
    )
    db.add(user_msg)
    await db.flush()

    # Compose the input: prior assistant/user messages concatenated as a single
    # multi-turn string. Composed agents currently take one input; future
    # work can rebuild a true message list.
    chat_history = await get_windowed_history(db, conversation.id, exclude_last=True)
    if chat_history:
        history_text = "\n\n".join(
            f"{m.get('role', '?').upper()}: {m.get('content', '')}" for m in chat_history
        )
        effective = f"{history_text}\n\nUSER: {payload.message}"
    else:
        effective = payload.message

    try:
        run_id, final = await composed_run_once(
            composed.id, composed.version, composed.graph_spec, effective
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Composed agent run failed: {exc}")

    messages = final.get("messages") or []
    last = messages[-1] if messages else None
    output = ""
    if last is not None:
        c = last.content
        if isinstance(c, str):
            output = c
        elif isinstance(c, list):
            output = "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in c)

    # Persist the audit log inline (mirrors the /run endpoint).
    try:
        for g in (final.get("guardrail_results") or []):
            db.add(
                GuardrailEvent(
                    composed_agent_id=composed.id,
                    run_id=run_id,
                    guardrail_id=g.guardrail_id,
                    stage=g.stage,
                    action=g.action,
                    passed=g.passed,
                    reason=g.reason,
                    score=g.score,
                    latency_ms=g.latency_ms,
                )
            )
        await db.flush()
    except Exception:
        # Audit-log write is best-effort; the chat reply still goes through.
        pass

    assistant_msg = Message(
        conversation_id=conversation.id,
        role="assistant",
        content=redact_text(output),
    )
    db.add(assistant_msg)
    await db.flush()
    await db.refresh(assistant_msg)

    return ChatResponse(
        conversation_id=conversation.id,
        message_id=assistant_msg.id,
        content=output,
        tool_calls=None,
    )


@router.post("/", response_model=ChatResponse)
@limiter.limit(lambda: settings.rate_limit_chat)
async def chat(request: Request, payload: ChatRequest, db: AsyncSession = Depends(get_db)):
    """Send a message to an agent and get a response."""
    # Resolve the id: monolithic Agent OR ComposedAgent. The two tables share
    # the same id space (uuid), but ids never collide because they're generated
    # independently.
    agent = await db.get(Agent, payload.agent_id)
    if not agent:
        composed = await db.get(ComposedAgent, payload.agent_id)
        if composed is not None and turn_allowlist(payload.input_mode, payload.tool_allowlist) is not None:
            raise HTTPException(status_code=422, detail="Composed agents can't limit their tools")
        if composed is not None:
            return await _chat_with_composed_agent(composed, payload, db)
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent_manager.is_running(payload.agent_id):
        raise HTTPException(status_code=400, detail="Agent is not running. Start it first.")

    # Detect project switch
    active_project_id = None
    switch_notice = ""
    try:
        from app.core.project_memory_service import (
            detect_project_switch, get_active_project, handle_project_switch
        )
        active_project_id = await get_active_project(db, payload.agent_id)
        new_project_id = await detect_project_switch(db, payload.message)
        if new_project_id and new_project_id != active_project_id:
            switch_notice = await handle_project_switch(
                db, payload.agent_id, active_project_id, new_project_id
            )
            active_project_id = new_project_id
    except Exception as exc:
        asyncio.create_task(_log_bg_error(exc, payload.agent_id, "detect_project_switch"))

    # Get or create conversation
    if payload.conversation_id:
        conversation = await db.get(Conversation, payload.conversation_id)
        # Another agent's conversation may hold what this agent must not see.
        if not conversation or conversation.agent_id != payload.agent_id:
            raise HTTPException(status_code=404, detail="Conversation not found")
    else:
        conversation = Conversation(
            agent_id=payload.agent_id,
            title=payload.message[:100],
            source="ui",
            project_id=active_project_id,
        )
        db.add(conversation)
        await db.flush()
        await db.refresh(conversation)

    # Save user message
    user_msg = Message(
        conversation_id=conversation.id,
        role="user",
        content=payload.message,
    )
    db.add(user_msg)
    await db.flush()
    await save_explicit_fact(db, agent, payload.message, conversation.id)

    # Load chat history (windowed — summary + recent messages for long conversations)
    try:
        with profile_scope(agent_is_private(agent)):
            chat_history = await get_windowed_history(db, conversation.id, exclude_last=True)
    except PrivateConversation as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    # Prepend switch notice to message if project changed
    effective_message = payload.message
    if switch_notice:
        effective_message = f"[System: {switch_notice}]\n\n{payload.message}"

    # Set conversation context for browser session scoping
    from app.core.browser_session_manager import current_conversation_id
    current_conversation_id.set(str(conversation.id))

    # Route to agent (pass db for memory injection)
    with _turn_options(payload, conversation.untrusted):
        result = await orchestrator.route_message(
            agent_id=payload.agent_id,
            message=effective_message,
            chat_history=chat_history,
            db=db,
            purpose_override_id=payload.purpose_override_id,
        )

    # Save assistant response
    assistant_msg = Message(
        conversation_id=conversation.id,
        role="assistant",
        content=redact_text(result["output"]),
        tool_calls=about_reply(result.get("intermediate_steps"), result.get("model")),
    )
    db.add(assistant_msg)
    await db.flush()
    await db.refresh(assistant_msg)

    if not result.get("error") and await after_turn(
        db, agent, payload.message, result["output"], conversation.id, active_project_id
    ):
        extract_now(_auto_extract_memories(
            agent_id=payload.agent_id,
            user_message=payload.message,
            assistant_response=result["output"],
            llm_provider=agent.llm_provider,
            llm_model=agent.llm_model,
            project_id=active_project_id,
            conversation_id=conversation.id,
        ))

    return ChatResponse(
        conversation_id=conversation.id,
        message_id=assistant_msg.id,
        content=result["output"],
        tool_calls=assistant_msg.tool_calls,
    )


@router.post("/stream")
@limiter.limit(lambda: settings.rate_limit_chat)
async def chat_stream(request: Request, payload: ChatRequest, db: AsyncSession = Depends(get_db)):
    """Send a message to an agent and stream the response."""
    agent = await db.get(Agent, payload.agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent_manager.is_running(payload.agent_id):
        raise HTTPException(status_code=400, detail="Agent is not running.")

    # Detect project switch
    active_project_id = None
    switch_notice = ""
    try:
        from app.core.project_memory_service import (
            detect_project_switch, get_active_project, handle_project_switch
        )
        active_project_id = await get_active_project(db, payload.agent_id)
        new_project_id = await detect_project_switch(db, payload.message)
        if new_project_id and new_project_id != active_project_id:
            switch_notice = await handle_project_switch(
                db, payload.agent_id, active_project_id, new_project_id
            )
            active_project_id = new_project_id
    except Exception as exc:
        asyncio.create_task(_log_bg_error(exc, payload.agent_id, "detect_project_switch"))

    # Get or create conversation
    if payload.conversation_id:
        conversation = await db.get(Conversation, payload.conversation_id)
        # Another agent's conversation may hold what this agent must not see.
        if not conversation or conversation.agent_id != payload.agent_id:
            raise HTTPException(status_code=404, detail="Conversation not found")
    else:
        conversation = Conversation(
            agent_id=payload.agent_id,
            title=payload.message[:100],
            source="ui",
            project_id=active_project_id,
        )
        db.add(conversation)
        await db.flush()
        await db.refresh(conversation)

    # Save user message
    user_msg = Message(
        conversation_id=conversation.id,
        role="user",
        content=payload.message,
    )
    db.add(user_msg)
    await db.flush()
    await save_explicit_fact(db, agent, payload.message, conversation.id)

    # Load chat history (windowed — summary + recent messages for long conversations)
    try:
        with profile_scope(agent_is_private(agent)):
            chat_history = await get_windowed_history(db, conversation.id, exclude_last=True)
    except PrivateConversation as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    conversation_id, untrusted = conversation.id, conversation.untrusted
    agent_id = payload.agent_id
    user_message = payload.message
    if switch_notice:
        user_message = f"[System: {switch_notice}]\n\n{payload.message}"

    # Set conversation context for browser session scoping
    from app.core.browser_session_manager import current_conversation_id as _conv_id_var
    _conv_id_var.set(str(conversation_id))

    # Commit conversation + user message before streaming starts,
    # so the conversation appears in the sidebar immediately.
    await db.commit()

    async def event_generator():
        with _turn_options(payload, untrusted):
            async for event in _events():
                yield event

    async def _events():
        full_response = ""
        intermediate_steps = []
        used = None

        # Send conversation ID first
        yield f"data: {json.dumps({'type': 'meta', 'conversation_id': conversation_id})}\n\n"

        # Send project switch event if applicable
        if switch_notice and active_project_id:
            yield f"data: {json.dumps({'type': 'project_switch', 'project_id': active_project_id})}\n\n"

        async for chunk in orchestrator.stream_message(
            agent_id=agent_id,
            message=user_message,
            chat_history=chat_history,
            db=db,
            purpose_override_id=payload.purpose_override_id,
        ):
            if chunk["type"] == "token":
                full_response += chunk["content"]
            elif chunk["type"] == "fallback":
                full_response = ""  # the next model starts the answer again
            elif chunk["type"] == "model":
                used = chunk
            elif chunk["type"] == "tool_start":
                intermediate_steps.append(chunk)
            yield f"data: {json.dumps(chunk)}\n\n"

        # Save assistant message with a fresh session
        extract_immediately = False
        try:
            async with async_session_factory() as save_db:
                assistant_msg = Message(
                    conversation_id=conversation_id,
                    role="assistant",
                    content=redact_text(full_response),
                    tool_calls=about_reply(intermediate_steps, used),
                )
                save_db.add(assistant_msg)
                extract_immediately = await after_turn(
                    save_db, agent, payload.message, full_response, conversation_id, active_project_id
                )
                await save_db.commit()
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Failed to save assistant message: {e}")

        yield f"data: {json.dumps({'type': 'complete', 'content': full_response})}\n\n"

        if extract_immediately:
            extract_now(_auto_extract_memories(
                agent_id=agent_id,
                user_message=payload.message,
                assistant_response=full_response,
                llm_provider=agent.llm_provider,
                llm_model=agent.llm_model,
                project_id=active_project_id,
                conversation_id=conversation_id,
            ))

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

# ─── File Context Extraction ──────────────────────────────────────────────────

_ALLOWED_CONTEXT_TYPES = {".pdf", ".txt", ".md", ".csv", ".json", ".rst"}
_MAX_CONTEXT_CHARS = 15_000


@router.post("/extract-file-context")
async def extract_file_context(file: UploadFile = File(...)):
    """Extract text from an uploaded file to use as message context.

    Supports: .pdf, .txt, .md, .csv, .json, .rst (max 20 MB).
    Returns the extracted text truncated to 15,000 characters.
    """
    import os
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in _ALLOWED_CONTEXT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext}'. Allowed: {', '.join(_ALLOWED_CONTEXT_TYPES)}",
        )

    raw = await file.read()
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File exceeds 20 MB limit.")

    try:
        if ext == ".pdf":
            from app.core.rag_service import _extract_pdf_text
            content = _extract_pdf_text(raw)
        else:
            content = raw.decode("utf-8", errors="replace")
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"Could not extract text: {e}")

    truncated = len(content) > _MAX_CONTEXT_CHARS
    return {
        "filename": file.filename,
        "content": content[:_MAX_CONTEXT_CHARS],
        "char_count": min(len(content), _MAX_CONTEXT_CHARS),
        "truncated": truncated,
    }


# ─── Daily Usage ──────────────────────────────────────────────────────────────

@router.get("/usage/{agent_id}")
async def agent_daily_usage(agent_id: str, db: AsyncSession = Depends(get_db)):
    """Get today's request count for an agent."""
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    result = await db.execute(
        select(sa_func.count(Message.id))
        .join(Conversation, Message.conversation_id == Conversation.id)
        .where(
            Conversation.agent_id == agent_id,
            Message.role == "user",
            Message.created_at >= today_start,
        )
    )
    count = result.scalar() or 0
    return {
        "agent_id": agent_id,
        "date": str(date.today()),
        "request_count": count,
    }


# ─── Conversation History ─────────────────────────────────────────────────────

@router.get("/conversations/{agent_id}")
async def list_conversations(agent_id: str, db: AsyncSession = Depends(get_db)):
    """List all conversations for an agent."""
    result = await db.execute(
        select(Conversation)
        .where(Conversation.agent_id == agent_id)
        .order_by(Conversation.updated_at.desc())
    )
    conversations = result.scalars().all()
    return [
        {
            "id": c.id,
            "title": c.title,
            "source": c.source,
            "created_at": str(c.created_at),
            "updated_at": str(c.updated_at),
        }
        for c in conversations
    ]


@router.delete("/conversations/{agent_id}/{conversation_id}")
async def delete_conversation(
    agent_id: str, conversation_id: str, db: AsyncSession = Depends(get_db)
):
    """Delete a conversation and all its messages."""
    result = await db.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.agent_id == agent_id,
        )
    )
    conv = result.scalar_one_or_none()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    await db.execute(delete(Message).where(Message.conversation_id == conversation_id))
    await db.delete(conv)
    await db.commit()
    return {"status": "deleted"}


@router.get("/conversations/{agent_id}/{conversation_id}/messages")
async def get_conversation_messages(
    agent_id: str, conversation_id: str, db: AsyncSession = Depends(get_db)
):
    """Get all messages in a conversation."""
    result = await db.execute(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at)
    )
    messages = result.scalars().all()
    return [
        {
            "id": m.id,
            "role": m.role,
            "content": m.content,
            "tool_calls": m.tool_calls,
            "created_at": str(m.created_at),
        }
        for m in messages
    ]
