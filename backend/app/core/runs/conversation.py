"""What a run leaves in its conversation, and the things a request sets off besides the answer.

An ordinary run saves the request when it begins and the reply when it ends. A
tentative run (the person may still be speaking) saves neither until it is
confirmed, and a withdrawn one leaves nothing.
"""

from __future__ import annotations

import json

from sqlalchemy import func, select, update

from app.core.runs import store
from app.models.agent import Agent
from app.models.agent_run import AgentRun, RunEvent
from app.models.conversation import Message


async def save_request(db, run: AgentRun) -> None:
    """Add the user's message, switch project and keep explicit facts, once. The caller holds the run's lock."""
    from app.core.memory_extraction import save_explicit_fact
    from app.core.project_memory_service import detect_project_switch, get_active_project, handle_project_switch

    if run.user_message_id is not None:
        return
    request = run.request
    message = Message(conversation_id=run.conversation_id, role="user", content=request["message"])
    db.add(message)
    await db.flush()
    if request.get("automation") or request.get("untrusted"):  # not only a person's words, so they neither switch the project nor are remembered
        run.user_message_id = message.id
        await db.flush()
        return
    notice = ""
    project = await get_active_project(db, run.agent_id)
    new = await detect_project_switch(db, request["message"])
    if new and new != project:
        notice, project = await handle_project_switch(db, run.agent_id, project, new), new
        store.add_event(db, run, "project_switch", {"project_id": new})
    await save_explicit_fact(db, await db.get(Agent, run.agent_id), request["message"], run.conversation_id)
    run.user_message_id = message.id
    run.request = {**request, "notice": notice, "project_id": project}
    await db.flush()


async def save_reply(db, run: AgentRun, status: str, text: str, error: str | None) -> bool:
    """Add the reply. True if memories should be extracted right away (``extract``)."""
    content = text if status == "succeeded" else f"{text}\n\n[{error}]".strip()
    steps = [{"type": "tool_start", "content": e.tool, "input": json.dumps(e.arguments, default=str)}
             for e in await store.effects_of(db, run.id)]
    used = (await db.execute(select(RunEvent.data).where(RunEvent.run_id == run.id, RunEvent.type == "model")
                             .order_by(RunEvent.seq.desc()).limit(1))).scalar_one_or_none()
    # Not the transaction's time: the request may be saved in the same one.
    db.add(Message(conversation_id=run.conversation_id, role="assistant", content=content,
                   tool_calls={**({"steps": steps} if steps else {}), **({"model": used} if used else {})} or None, created_at=func.clock_timestamp()))
    agent = await db.get(Agent, run.agent_id)
    if status != "succeeded" or agent is None or run.request.get("automation"):
        return False
    from app.core.memory_extraction import after_turn

    return await after_turn(db, agent, run.request["message"], text, run.conversation_id, run.request.get("project_id"))


async def extract(run: AgentRun, text: str) -> None:
    from app.api.routes.chat import _auto_extract_memories
    from app.core.memory_extraction import extract_now

    async with store.session() as db:
        agent = await db.get(Agent, run.agent_id)
    if agent is not None:
        extract_now(_auto_extract_memories(
            agent_id=agent.id, user_message=run.request["message"], assistant_response=text,
            llm_provider=agent.llm_provider, llm_model=agent.llm_model,
            project_id=run.request.get("project_id"), conversation_id=run.conversation_id))


async def forget(db, run: AgentRun) -> None:
    """Empty a withdrawn run. It was half a sentence, and nobody asked for its answer."""
    run.request, run.result = {**(run.request or {}), "message": ""}, None
    await db.flush()
    await db.execute(update(RunEvent).where(RunEvent.run_id == run.id).values(content=None))


async def confirm(run_id: str, user_id: str) -> AgentRun:
    """The person had finished: the tentative run counts from now on, as any other."""
    now = False
    async with store.locking() as db:
        run = await store._locked(db, run_id, user_id)
        if run.status == "cancelled":
            raise store.RunConflict("The run was withdrawn.")
        if run.tentative:
            run.tentative = False
            if run.status in store.FINISHED:
                if run.conversation_id:
                    await save_request(db, run)
                    now = await save_reply(db, run, run.status, run.result or "", run.error)
            else:
                store.add_event(db, run, "confirmed")
            await db.commit()
            await db.refresh(run)
    store.notify(run_id)
    if now:
        await extract(run, run.result or "")
    return run
