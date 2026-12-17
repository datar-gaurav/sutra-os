"""Requests to Mac apps, as a dry run (S8.1): the Mac says what it would do, and nothing can be done.

  agent     calls ``desktop_dry_run`` with up to five steps from ACTIONS, all in one app
  Sutra     checks them against its own rules and keeps them for a minute
  Mac app   fetches them through Powerdial's companion, looks at the real target, and answers
            with a kind for each step. It decides for itself; this file is only the first check.
  agent     is told kind, way and what it would need. Never what the Mac saw: names, paths and
            window titles stay on the Mac, so nothing from the screen reaches a model.

There is no message that asks the Mac to act, and an answer that claims it did is refused.
Only a private agent with the capability ``mac_apps`` can ask. ``DESKTOP_MODE`` is off or dry_run;
anything else counts as off.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select, text, update

from app.config import settings
from app.core import action_policy, vault
from app.core.runs import store
from app.models.desktop import DesktopRequest

VERSION = 1
APPS = ("TextEdit", "Preview", "Notes", "Finder")  # in the order in which they are to be switched on
MOST_STEPS, MOST_TEXT, LASTS, MOST_OPEN, KEEP_DAYS = 5, 4000, 60, 3, 90
LOOK, HARMLESS, CHANGE, EXTERNAL, DESTRUCTIVE, REFUSED = "look", "harmless", "change", "external", "destructive", "refused"
ORDER = (LOOK, HARMLESS, CHANGE, EXTERNAL, DESTRUCTIVE, REFUSED)
NEEDS = {
    LOOK: "nothing more, for an app on the list", HARMLESS: "a tap the first time for this app",
    CHANGE: "approval of exactly this", EXTERNAL: "Touch ID, each time", DESTRUCTIVE: "Touch ID, each time",
}
# Why something isn't done. Fixed words, because the Mac's own could carry text from a window.
REASONS = {
    "app_not_allowed": "the app isn't on the list on the Mac", "not_found": "it isn't there", "ambiguous": "there is more than one",
    "unknown_control": "it isn't known what this control does", "secure_field": "it is a password field",
    "kind_of_file": "files of this kind aren't opened", "protected_place": "this place is off limits",
    "changed": "the target changed in between", "busy": "another request has the desktop",
    "stopped": "it was stopped on the Mac", "locked": "the Mac is locked", "off": "desktop requests are off on the Mac",
    "not_built": "this isn't built yet", "group": "these steps can't be approved together", "invalid": "the request isn't valid",
}


class Refused(Exception):
    """Said to the model and to the caller. Contains nothing from the request."""


class Step(BaseModel):
    """One action. The fields are the whole language: no program, script, address or position on the screen."""

    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["look_at_window", "open_document", "bring_forward", "show_in_finder", "type_text", "press"]
    app: Literal["TextEdit", "Preview", "Notes", "Finder"]
    path: str | None = Field(default=None, max_length=1000)
    window: str | None = Field(default=None, max_length=300)
    control: str | None = Field(default=None, max_length=100)
    text: str | None = Field(default=None, max_length=MOST_TEXT)


# action → (kind at least, fields it needs)
ACTIONS: dict[str, tuple[str, frozenset[str]]] = {
    "look_at_window": (LOOK, frozenset()),
    "open_document": (HARMLESS, frozenset({"path"})),
    "bring_forward": (HARMLESS, frozenset()),
    "show_in_finder": (HARMLESS, frozenset({"path"})),
    "type_text": (CHANGE, frozenset({"window", "control", "text"})),
    "press": (CHANGE, frozenset({"window", "control"})),
}


class StepAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["look", "harmless", "change", "external", "destructive", "refused"]
    way: Literal["native", "accessibility", "none"]
    reason: str | None = Field(default=None, max_length=30)


class Answer(BaseModel):
    """What the Mac says. ``acted`` exists so that a claim to have acted is noticed."""

    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1]
    digest: str = Field(min_length=64, max_length=64)
    acted: Literal[False]
    steps: list[StepAnswer] = Field(min_length=1, max_length=MOST_STEPS)


def enabled() -> bool:
    return settings.desktop_mode.strip().lower() == "dry_run"


def check(raw: Any) -> tuple[list[dict[str, Any]], str]:
    """The steps in their one exact form, and the strictest kind among them. Raises ``Refused``."""
    if not isinstance(raw, list) or not raw:
        raise Refused("Give at least one step.")
    if len(raw) > MOST_STEPS:
        raise Refused(f"At most {MOST_STEPS} steps can be asked for together.")
    try:
        steps = [Step.model_validate(s) for s in raw]
    except ValidationError as e:
        where = sorted({f"step {i + 1}: {err['loc'][0] if err['loc'] else 'form'}" for i, s in enumerate(raw) for err in _errors(s)})
        raise Refused("These steps aren't valid (" + ", ".join(where) + ").") from e
    for s in steps:
        given = {k for k in ("path", "window", "control", "text") if getattr(s, k) is not None}
        if given != ACTIONS[s.action][1]:
            raise Refused(f"{s.action} takes exactly: {', '.join(sorted(ACTIONS[s.action][1])) or 'only the app'}.")
        for k in ("path", "window", "control"):
            value = getattr(s, k)
            if value is not None and (not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value)):
                raise Refused(f"{k} is empty or has control characters.")
        if s.path is not None and (not s.path.startswith("/") or ".." in s.path.split("/")):
            raise Refused("path has to be complete and without '..'.")
        if s.action == "show_in_finder" and s.app != "Finder":
            raise Refused("show_in_finder belongs to the Finder.")
    if len({s.app for s in steps}) > 1:
        raise Refused("All steps asked for together have to be in one app.")
    return [s.model_dump(exclude_none=True) for s in steps], max((ACTIONS[s.action][0] for s in steps), key=ORDER.index)


def _errors(step: Any) -> list:
    try:
        Step.model_validate(step)
    except ValidationError as e:
        return e.errors(include_input=False, include_url=False)
    return []


def fingerprint(user_id: str, request_id: str, steps: list[dict]) -> str:
    """Tells one request from another, also in its order, without being a way to guess its text."""
    said = json.dumps([VERSION, user_id, request_id, steps], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(hashlib.sha256(b"desktop\0" + settings.secret_key.encode()).digest(), said.encode(), hashlib.sha256).hexdigest()


_now = func.clock_timestamp


async def ask(user_id: str, agent_id: str, raw: Any) -> str:
    """Keep a request for the Mac to fetch. Returns its id."""
    from app.core.execution_profile import is_private

    if not enabled():
        raise Refused("Desktop requests are turned off.")
    if not is_private():
        raise Refused("Only a private agent can ask for something on the desktop.")
    steps, kind = check(raw)
    if kind != LOOK and action_policy.origin() == action_policy.AUTONOMOUS:
        raise Refused("Without somebody asking for it, only looking is possible.")
    async with store.session() as db:
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtext("desktop:" + user_id))))
        waiting = (await db.execute(select(func.count()).select_from(DesktopRequest).where(
            DesktopRequest.user_id == user_id, DesktopRequest.status.in_(("waiting", "taken")),
            DesktopRequest.expires_at > _now()))).scalar_one()
        if waiting >= MOST_OPEN:
            raise Refused("Too many desktop requests are waiting. Try again later.")
        row = DesktopRequest(
            user_id=user_id, agent_id=agent_id, app=steps[0]["app"], actions=",".join(s["action"] for s in steps), kind=kind,
            steps=len(steps), digest="", content=vault.encrypt_secret(json.dumps(steps, ensure_ascii=False)),
            expires_at=_now() + text(f"interval '{LASTS} seconds'"))
        db.add(row)
        await db.flush()
        row.digest = fingerprint(user_id, row.id, steps)
        await db.commit()
        return row.id


async def take(user_id: str) -> dict | None:
    """The oldest request, handed out once. A Mac that crashes with it doesn't get it again."""
    if not enabled():
        return None
    async with store.session() as db:
        row = (await db.execute(select(DesktopRequest).where(
            DesktopRequest.user_id == user_id, DesktopRequest.status == "waiting", DesktopRequest.expires_at > _now(),
        ).order_by(DesktopRequest.created_at).limit(1).with_for_update(skip_locked=True))).scalar_one_or_none()
        if row is None:
            return None
        steps = json.loads(vault.decrypt_secret(row.content))
        row.status = "taken"
        await db.commit()
        return {"version": VERSION, "id": row.id, "digest": row.digest, "mode": "dry_run", "kind": row.kind,
                "expires_at": int(row.expires_at.timestamp()), "steps": steps}


