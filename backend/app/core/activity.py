"""What is under way, what waits for a person and what has ended, for an inbox in another app (S5).

A complete, short list and not a stream: the reader compares it with what it has, so nothing can be
missed or handled twice after a restart on either side. ``digest`` tells whether anything changed.

It holds names that a person gave (of a job, a workflow, a repository) and states. It never holds
text: no message, result, error or tool argument, and no title that was made from a message. For
those there is ``detail``, which is asked for when a person opens the item.

Conversations appear only if they were linked. Automations and reviews appear by themselves.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, func, or_, select

from app.models.action_approval import ActionApproval
from app.models.agent import Agent
from app.models.agent_run import FINISHED as RUN_FINISHED
from app.models.agent_run import AgentRun
from app.models.approval_request import ApprovalRequest, ApprovalStatus
from app.models.automation import FINISHED, AutomationRun
from app.models.conversation import Conversation, Message
from app.models.conversation_link import ConversationLink
from app.models.review import Review

VERSION = 1
KEEP_DAYS = 30
MOST_FINISHED = 200
NEEDS_YOU, RUNNING, DONE = "needs_you", "running", "done"


def _iso(at: datetime | None) -> str | None:
    return at.astimezone(timezone.utc).isoformat() if at else None


def digest(items: list[dict]) -> str:
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()[:32]


async def items(db: Any, user_id: str) -> list[dict]:
    found = await _automations(db, user_id) + await _conversations(db, user_id)
    return sorted(found, key=lambda i: (i["created_at"], i["id"]), reverse=True)


async def _automations(db: Any, user_id: str) -> list[dict]:
    mine = AutomationRun.user_id == user_id
    open_ = (await db.execute(select(AutomationRun).where(mine, AutomationRun.status.not_in(FINISHED)))).scalars().all()
    ended = (await db.execute(select(AutomationRun).where(
        mine, AutomationRun.status.in_(FINISHED),
        AutomationRun.finished_at > func.now() - timedelta(days=KEEP_DAYS),
    ).order_by(AutomationRun.finished_at.desc(), AutomationRun.id).limit(MOST_FINISHED))).scalars().all()

    runs = {run for row in open_ for run in row.waiting_on or []}
    states = dict((await db.execute(select(AgentRun.id, AgentRun.status).where(AgentRun.id.in_(runs)))).all())
    asked = dict((await db.execute(select(ActionApproval.run_id, func.min(ActionApproval.expires_at)).where(
        ActionApproval.run_id.in_(runs), ActionApproval.status == "pending").group_by(ActionApproval.run_id))).all())
    gate_of = ApprovalRequest.context["automation"].as_string()
    gates = dict((await db.execute(select(gate_of, ApprovalRequest.expires_at).where(
        ApprovalRequest.status == ApprovalStatus.pending.value,
        gate_of.in_([r.id for r in open_ if r.status == "waiting_gate"]),
    ).order_by(ApprovalRequest.created_at))).all())  # an execution waits at one gate at a time
    reviews = {r.automation_id: r for r in (await db.execute(select(Review).where(
        Review.automation_id.in_([r.id for r in [*open_, *ended] if r.kind == "review"])))).scalars()}

    out = []
    for row in [*open_, *ended]:
        review, until = reviews.get(row.id), None
        if row.status in FINISHED:
            state, group = row.status, NEEDS_YOU if row.status == "outcome_unknown" and not row.settled else DONE
        elif any(states.get(run) == "outcome_unknown" for run in row.waiting_on or []):
            state, group = "outcome_unknown", NEEDS_YOU
        elif times := [asked[run] for run in row.waiting_on or [] if run in asked]:
            state, group, until = "waiting_approval", NEEDS_YOU, min(times)
        elif row.id in gates:
            state, group, until = "waiting_gate", NEEDS_YOU, gates[row.id]
        else:
            state, group = (review.status if review else "queued" if row.status == "queued" else "running"), RUNNING
        out.append({
            "id": f"{'review' if row.kind == 'review' else 'automation'}:{row.id}",
            "kind": "review" if row.kind == "review" else "automation", "source": row.kind, "title": row.name,
            "private": row.private, "state": state, "group": group, "expires_at": _iso(until),
            "result": review.result if review else None,
            "created_at": _iso(row.created_at), "finished_at": _iso(row.finished_at),
        })
    return out


async def _conversations(db: Any, user_id: str) -> list[dict]:
    rows = (await db.execute(select(ConversationLink, Conversation, Agent).join(
        Conversation, Conversation.id == ConversationLink.conversation_id).join(
        Agent, Agent.id == Conversation.agent_id).where(ConversationLink.user_id == user_id))).all()
    ids = [c.id for _, c, _ in rows]
    last = {id_: (at, n) for id_, at, n in (await db.execute(select(
        Message.conversation_id, func.max(Message.created_at), func.count()).where(
        Message.conversation_id.in_(ids)).group_by(Message.conversation_id)))}
    working = set((await db.execute(select(AgentRun.conversation_id).where(
        AgentRun.conversation_id.in_(ids), AgentRun.status.not_in(RUN_FINISHED), AgentRun.tentative.is_(False)))).scalars())
    return [{
        "id": f"conversation:{c.id}", "kind": "conversation", "source": "conversation",
        "title": f"Conversation with {agent.name}",  # its own title is made from the first message
        "private": agent.execution_profile == "private_local", "state": "running" if c.id in working else "idle",
        "group": RUNNING if c.id in working else DONE, "expires_at": None, "result": None,
        "created_at": _iso(link.created_at), "finished_at": _iso(last[c.id][0]) if c.id in last else None,
        "messages": last[c.id][1] if c.id in last else 0,
    } for link, c, agent in rows]


async def detail(db: Any, user: Any, id_: str) -> dict | None:
    """The text of one item, for the person who opened it."""
    from app.core import reviews

    kind, _, key = id_.partition(":")
    if kind == "conversation":
        link = await db.get(ConversationLink, key)
        if link is None or link.user_id != user.id:
            return None
        c = await db.get(Conversation, key)
        agent = await db.get(Agent, c.agent_id)
        messages = (await db.execute(select(Message).where(
            Message.conversation_id == key, or_(Message.role == "user", and_(Message.role == "assistant", Message.content != "")),
        ).order_by(Message.created_at.desc(), Message.id).limit(200))).scalars().all()
        return {"id": id_, "title": c.title, "agent_id": c.agent_id, "conversation_id": c.id,
                "private": agent.execution_profile == "private_local",
                "messages": [{"id": m.id, "role": m.role, "text": m.content} for m in reversed(messages)]}
    row = await db.get(AutomationRun, key) if kind in ("automation", "review") else None
    if row is None or row.user_id != user.id or (row.kind == "review") != (kind == "review"):
        return None
    out = {"id": id_, "title": row.name, "private": row.private, "state": row.status, "error": row.error, "text": None}
    if kind == "review" and reviews.may_review(user):
        review = (await db.execute(select(Review).where(Review.automation_id == key))).scalar_one_or_none()
        out["text"] = reviews.opened(review.report) if review else None
    return out


async def link(db: Any, user_id: str, conversation_id: str) -> bool:
    if await db.get(Conversation, conversation_id) is None:
        return False
    found = await db.get(ConversationLink, conversation_id)
    if found is None:
        db.add(ConversationLink(conversation_id=conversation_id, user_id=user_id))
    return found is None or found.user_id == user_id


async def unlink(db: Any, user_id: str, conversation_id: str) -> None:
    found = await db.get(ConversationLink, conversation_id)
    if found is not None and found.user_id == user_id:
        await db.delete(found)
