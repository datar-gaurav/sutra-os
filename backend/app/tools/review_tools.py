"""Tools for reviews of commits (app/core/reviews.py)."""

import json

from langchain_core.tools import tool

REVIEW_TOOL_IDS = {"start_review", "read_review"}


def create_review_tools():
    @tool
    async def start_review(repo: str, sha: str) -> str:
        """Run the tests of one commit in a sealed copy. Returns at once; use read_review for the report.

        Args:
            repo: Exact name of the repository, as read_review lists it.
            sha: Full number of the commit (40 characters), as read_review lists it.
        """
        from app.core import automations, reviews
        from app.core.turn_run import NotStarted

        user = automations.acting_for.get()
        if user is None:
            raise NotStarted("A review can only be started from a durable run or an automation.")
        try:
            review = await reviews.start(user, repo, sha)
        except reviews.ReviewError as e:
            raise NotStarted(str(e)) from e
        return json.dumps({"started": review.id, "repo": repo, "sha": sha})

    @tool
    async def read_review(repo: str = "") -> str:
        """Read the report of the latest review, and list what can be reviewed with its current commit.

        Args:
            repo: Only reviews of this repository. Empty for all.
        """
        from sqlalchemy import select

        from app.config import settings
        from app.core import automations, reviews
        from app.core.execution_profile import is_private
        from app.core.runs import store
        from app.models.review import Review
        from app.models.user import User

        if not settings.review_enabled:
            return "Reviews are turned off."
        if not is_private():
            return "Only a private agent can read reviews, because they quote the code."
        user = automations.acting_for.get()
        async with store.session() as db:
            if not user or not reviews.may_review(await db.get(User, user)):
                return "Reviews can only be read in a durable run or an automation of the owner or an admin."
            query = select(Review).where(Review.report.is_not(None), Review.user_id == user)
            if repo:
                query = query.where(Review.repo == repo)
            latest = (await db.execute(query.order_by(Review.created_at.desc()).limit(1))).scalar_one_or_none()
        return json.dumps({
            "latest": {"repo": latest.repo, "sha": latest.sha, "at": latest.created_at.isoformat(),
                       "report": reviews.opened(latest.report)} if latest else None,
            "repositories": reviews.repositories() or "The review worker isn't running."})

    return [start_review, read_review]
