"""Which agent answers when the person just types or speaks, for every client alike.

The model is the agent's own, so there is one place to change it.
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import local_models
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
    # "local" or "cloud": the agent last chosen there
    typed_where: Literal["local", "cloud"] | None = None
    voice_where: Literal["local", "cloud"] | None = None


async def _about(db: AsyncSession, agent_id: str | None) -> dict | None:
    agent = await db.get(Agent, agent_id) if agent_id else None
    if agent is None or agent.is_archived:
        return None
    provider, model = await first_choice(agent_manager.config_of(agent), agent.purpose_id, db)
    purpose = await db.get(LLMPurpose, agent.purpose_id) if agent.purpose_id else None
    return {"agent_id": agent.id, "name": agent.name, "running": agent_manager.is_running(agent.id),
            "private": agent_is_private(agent), "provider": provider, "model": model,
            "purpose": purpose.name if purpose else None}


async def _choices(db: AsyncSession, way: str) -> dict:
    """For typed messages or voice: the agent on this Mac and the one that may use the cloud."""
    other = "voice" if way == "typed" else "typed"
    out: dict[str, dict | None] = {"local": None, "cloud": None}
    for side in out:
        # The last choice, then whatever answers now here or there.
        for key in (f"{way}_{side}_agent", f"default_{way}_agent", f"{other}_{side}_agent", f"default_{other}_agent"):
            agent = await _about(db, sys_settings.get(key))
            if agent and agent["private"] == (side == "local"):
                out[side] = agent
                break
    return out


async def _defaults(db: AsyncSession) -> dict:
    return {
        "choices": {"typed": await _choices(db, "typed"), "voice": await _choices(db, "voice")},
        "version": 1,
        "typed": await _about(db, sys_settings.get("default_typed_agent")),
        "voice": await _about(db, sys_settings.get("default_voice_agent")),
        "voice_cloud_allowed": sys_settings.get("voice_cloud_allowed") is True,
    }


@router.get("/defaults")
async def get_defaults(db: AsyncSession = Depends(get_db)):
    return await _defaults(db)


class Soon(BaseModel):
    agent_id: str | None = None


@router.post("/soon")
async def soon(payload: Soon, db: AsyncSession = Depends(get_db)):
    """Somebody begins to speak. If the voice agent's model is on this Mac and not loaded, load it meanwhile."""
    agent = await _about(db, payload.agent_id or sys_settings.get("default_voice_agent"))
    return {"starting": bool(agent and agent["private"]) and await local_models.start_early(agent["provider"])}


@router.put("/defaults")
async def set_defaults(payload: Defaults, db: AsyncSession = Depends(get_db), caller: Caller = Depends(get_caller)):
    """Change what is given. A cloud agent can be the voice agent only once that is allowed."""
    if caller.via != "session":
        raise HTTPException(403, "Sign in to Sutra to change this; an API key can't.")
    given = payload.model_dump(exclude_unset=True)
    for way in ("typed", "voice"):
        if where := given.pop(f"{way}_where", None):
            agent = (await _choices(db, way))[where]
            if agent is None:
                raise HTTPException(404, "Choose an agent " + ("that is private to this Mac" if where == "local" else "that may use the cloud") + " first.")
            given[f"{way}_agent_id"] = agent["agent_id"]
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
    update = {names[k]: v for k, v in given.items()}
    for way in ("typed", "voice"):
        # The one that is leaving as well, so that switching back finds it.
        for id_ in (sys_settings.get(f"default_{way}_agent"), given.get(f"{way}_agent_id")) if f"{way}_agent_id" in given else ():
            if agent := await _about(db, id_):
                update[f"{way}_{'local' if agent['private'] else 'cloud'}_agent"] = agent["agent_id"]
    await sys_settings.update(db, update)
    return await _defaults(db)
