"""A read-only list of what is going on, for an inbox in another app (app/core/activity.py)."""

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import activity
from app.core.security import get_current_user, require_session
from app.db.session import get_db


def _enabled() -> None:
    if not settings.activity_api_enabled:
        raise HTTPException(404, "The activity list is turned off (ACTIVITY_API_ENABLED).")


router = APIRouter(prefix="/activity", tags=["activity"], dependencies=[Depends(_enabled)])


@router.get("/")
async def list_activity(
    response: Response, if_none_match: str | None = Header(default=None),
    user=Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Everything open, and what ended in the last 30 days. Send the ETag back to get 304 while nothing has changed."""
    found = await activity.items(db, user.id)
    tag = f'"{activity.VERSION}-{activity.digest(found)}"'
    if if_none_match == tag:
        return Response(status_code=304, headers={"ETag": tag})
    response.headers["ETag"] = tag
    return {"version": activity.VERSION, "items": found}


@router.get("/links")
async def list_links(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return [i["id"].partition(":")[2] for i in await activity.items(db, user.id) if i["kind"] == "conversation"]


@router.put("/links/{conversation_id}", status_code=204)
async def link(conversation_id: str, user=Depends(require_session), db: AsyncSession = Depends(get_db)):
    """Show this conversation in the inbox. Only a person on a signed-in page can choose that."""
    if not await activity.link(db, user.id, conversation_id):
        raise HTTPException(404, "Conversation not found")
    await db.commit()


@router.delete("/links/{conversation_id}", status_code=204)
async def unlink(conversation_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await activity.unlink(db, user.id, conversation_id)
    await db.commit()


@router.get("/{item_id}")
async def detail(item_id: str, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    found = await activity.detail(db, user, item_id)
    if found is None:
        raise HTTPException(404, "Not found")
    return found
