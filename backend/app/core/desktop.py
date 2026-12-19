"""Requests to Mac apps: what something would be (dry run, S8.1), and a few things that can be done (S8.2).

  agent     calls ``desktop_dry_run`` with up to five steps from ACTIONS, all in one app
  Sutra     checks them against its own rules and keeps them for a minute
  Mac app   fetches them through Powerdial's companion, looks at the real target, and answers
            with a kind for each step. It decides for itself; this file is only the first check.
  agent     is told kind, way and what it would need. Never what the Mac saw: names, paths and
            window titles stay on the Mac, so nothing from the screen reaches a model.

Acting (``DESKTOP_MODE=on``) is only for NATIVE: open a document, bring an app forward, show a file.

  approval  ``desktop_act`` always needs Touch ID, in every gate mode. The finger signs the digest of
            exactly these steps (action_approvals.signed_text), and the signature is kept.
  request   Sutra signs the whole message with its own key, which the Mac knows from its settings.
            It holds the approved text and the finger's signature, so the Mac checks by itself that
            a person approved these steps. One approval serves one request, here and on the Mac.
  outcome   A request that the Mac never took hasn't happened. One that it took and didn't answer
            is an unknown outcome, and isn't repeated.

Only a private agent with the capability ``mac_apps`` can ask. ``DESKTOP_MODE`` is off, dry_run or on;
anything else counts as off.
"""

from __future__ import annotations

import asyncio
import base64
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


NATIVE = frozenset({"open_document", "bring_forward", "show_in_finder"})  # what can be done at all
ANSWER_TIME = 30  # after the deadline, for one that the Mac has begun


class StepAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["look", "harmless", "change", "external", "destructive", "refused"]
    way: Literal["native", "accessibility", "none"]
    reason: str | None = Field(default=None, max_length=30)
    outcome: Literal["done", "not_done", "unknown"] | None = None  # only after acting


class Answer(BaseModel):
    """What the Mac says. ``acted``: it began to do something. After a dry run that is refused."""

    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1]
    digest: str = Field(min_length=64, max_length=64)
    acted: bool
    steps: list[StepAnswer] = Field(min_length=1, max_length=MOST_STEPS)


REAL_REQUESTS, REAL_DAYS = 20, 14  # before S8.3 can be proposed


def voice_guidance(home: str | None) -> str:
    """What a spoken request about the Mac is told. Its tools are only these two, and the person has finished speaking.

    Speech approves nothing: ``desktop_act`` waits for Touch ID on the Mac, whatever is said aloud.
    """
    where = f" The user's home folder is {home}." if home else " The user's home folder isn't known, so ask for a complete path."
    return (
        "This spoken request may be about something on the user's Mac. You have desktop_dry_run (asks the Mac what would "
        "happen; nothing is done) and desktop_act (opens a document in Preview; the user approves exactly those steps with "
        "Touch ID on the Mac, and saying yes aloud approves nothing)." + where + " Rules: name the file by its complete path, "
        "only from what the user said, such as a folder and a file name. If the user says 'this', 'the selected photo' or "
        "anything else that doesn't name one file, or two files could be meant, do not guess and do not call a tool: ask "
        "which file, by name and folder, in one short sentence. Call desktop_dry_run first; only if it says the step can be "
        "done, call desktop_act with the same step. After desktop_act is asked, say in one sentence that the user has to "
        "approve on the Mac with Touch ID. Say something was opened only if the tool answered that it was done. "
        "Only Preview, opening a PDF or an image, is possible. Keep answers short, for speaking.")


def enabled() -> bool:
    return settings.desktop_mode.strip().lower() in ("dry_run", "on")


def acts() -> bool:
    return settings.desktop_mode.strip().lower() == "on"


# ── Sutra's signature ────────────────────────────────────────────────────────