async def answered(user_id: str, request_id: str, answer: Answer) -> bool:
    """The Mac's answer. It can make a request stricter than Sutra thought, never looser."""
    async with store.session() as db:
        row = (await db.execute(select(DesktopRequest).where(
            DesktopRequest.id == request_id, DesktopRequest.user_id == user_id).with_for_update())).scalar_one_or_none()
        if row is None or row.status != "taken" or not hmac.compare_digest(row.digest, answer.digest) or row.steps != len(answer.steps):
            return False
        if (await db.execute(select(DesktopRequest.expires_at <= _now()).where(DesktopRequest.id == request_id))).scalar_one():
            return False
        own = [ACTIONS[s["action"]][0] for s in json.loads(vault.decrypt_secret(row.content))]
        found = [{"kind": max(a.kind, k, key=ORDER.index), "way": a.way, "reason": a.reason if a.reason in REASONS else None}
                 for a, k in zip(answer.steps, own, strict=True)]
        worst = max((s["kind"] for s in found), key=ORDER.index)
        if len(found) > 1 and worst in (EXTERNAL, DESTRUCTIVE):  # these are never part of a group
            worst = REFUSED
            found = [s | {"kind": REFUSED, "reason": s["reason"] or "group"} for s in found]
        row.kind, row.status = worst, "refused" if worst == REFUSED else "planned"
        ways = {s["way"] for s in found}
        row.way = ways.pop() if len(ways) == 1 else "several"
        row.reason = next((s["reason"] for s in found if s["reason"]), None)
        row.answer = vault.encrypt_secret(json.dumps(found))
        row.content, row.ended_at = None, _now()
        await db.commit()
        return True


