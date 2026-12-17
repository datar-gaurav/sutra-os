"""Async SQLAlchemy session management."""

import time
from collections.abc import AsyncGenerator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings

engine = create_async_engine(
    settings.database_url,
    echo=settings.sql_echo,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
)

# Connection use since start: high-water mark and how long connections are held.
_pool_stats = {"checkouts": 0, "peak_in_use": 0, "longest_held_ms": 0}


@event.listens_for(engine.sync_engine, "checkout")
def _on_checkout(_conn, record, _proxy):
    record.info["checked_out_at"] = time.monotonic()
    _pool_stats["checkouts"] += 1
    _pool_stats["peak_in_use"] = max(_pool_stats["peak_in_use"], engine.pool.checkedout())


@event.listens_for(engine.sync_engine, "checkin")
def _on_checkin(_conn, record):
    started = record.info.pop("checked_out_at", None)
    if started is not None:
        held = int((time.monotonic() - started) * 1000)
        _pool_stats["longest_held_ms"] = max(_pool_stats["longest_held_ms"], held)


def pool_status() -> dict[str, int]:
    return {"in_use": engine.pool.checkedout(), "size": engine.pool.size(), **_pool_stats}


async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


import app.db.privacy  # noqa: E402, F401 — registers the rules for what private agents wrote


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an async database session."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
