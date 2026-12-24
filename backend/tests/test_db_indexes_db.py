"""One table that doesn't exist mustn't keep the other indexes from being created."""

import pytest
from sqlalchemy import text

from app.core import db_indexes
from tests import runs_support as rs
from tests.test_runs_db import env  # noqa: F401

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")


async def test_the_others_are_created(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(db_indexes, "INDEXES", [
        "CREATE INDEX IF NOT EXISTS idx_test_gone ON there_is_no_such_table (id)",
        "CREATE INDEX IF NOT EXISTS idx_test_there ON agents (name)"])
    async with env.db() as db:
        assert await db_indexes.ensure_indexes(db) == 1
        assert (await db.execute(text("SELECT count(*) FROM pg_indexes WHERE indexname = 'idx_test_there'"))).scalar() == 1
        await db.execute(text("DROP INDEX idx_test_there"))
        await db.commit()