async def wait(request_id: str) -> str:
    """What the agent is told: kinds and needs in Sutra's own words."""
    end = time.monotonic() + LASTS + 5
    while True:
        async with store.session() as db:
            row = await db.get(DesktopRequest, request_id)
            over = row is None or (row.status in ("waiting", "taken") and time.monotonic() > end)
        if over or row.status in ("expired", "stopped"):
            reason = "It was stopped." if row is not None and row.status == "stopped" else "The Mac didn't answer in time. Is the Powerdial app open, with desktop requests on?"
            return f"Dry run. Nothing was done. {reason}"
        if row.answer:
            break
        await asyncio.sleep(0.5)
    found, actions = json.loads(vault.decrypt_secret(row.answer)), row.actions.split(",")
    lines = [f"{i}. {a} in {row.app}: {s['kind']}. " + (f"Would need {NEEDS[s['kind']]}." if s["kind"] in NEEDS else "Also with an approval.") + (f" Reason: {REASONS[s['reason']]}." if s["reason"] else "")
             for i, (a, s) in enumerate(zip(actions, found, strict=True), 1)]
    return "Dry run. Nothing was done on the Mac, and it can't be done yet. What it would be:\n" + "\n".join(lines)


async def stop(user_id: str) -> int:
    """The emergency stop, when it reaches Sutra. On the Mac it has already worked without."""
    async with store.session() as db:
        done = await db.execute(update(DesktopRequest).where(
            DesktopRequest.user_id == user_id, DesktopRequest.status.in_(("waiting", "taken"))).values(
            status="stopped", reason="stopped", content=None, ended_at=_now()))
        await db.commit()
        return done.rowcount


async def recent(user_id: str) -> list[dict]:
    async with store.session() as db:
        rows = (await db.execute(select(DesktopRequest).where(
            DesktopRequest.user_id == user_id).order_by(DesktopRequest.created_at.desc()).limit(100))).scalars()
        return [{k: getattr(r, k) for k in ("id", "status", "app", "actions", "kind", "way", "reason", "steps", "created_at", "ended_at")} for r in rows]


async def forget_desktop() -> None:
    """Contents go when a request has ended, records after 90 days. Runs also when the mode is off."""
    async with store.session() as db:
        await db.execute(update(DesktopRequest).where(
            DesktopRequest.status.in_(("waiting", "taken")), DesktopRequest.expires_at <= _now()).values(status="expired", ended_at=_now()))
        await db.execute(update(DesktopRequest).where(
            DesktopRequest.status.not_in(("waiting", "taken")), DesktopRequest.ended_at < _now() - text("interval '10 minutes'"),
        ).values(content=None, answer=None))
        await db.execute(DesktopRequest.__table__.delete().where(DesktopRequest.created_at < _now() - text(f"interval '{KEEP_DAYS} days'")))
        await db.commit()
