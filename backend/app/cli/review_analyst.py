"""Set up the agent that explains failed reviews: private, without tools, memory or network.

    python -m app.cli.review_analyst ollama qwen3:4b-instruct-2507-q4_K_M

Run it again to change the model, or to undo what was changed in the agent since. It prints the line
for REVIEW_AGENT_ID. Reviews stay off until REVIEW_ENABLED is set.
"""

import asyncio
import sys


async def main(provider: str, model: str) -> None:
    import app.models  # noqa: F401
    from app.core.reviews import set_up_analyst
    from app.db.session import async_session_factory

    async with async_session_factory() as db:
        agent = await set_up_analyst(db, provider, model)
        await db.commit()
        print(f"REVIEW_AGENT_ID={agent.id}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    asyncio.run(main(*sys.argv[1:]))
