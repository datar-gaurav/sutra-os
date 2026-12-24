"""What Sutra may do on its own outside the tool gate: Docker scripts, n8n, webhooks, notifications.

No model chooses these actions; they are set up once and then run on a schedule or an event. So a
person permits the set-up instead of each action. The permission holds for exactly what was set up:
a digest over the address, the script's content or the recipient. Any change ends it.

Only a person signed in to Sutra can permit. What a program with an API key sets up or changes waits
for that. Services from before S3.1 have no row here. They go on working and are counted as
"audited", until they are changed or ``TOOL_GATE_MODE`` is enforce.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from app.core import action_policy, gate_stats
from app.core.action_approvals import SESSION, audit
from app.db.session import async_session_factory
from app.models.authorization import ServicePermission

NOT_NEEDED, PERMITTED, WAITING, AUDITED = "not_needed", "permitted", "waiting", "audited"


class NotPermitted(RuntimeError):
    pass


def scripts_folder() -> Path:
    return Path(os.getcwd(), "scripts").resolve()


def script_path(name: str) -> Path:
    """The script itself, never something outside the folder."""
    path = (scripts_folder() / name).resolve()
    if path.parent != scripts_folder() or path.suffix != ".py" or not path.is_file():
        raise NotPermitted(f"There is no script called {os.path.basename(name)!r} in the scripts folder.")
    return path


def job_definition(job: Any) -> dict | None:
    """The parts of a job that act outside the tool gate. None: it has none."""
    parts: dict[str, Any] = {}
    if job.execution_type == "n8n_workflow":
        parts["n8n"] = job.n8n_webhook_url or ""
    elif job.execution_type == "docker_script":
        try:
            parts["script"] = [job.script_name, hashlib.sha256(script_path(job.script_name or "").read_bytes()).hexdigest()]
        except (NotPermitted, OSError):
            parts["script"] = [job.script_name, None]
    if job.notify_email:
        parts["email"] = job.notify_email
    if job.notify_telegram_chat_id:
        parts["telegram"] = job.notify_telegram_chat_id
    if not parts:
        return None
    # Whose output is sent there matters as much as the address.
    return {**parts, "type": job.execution_type, "target": job.target_id, "prompt": job.prompt_text}


def batch_definition(batch: Any) -> dict | None:
    """Only how its jobs ended is sent. The jobs have permissions of their own."""
    parts = {"email": batch.notify_email, "telegram": batch.notify_telegram_chat_id}
    return {k: v for k, v in parts.items() if v} or None


def webhook_definition(sub: Any) -> dict:
    return {"url": str(sub.url), "events": sorted(sub.events or []), "agent": sub.agent_id, "headers": sub.headers or {}}


def digest(definition: dict) -> str:
    return hashlib.sha256(json.dumps(definition, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class Service:
    subject: str
    name: str
    does: str
    definition: dict
    active: bool
    new: bool  # made under S3's rules, so a missing row isn't a service from before


TRIAGE = "service:fleet-triage"


def triage_definition() -> dict:
    from app.core.fleet_orchestrator import _parse_repos

    return {"repos": sorted(_parse_repos())}


async def services(db: Any) -> list[Service]:
    from app.models.batch_job import BatchJob
    from app.models.job import Job
    from app.models.webhook import WebhookSubscription

    out = []
    for job in (await db.execute(select(Job).order_by(Job.name))).scalars():
        if (d := job_definition(job)) is None:
            continue
        does = [text for key, text in (
            ("n8n", f"starts the n8n workflow at {d.get('n8n')}"),
            ("script", f"runs the script {(d.get('script') or [''])[0]} in Docker, without network"),
            ("email", f"emails its output to {d.get('email')}"),
            ("telegram", f"sends its output to the Telegram chat {d.get('telegram')}")) if key in d]
        out.append(Service(f"job:{job.id}", job.name, "; ".join(does), d, bool(job.is_active), job.enforce_approvals))
    for batch in (await db.execute(select(BatchJob).order_by(BatchJob.name))).scalars():
        if d := batch_definition(batch):
            out.append(Service(f"batch:{batch.id}", batch.name, "sends how its jobs ended to " + " and ".join(d.values()),
                               d, bool(batch.is_active), False))
    for sub in (await db.execute(select(WebhookSubscription).order_by(WebhookSubscription.name))).scalars():
        out.append(Service(f"webhook:{sub.id}", sub.name, f"sends {', '.join(sub.events or [])} to {sub.url}",
                           webhook_definition(sub), sub.is_active, False))
    if repos := triage_definition()["repos"]:
        out.append(Service(TRIAGE, "Fleet triage", "every hour lets a coding agent work on an open issue of "
                           + ", ".join(repos), {"repos": repos}, True, False))
    return out


async def set_up(
    db: Any, subject: str, definition: dict | None, *, via: str, user_id: str | None, before: dict | None = None,
) -> None:
    """Something was created or changed. In the same transaction, so it can't run in between.

    ``before`` is what it was, so that renaming an older service doesn't make it a new one.
    """
    row = await db.get(ServicePermission, subject, with_for_update=True)
    if row is None and before is not None and before == definition:
        return
    if definition is None:
        if row:
            await db.delete(row)
        return
    now = digest(definition)
    if row and row.digest == now:
        return  # changed in another respect, such as its name
    if row is None:
        row = ServicePermission(subject=subject)
        db.add(row)
    person = via == SESSION
    row.digest, row.granted_by = (now, user_id) if person else (None, None)
    if person:
        audit(db, user_id, "service.permit", "service", subject, {"digest": now})


async def forget(db: Any, subject: str) -> None:
    if row := await db.get(ServicePermission, subject):
        await db.delete(row)


async def state(db: Any, subject: str, definition: dict | None, *, new: bool) -> str:
    """``new``: made under S3's rules, so a missing row isn't a service from before."""
    if definition is None:
        return NOT_NEEDED
    row = await db.get(ServicePermission, subject, populate_existing=True)
    if row and row.digest == digest(definition) and await _may_permit(db, row.granted_by):
        return PERMITTED
    return WAITING if row or new or action_policy.enforced() else AUDITED


async def _may_permit(db: Any, user_id: str | None) -> bool:
    from app.models.user import User

    user = await db.get(User, user_id) if user_id else None
    return bool(user and user.is_active)


async def require(subject: str, definition: dict | None, *, name: str, kind: str, new: bool = False) -> str:
    """Right before the service acts. ``name`` is what the dashboard shows. Returns the state."""
    async with async_session_factory() as db:
        found = await state(db, subject, definition, new=new)
    if found == WAITING:
        gate_stats.count(name, kind, "refused")
        raise NotPermitted("Not permitted: a signed-in person has to allow this in Sutra first, "
                           "also after every change to it.")
    if found != NOT_NEEDED:
        gate_stats.count(name, kind, "allowed" if found == PERMITTED else "audited")
    return found


def person_only(caller: Any, name: str, kind: str = action_policy.EXTERNAL) -> None:
    """For requests that start consequential work directly: a program with an API key can't, once enforced."""
    if caller.via != "api_key":
        return
    enforced = action_policy.enforced()
    gate_stats.count(name, kind, "refused" if enforced else "audited")
    if enforced:
        raise HTTPException(403, "Sign in to Sutra to do this; an API key can't.")
