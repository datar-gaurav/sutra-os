"""Read-only answers from the user's own Mac apps, for the spoken assistant.

Nothing here changes anything. Cadence (tasks, goals, brief, agenda, review) is read through scripts/cadence_bridge.py;
Apple Mail (sender, subject, time, body) through the Smart Organizer bridge. Both run on this Mac and answer on
localhost, so what they return stays here with a local model. The capability ``personal_read`` is off unless an agent
is given it (app/core/execution_profile.py).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
from langchain_core.tools import tool

from app.config import settings

logger = logging.getLogger(__name__)

PERSONAL_TOOL_IDS = {
    "cadence_brief", "cadence_tasks", "cadence_goals", "cadence_agenda", "cadence_review",
    "mail_recent", "mail_read_message", "list_agents", "recent_activity",
}
_BODY_CHARS = 1500


async def _cadence(what: str) -> str:
    url, token = settings.cadence_bridge_url.rstrip("/"), settings.cadence_bridge_token
    if not url or not token:
        return "Error: the Cadence bridge is not set up (CADENCE_BRIDGE_URL / CADENCE_BRIDGE_TOKEN)."
    try:
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            resp = await client.get(f"{url}/cadence/{what}", headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError:
        return "Error: the Cadence bridge on this Mac is not reachable. Is scripts/cadence_bridge.py running?"
    if resp.status_code != 200:
        return f"Error: the Cadence bridge answered {resp.status_code}."
    data = resp.json()
    if data.get("error"):
        return f"Error from Cadence: {data['error']}"
    return json.dumps(data, ensure_ascii=False)


def create_personal_tools(agent_id: str):
    @tool("cadence_brief")
    async def cadence_brief() -> str:
        """Cadence's brief: what to do next, today's short list with the reason for each, and the week's themes."""
        return await _cadence("brief")

    @tool("cadence_tasks")
    async def cadence_tasks() -> str:
        """The user's open Cadence tasks with priority (higher is more important), deadline, estimate and whether they are still in the inbox."""
        return await _cadence("tasks")

    @tool("cadence_goals")
    async def cadence_goals() -> str:
        """The user's Cadence goals with domain, priority and status."""
        return await _cadence("goals")

    @tool("cadence_agenda")
    async def cadence_agenda() -> str:
        """Today's and tomorrow's meetings as Cadence last wrote them (title, times, availability).
        "available": false means Cadence cannot read the calendar; say that instead of guessing."""
        return await _cadence("agenda")

    @tool("cadence_review")
    async def cadence_review() -> str:
        """Counts of today's outcomes from the evening check-in: done, partial, missed, moved."""
        return await _cadence("review")

    @tool("mail_recent")
    async def mail_recent(hours: int = 24, unread_only: bool = False, limit: int = 15) -> str:
        """Recent messages in the user's Apple Mail inbox: sender, subject, when it arrived, whether it was read.

        Args:
            hours: How far back to look (1 to 336).
            unread_only: Only messages not yet read.
            limit: Most messages to return (1 to 30).
        """
        from app.tools.extensions.smart_organizer import _bridge_get_new_mail

        hours, limit = max(1, min(int(hours), 336)), max(1, min(int(limit), 30))
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            messages = await _bridge_get_new_mail(agent_id, since, 200)
        except ValueError as exc:
            return f"Error: Apple Mail could not be read ({exc})"
        if unread_only:
            messages = [m for m in messages if not m.get("read")]
        messages = sorted(messages, key=lambda m: m.get("received_at", ""), reverse=True)[:limit]
        rows = [
            {"message_id": m.get("message_id"), "from": m.get("sender"), "subject": m.get("subject"),
             "received_at": m.get("received_at"), "read": bool(m.get("read"))}
            for m in messages
        ]
        if not rows:
            return f"No {'unread ' if unread_only else ''}mail in the last {hours} hours."
        return json.dumps({"hours": hours, "count": len(rows), "messages": rows}, ensure_ascii=False)

    @tool("mail_read_message")
    async def mail_read_message(message_id: str) -> str:
        """The start of one message's text, by the message_id that mail_recent gave. Use it to summarise a message."""
        from app.tools.extensions.smart_organizer import _bridge_get_body

        body = (await _bridge_get_body(agent_id, message_id)).strip()
        if not body:
            return "No text could be read for that message."
        return body[:_BODY_CHARS] + (" …(cut)" if len(body) > _BODY_CHARS else "")

    @tool("list_agents")
    async def list_agents() -> str:
        """The agents that are running now and what each is for. Use it to see who could help, or what is running."""
        from app.tools.agent_tools import running_agents

        return running_agents()

    @tool("recent_activity")
    async def recent_activity(hours: int = 12) -> str:
        """What the agents and automations did lately, from Sutra's own records: runs (agent, state, time), automations, and Sutra tasks that changed.
        Use it for "what are my agents working on" and "what happened overnight". It does not cover code commits or what was said in chats."""
        from sqlalchemy import text

        from app.db.session import async_session_factory

        hours = max(1, min(int(hours), 168))
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        async with async_session_factory() as db:
            runs = (await db.execute(text(
                "select a.name, r.status, r.created_at from agent_runs r join agents a on a.id = r.agent_id "
                "where r.created_at > :s order by r.created_at desc limit 25"), {"s": since})).all()
            autos = (await db.execute(text(
                "select name, status, created_at from automation_runs where created_at > :s order by created_at desc limit 15"),
                {"s": since})).all()
            tasks = (await db.execute(text(
                "select title, status, updated_at from tasks where updated_at > :s order by updated_at desc limit 15"),
                {"s": since})).all()
        from zoneinfo import ZoneInfo

        zone = ZoneInfo(settings.proactive_timezone)
        fmt = lambda t: t.astimezone(zone).strftime("%a %H:%M")  # noqa: E731
        out = {
            "window_hours": hours,
            "times_are": f"local time ({settings.proactive_timezone})",
            "agent_runs": [{"agent": r[0], "state": r[1], "at": fmt(r[2])} for r in runs],
            "automations": [{"name": r[0], "state": r[1], "at": fmt(r[2])} for r in autos],
            "tasks_changed": [{"title": r[0], "status": r[1], "at": fmt(r[2])} for r in tasks],
            "not_covered": "code commits and the content of chats",
        }
        if not (runs or autos or tasks):
            out["note"] = "Nothing was recorded in this window."
        return json.dumps(out, ensure_ascii=False)

    return [recent_activity, cadence_brief, cadence_tasks, cadence_goals, cadence_agenda, cadence_review, mail_recent, mail_read_message, list_agents]
