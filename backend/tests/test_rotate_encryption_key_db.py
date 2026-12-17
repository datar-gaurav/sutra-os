"""Changing ENCRYPTION_KEY: all or nothing, in every kind of column.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_rotate_encryption_key_db.py
"""

import json

import asyncpg
import pytest
from cryptography.fernet import Fernet

from app.cli import rotate_encryption_key as tool
from tests import runs_support as rs

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")
OLD, NEW = Fernet(Fernet.generate_key()), Fernet(Fernet.generate_key())
SECRET = "pass \"wörd\" \\ gAAAAAshort"


def url():
    return rs.URL.replace("+asyncpg", "").rsplit("/", 1)[0] + "/sutra_rotate_test"


@pytest.fixture
async def db():
    """A database of its own, because the tool looks at everything in it."""
    admin = await asyncpg.connect(rs.URL.replace("+asyncpg", ""))
    await admin.execute("DROP DATABASE IF EXISTS sutra_rotate_test WITH (FORCE)")
    await admin.execute("CREATE DATABASE sutra_rotate_test")
    c = await asyncpg.connect(url())
    await c.execute('CREATE TABLE "Odd ""name" (id int, t text, v varchar(400), j json, b jsonb, raw bytea)')
    sealed = OLD.encrypt(SECRET.encode())
    for i in range(3):
        await c.execute('INSERT INTO "Odd ""name" VALUES ($1, $2::text, $2::text, $3::text::json, $3::text::jsonb, $4)', i, sealed.decode(),
                        json.dumps({"a": [{"sealed": sealed.decode()}, "plain"]}), sealed)
    await c.execute('INSERT INTO "Odd ""name" VALUES (9, $1, NULL, NULL, NULL, $2)', "not encrypted", b"\x00\xff")
    yield c
    await c.close()
    await admin.execute("DROP DATABASE sutra_rotate_test WITH (FORCE)")
    await admin.close()


async def contents(db):
    return [tuple(r) for r in await db.fetch('SELECT * FROM "Odd ""name" ORDER BY id')]


async def test_every_kind_of_column_gets_the_new_key(db):
    assert sum((await tool.rotate(db, OLD, NEW)).values()) == 15
    for i, t, v, j, b, raw in (await contents(db))[:3]:
        for token in (t, v, json.loads(j)["a"][0]["sealed"], json.loads(b)["a"][0]["sealed"], raw):
            assert NEW.decrypt(token).decode() == SECRET
    assert (await contents(db))[3] == (9, "not encrypted", None, None, None, b"\x00\xff")
    await tool.rotate(db, NEW, OLD)  # and back
    assert OLD.decrypt((await contents(db))[0][1]).decode() == SECRET


async def test_one_unreadable_value_stops_everything_unless_it_is_to_be_kept(db):
    strange = Fernet(Fernet.generate_key()).encrypt(b"x" * 40).decode()
    await db.execute('UPDATE "Odd ""name" SET t = $1 WHERE id = 1', strange)
    before = await contents(db)
    with pytest.raises(tool.Stopped, match=r"t \(1\)"):
        await tool.rotate(db, OLD, NEW)
    assert await contents(db) == before
    await tool.rotate(db, OLD, NEW, keep_unreadable=True)
    assert (await contents(db))[1][1] == strange


async def test_it_doesnt_start_while_sutra_runs(db):
    other, before = await asyncpg.connect(url()), await contents(db)
    with pytest.raises(tool.Stopped, match="1 other"):
        await tool.rotate(db, OLD, NEW)
    await other.close()
    assert await contents(db) == before


async def test_a_wrong_result_is_taken_back(db):
    class Broken(Fernet):
        def encrypt_at_time(self, data, current_time):
            return super().encrypt_at_time(b"lost", current_time)
    before, key = await contents(db), Fernet.generate_key()
    with pytest.raises(tool.Stopped, match="something else"):
        await tool.rotate(db, OLD, Broken(key))
    assert await contents(db) == before