def _key():
    """Made from SECRET_KEY, so there is nothing more to keep. With another SECRET_KEY the Mac has to be told anew."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return Ed25519PrivateKey.from_private_bytes(HKDF(
        hashes.SHA256(), 32, salt=None, info=b"sutra-desktop-requests-v1").derive(settings.secret_key.encode()))


def public_key() -> dict[str, str]:
    """``code``: eight characters that a person compares with those on the Mac."""
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    raw = _key().public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return {"public_key": base64.b64encode(raw).decode(), "code": hashlib.sha256(raw).hexdigest()[:8].upper()}


def _signed(message: dict) -> dict:
    """The text that was signed is sent as it is, so there is only one way to read it."""
    said = json.dumps(message, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    signature = _key().sign(b"sutra-desktop-v2\n" + said.encode("utf-8"))
    return {"version": 2, "mode": "act", "signed": said, "signature": base64.b64encode(signature).decode()}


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


async def act(user_id: str, agent_id: str, raw: Any, call: tuple[str, str]) -> str:
    """Like ``ask``, for steps that are to be done. ``call``: the run and the call whose approval was just used."""
    from app.models.action_approval import ActionApproval
    from app.models.agent_run import AgentRun

    if not acts():
        raise Refused("Doing something on the desktop is turned off.")
    steps, _ = check(raw)
    if steps != raw:
        raise Refused("Leave out fields that are empty.")  # the Mac compares with what was approved
    if not {s["action"] for s in steps} <= NATIVE:
        raise Refused("Only opening a document, bringing an app forward and showing a file can be done. The rest isn't built.")
    if action_policy.turn_origin() == action_policy.AUTONOMOUS:
        raise Refused("Without somebody asking for it, nothing is done on the desktop.")
    async with store.session() as db:
        approval = (await db.execute(select(ActionApproval).where(
            ActionApproval.run_id == call[0], ActionApproval.call_key == call[1], ActionApproval.status == "used"))).scalar_one_or_none()
        run = await db.get(AgentRun, call[0])
    if approval is None or run is None or run.user_id != user_id or approval.tool != "desktop_act" or not approval.signature or approval.hidden:
        raise Refused("This wasn't approved with Touch ID.")
    said = action_policy.approved_text(
        action_policy.describe("desktop_act", {"steps": raw}), user_id=user_id, agent_id=approval.agent_id, run_id=run.id)
    if hashlib.sha256(said.encode("utf-8", "surrogatepass")).hexdigest() != approval.digest:
        raise Refused("These aren't the steps that were approved.")
    return await ask(user_id, agent_id, steps, {
        "id": approval.id, "digest": approval.digest, "text": said, "expires_at": int(approval.expires_at.timestamp()),
        "signature": approval.signature})


async def ask(user_id: str, agent_id: str, raw: Any, approval: dict | None = None) -> str:
    """Keep a request for the Mac to fetch. Returns its id."""
    from app.core.execution_profile import is_private

    if not enabled():
        raise Refused("Desktop requests are turned off.")
    if not is_private():
        raise Refused("Only a private agent can ask for something on the desktop.")
    steps, kind = check(raw)
    if kind != LOOK and action_policy.turn_origin() == action_policy.AUTONOMOUS:
        raise Refused("Without somebody asking for it, only looking is possible.")
    async with store.session() as db:
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtext("desktop:" + user_id))))
        waiting = (await db.execute(select(func.count()).select_from(DesktopRequest).where(
            DesktopRequest.user_id == user_id, DesktopRequest.status.in_(("waiting", "taken")),
            DesktopRequest.expires_at > _now()))).scalar_one()
        if waiting >= MOST_OPEN:
            raise Refused("Too many desktop requests are waiting. Try again later.")
        if approval and (await db.execute(select(DesktopRequest.id).where(DesktopRequest.approval_id == approval["id"]))).first():
            raise Refused("This approval was already used.")
        row = DesktopRequest(
            mode="act" if approval else "dry_run", approval_id=approval and approval["id"], user_id=user_id, agent_id=agent_id, app=steps[0]["app"], actions=",".join(s["action"] for s in steps), kind=kind,
            steps=len(steps), digest="", content=vault.encrypt_secret(json.dumps({"steps": steps, "approval": approval}, ensure_ascii=False)),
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
        kept = json.loads(vault.decrypt_secret(row.content))
        steps = kept["steps"]
        row.status = "taken"
        await db.commit()
        if row.mode == "act":
            if not acts():
                return None  # turned off in between
            return _signed({"id": row.id, "digest": row.digest, "mode": "act", "expires_at": int(row.expires_at.timestamp()),
                            "steps": steps, "profile": "private_local", "approval": kept["approval"]})
        return {"version": VERSION, "id": row.id, "digest": row.digest, "mode": "dry_run", "kind": row.kind,
                "expires_at": int(row.expires_at.timestamp()), "steps": steps}


async def answered(user_id: str, request_id: str, answer: Answer) -> bool:
    """The Mac's answer. It can make a request stricter than Sutra thought, never looser."""
    async with store.session() as db:
        row = (await db.execute(select(DesktopRequest).where(
            DesktopRequest.id == request_id, DesktopRequest.user_id == user_id).with_for_update())).scalar_one_or_none()
        if row is None or row.status != "taken" or not hmac.compare_digest(row.digest, answer.digest) or row.steps != len(answer.steps):
            return False
        if row.mode == "act":
            return await _did(db, row, answer)
        if answer.acted or any(s.outcome for s in answer.steps):  # a dry run can't have done anything
            return False
        if (await db.execute(select(DesktopRequest.expires_at <= _now()).where(DesktopRequest.id == request_id))).scalar_one():
            return False
        own = [ACTIONS[s["action"]][0] for s in json.loads(vault.decrypt_secret(row.content))["steps"]]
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


