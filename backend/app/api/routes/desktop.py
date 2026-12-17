"""Desktop requests for Powerdial's Mac app (app/core/desktop.py)."""

from fastapi import APIRouter, Depends, HTTPException, Response

from app.core import desktop
from app.core.security import get_current_user


def _enabled() -> None:
    if not desktop.enabled():
        raise HTTPException(404, "Desktop requests are turned off (DESKTOP_MODE).")


router = APIRouter(prefix="/desktop", tags=["desktop"], dependencies=[Depends(_enabled)])


@router.post("/take")
async def take(user=Depends(get_current_user)):
    """The next request, once. 204 if there is none."""
    return await desktop.take(user.id) or Response(status_code=204)


@router.post("/{request_id}/answer", status_code=204)
async def answer(request_id: str, payload: desktop.Answer, user=Depends(get_current_user)):
    if not await desktop.answered(user.id, request_id, payload):
        raise HTTPException(409, "This request is over, or it isn't the one that was shown.")


@router.post("/stop")
async def stop(user=Depends(get_current_user)):
    return {"stopped": await desktop.stop(user.id)}


@router.get("/key")
async def key(user=Depends(get_current_user)):
    """The Mac recognises Sutra by this. A person compares the code on both screens."""
    if not desktop.acts():
        raise HTTPException(404, "Doing something on the desktop is turned off (DESKTOP_MODE).")
    return desktop.public_key()


@router.get("/usage")
async def usage(user=Depends(get_current_user)):
    """How often it was tried out and how often something was really done, counted apart."""
    return await desktop.usage(user.id)


@router.get("/")
async def recent(user=Depends(get_current_user)):
    """The last hundred, without what they were about."""
    return await desktop.recent(user.id)
