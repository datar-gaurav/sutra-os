"""API keys: bcrypt once per key, and every reason to refuse one still counts at once.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_api_key_check_db.py
"""

from datetime import datetime, timedelta, timezone

import bcrypt
import pytest
from fastapi import HTTPException
from sqlalchemy import delete, update

from app.core import security
from app.models.api_key import ApiKey
from app.models.user import User
from tests import runs_support as rs
from tests.test_runs_db import env  # noqa: F401  (a fixture)

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")
KEY = "sk-sutra_abcdefg-the-rest-of-the-key"


def hashed(key):
    return bcrypt.hashpw(key.encode(), bcrypt.gensalt(4)).decode()


@pytest.fixture
async def key(env, monkeypatch):  # noqa: F811
    security._matched.clear()
    checks, real = [], bcrypt.checkpw
    monkeypatch.setattr(security.bcrypt, "checkpw", lambda a, b: checks.append(1) or real(a, b))
    async with env.db() as db:
        await db.execute(delete(ApiKey))
        db.add(ApiKey(user_id=rs.USER, name="k", key_hash=hashed(KEY), key_prefix=KEY[:16]))
        await db.commit()

    async def use(token=KEY):
        async with env.db() as db:
            return (await security._authenticate_api_key(token, db))[0].id

    async def change(model, **values):
        async with env.db() as db:
            await db.execute(update(model).values(**values))
            await db.commit()

    use.checks, use.change = checks, change
    return use


async def test_the_slow_check_is_made_once(key):
    assert [await key() for _ in range(5)] == [rs.USER] * 5 and len(key.checks) == 1


async def test_a_wrong_key_with_the_same_beginning_is_refused_every_time(key):
    await key()
    for _ in range(2):
        with pytest.raises(HTTPException, match="Invalid"):
            await key(KEY + "x")
    assert len(key.checks) == 3


@pytest.mark.parametrize("model, values", [
    (ApiKey, {"is_active": False}), (ApiKey, {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}),
    (ApiKey, {"key_hash": hashed("sk-sutra_abcdefg-another-key")}), (User, {"is_active": False})])
async def test_a_known_key_stops_working_at_once(key, model, values):
    await key()
    await key.change(model, **values)
    with pytest.raises(HTTPException) as e:
        await key()
    assert e.value.status_code == 401