async def _did(db: Any, row: DesktopRequest, answer: Answer) -> bool:
    """After acting. Also late: that something was done is always better to know."""
    outcomes = [s.outcome or "not_done" for s in answer.steps]
    if not answer.acted and "done" in outcomes:
        return False
    row.status = "unknown" if "unknown" in outcomes else "done" if set(outcomes) == {"done"} else "refused"
    row.reason = next((s.reason for s in answer.steps if s.reason in REASONS), None)
    row.way = "native" if answer.acted else "none"
    row.answer = vault.encrypt_secret(json.dumps([{"outcome": o, "reason": s.reason if s.reason in REASONS else None}
                                                  for o, s in zip(outcomes, answer.steps, strict=True)]))
    row.content, row.ended_at = None, _now()
    await db.commit()
    return True


class Unknown(RuntimeError):
    """The Mac began and nobody knows how it ended. The run stops, and a person says what happened."""


async def done(request_id: str) -> str:
    """Wait until the steps are done. ``Refused``: certainly nothing happened."""
    while True:
        async with store.session() as db:
            row = (await db.execute(select(DesktopRequest).where(DesktopRequest.id == request_id).with_for_update())).scalar_one_or_none()
            if row is None:
                raise Unknown("The request is gone.")
            over, long_over = (await db.execute(select(
                DesktopRequest.expires_at <= _now(), DesktopRequest.expires_at <= _now() - text(f"interval '{ANSWER_TIME} seconds'"),
            ).where(DesktopRequest.id == request_id))).one()
            if row.status == "waiting" and over:
                row.status, row.content, row.ended_at = "expired", None, _now()
            elif row.status == "taken" and long_over:
                row.status, row.content, row.ended_at = "unknown", None, _now()
            status, answer, began, actions, app = row.status, row.answer, row.way != "none", row.actions.split(","), row.app
            await db.commit()
        if status == "expired":
            raise Refused("The Mac didn't take the request in time. Is the Powerdial app open, with this switched on?")
        if status == "stopped":
            raise Refused("It was stopped on the Mac before it began.")
        if status == "unknown":
            raise Unknown("The Mac began and the outcome isn't known.")
        if answer:
            break
        await asyncio.sleep(0.5)
    found = json.loads(vault.decrypt_secret(answer))
    if not began:
        why = next((REASONS[s["reason"]] for s in found if s["reason"]), "the Mac refused it")
        raise Refused(f"The Mac did nothing: {why}. A new attempt needs a new approval.")
    lines = [f"{i}. {a} in {app}: {'done' if s['outcome'] == 'done' else 'not done'}." + (f" Reason: {REASONS[s['reason']]}." if s["reason"] else "")
             for i, (a, s) in enumerate(zip(actions, found, strict=True), 1)]
    return "On the Mac:\n" + "\n".join(lines)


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
    return "Dry run. Nothing was done on the Mac. What it would be:\n" + "\n".join(lines)


