"""Which agent answers when the person just types or speaks, for every client alike.

The model is the agent's own, so there is one place to change it.
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_manager import agent_manager
from app.core.execution_profile import agent_is_private
from app.core.model_choice import first_choice
from app.core.security import Caller, get_caller
from app.core.system_settings import sys_settings
from app.db.session import get_db
from app.models.agent import Agent
from app.models.llm_purpose import LLMPurpose

router = APIRouter(prefix="/assistant", tags=["assistant"])


class Defaults(BaseModel):
    typed_agent_id: str | None = None
    voice_agent_id: str | None = None
    voice_cloud_allowed: bool | None = None


async def _about(db: AsyncSession, agent_id: str | None) -> dict | None:
    agent = await db.get(Agent, agent_id) if agent_id else None
    if agent is None or agent.is_archived:
        return None
    provider, model = await first_choice(agent_manager.config_of(agent), agent.purpose_id, db)
    purpose = await db.get(LLMPurpose, agent.purpose_id) if agent.purpose_id else None
    return {"agent_id": agent.id, "name": agent.name, "running": agent_manager.is_running(agent.id),
            "private": agent_is_private(agent), "provider": provider, "model": model,
            "purpose": purpose.name if purpose else None}


async def _defaults(db: AsyncSession) -> dict:
    return {
        "version": 1,
        "typed": await _about(db, sys_settings.get("default_typed_agent")),
        "voice": await _about(db, sys_settings.get("default_voice_agent")),
        "voice_cloud_allowed": sys_settings.get("voice_cloud_allowed") is True,
    }


@router.get("/defaults")
async def get_defaults(db: AsyncSession = Depends(get_db)):
    return await _defaults(db)


@router.put("/defaults")
async def set_defaults(payload: Defaults, db: AsyncSession = Depends(get_db), caller: Caller = Depends(get_caller)):
    """Change what is given. A cloud agent can be the voice agent only once that is allowed."""
    if caller.via != "session":
        raise HTTPException(403, "Sign in to Sutra to change this; an API key can't.")
    given = payload.model_dump(exclude_unset=True)
    cloud = given.get("voice_cloud_allowed", sys_settings.get("voice_cloud_allowed")) is True
    for field in ("typed_agent_id", "voice_agent_id"):
        if given.get(field) and await _about(db, given[field]) is None:
            raise HTTPException(404, "Agent not found")
    voice = await _about(db, given.get("voice_agent_id") or sys_settings.get("default_voice_agent"))
    if voice and not voice["private"] and not cloud:
        raise HTTPException(422, f"{voice['name']} may use a cloud model. Allow cloud models for voice first, "
                                 "or choose an agent that is private to this Mac.")
    names: dict[str, Literal["default_typed_agent", "default_voice_agent", "voice_cloud_allowed"]] = {
        "typed_agent_id": "default_typed_agent", "voice_agent_id": "default_voice_agent",
        "voice_cloud_allowed": "voice_cloud_allowed"}
    await sys_settings.update(db, {names[k]: v for k, v in given.items()})
    return await _defaults(db)
