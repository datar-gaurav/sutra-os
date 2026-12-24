"""Which model answered a turn, said openly.

A turn never moves to another model unnoticed. Every turn names the model that answers
it, and if that isn't the agent's first choice, also which one it stands in for and why.
``model_fallback`` in Settings decides whether moving is allowed at all. An agent on the
private_local profile only ever uses models on this machine.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.execution_profile import is_private, model_is_local

FAILED = "it didn't answer"
FULL = "its limit is reached"
GONE = "its provider doesn't offer it"
KEY = "its provider doesn't accept the key"
NOT_LOCAL = "it isn't on this machine"

Model = tuple[str, str]


def may_switch() -> bool:
    """A test measures one model: it never moves to another (app/core/evaluation.py)."""
    from app.core import evaluation
    from app.core.system_settings import sys_settings

    return evaluation.current() is None and sys_settings.get("model_fallback") != "off"


async def first_choice(info: dict[str, Any], purpose_id: str | None, db: AsyncSession | None) -> Model:
    """The model this turn is meant to use. Without a session, as when another agent asks, one is opened."""
    if purpose_id and db is None:
        from app.db.session import async_session_factory

        async with async_session_factory() as own:
            return await first_choice(info, purpose_id, own)
    if purpose_id:
        from app.models.llm_purpose import LLMPurpose

        purpose = await db.get(LLMPurpose, purpose_id)
        if purpose and (slots := purpose.get_slots()):
            return slots[0]["provider"], slots[0]["model"]
    return info.get("llm_provider", ""), info.get("llm_model", "")


def alternatives(info: dict[str, Any], failed: Collection[Model] | None = None) -> list[Model]:
    """The models an agent without a purpose may move to, in order."""
    if is_private() or not may_switch():
        return []
    pairs = [(info.get("secondary_provider"), info.get("secondary_model")),
             (info.get("fallback_provider"), info.get("fallback_model"))]
    return [p for p in pairs if all(p) and p not in (failed or set())]


def why(error: BaseException) -> str:
    """Why a model gave up, in our own words. The provider's text may hold anything, so it isn't passed on."""
    status = getattr(error, "status_code", None) or getattr(error, "code", None)
    return {404: GONE, 410: GONE, 401: KEY, 403: KEY, 429: FULL}.get(status, FAILED) if isinstance(status, int) else FAILED


def describe(used: Model, wanted: Model, failed: dict[Model, str]) -> dict[str, Any]:
    """The ``model`` event of a turn."""
    event: dict[str, Any] = {"type": "model", "provider": used[0], "model": used[1], "local": model_is_local(*used)}
    if used != wanted:
        event["instead_of"] = {"provider": wanted[0], "model": wanted[1]}
        event["reason"] = (failed[wanted] if wanted in failed else
                           NOT_LOCAL if is_private() and not model_is_local(*wanted) else FULL)
    return event


def switch_note(event: dict[str, Any] | None) -> str:
    """One sentence for a reply that another model gave, or nothing."""
    if not event or not event.get("instead_of"):
        return ""
    return f"[Answered by {event['model']} instead of {event['instead_of']['model']}: {event['reason']}.]"


def about_reply(steps: list | None, used: dict[str, Any] | None) -> dict[str, Any] | None:
    """What a saved reply keeps besides its text: the tools it used and the model that wrote it."""
    from app.core.redact import redact

    about: dict[str, Any] = {"steps": redact(steps)} if steps else {}
    if used:
        about["model"] = {k: v for k, v in used.items() if k != "type"}
    return about or None