async def stop(user_id: str) -> int:
    """The emergency stop, when it reaches Sutra. On the Mac it has already worked without."""
    async with store.session() as db:
        # What the Mac has begun to do isn't known to be undone. Its answer, or the time, says how it ended.
        done = await db.execute(update(DesktopRequest).where(
            DesktopRequest.user_id == user_id,
            (DesktopRequest.status == "waiting") | ((DesktopRequest.status == "taken") & (DesktopRequest.mode == "dry_run"))).values(
            status="stopped", reason="stopped", content=None, ended_at=_now()))
        await db.commit()
        return done.rowcount


async def recent(user_id: str) -> list[dict]:
    async with store.session() as db:
        rows = (await db.execute(select(DesktopRequest).where(
            DesktopRequest.user_id == user_id).order_by(DesktopRequest.created_at.desc()).limit(100))).scalars()
        return [{k: getattr(r, k) for k in ("id", "mode", "status", "app", "actions", "kind", "way", "reason", "steps", "created_at", "ended_at")} for r in rows]


async def usage(user_id: str) -> dict:
    """Dry runs and real use apart. Only what was really done counts for the next stage, S8.3:
    20 requests over at least two weeks. A dry run says nothing about safety."""
    out = {}
    async with store.session() as db:
        for mode in ("dry_run", "act"):
            mine = (DesktopRequest.user_id == user_id, DesktopRequest.mode == mode)
            ended = dict((await db.execute(select(DesktopRequest.status, func.count()).where(*mine).group_by(DesktopRequest.status))).all())
            counted = (*mine, DesktopRequest.status == ("planned" if mode == "dry_run" else "done"))
            first, days, since = (await db.execute(select(
                func.min(DesktopRequest.created_at), func.count(func.distinct(func.date(DesktopRequest.created_at))),
                func.extract("epoch", func.now() - func.min(DesktopRequest.created_at))).where(*counted))).one()
            out[mode] = {"requests": sum(ended.values()), "ended": ended, "counted": ended.get("planned" if mode == "dry_run" else "done", 0),
                         "first": first, "days_used": days, "days_since_first": int((since or 0) // 86400)}
    act = out["act"]
    out["real_use_still_needed"] = {"requests": max(0, REAL_REQUESTS - act["counted"]), "days": max(0, REAL_DAYS - act["days_since_first"])}
    return out


async def forget_desktop() -> None:
    """Contents go when a request has ended, records after 90 days. Runs also when the mode is off."""
    async with store.session() as db:
        await db.execute(update(DesktopRequest).where(
            (DesktopRequest.status == "waiting") | ((DesktopRequest.status == "taken") & (DesktopRequest.mode == "dry_run")),
            DesktopRequest.expires_at <= _now()).values(status="expired", ended_at=_now()))
        await db.execute(update(DesktopRequest).where(
            DesktopRequest.status == "taken", DesktopRequest.expires_at <= _now() - text("interval '5 minutes'")).values(status="unknown", ended_at=_now()))
        await db.execute(update(DesktopRequest).where(
            DesktopRequest.status.not_in(("waiting", "taken")), DesktopRequest.ended_at < _now() - text("interval '10 minutes'"),
        ).values(content=None, answer=None))
        await db.execute(DesktopRequest.__table__.delete().where(DesktopRequest.created_at < _now() - text(f"interval '{KEEP_DAYS} days'")))
        await db.commit()
