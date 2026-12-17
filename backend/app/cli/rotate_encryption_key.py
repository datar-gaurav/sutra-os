"""Encrypts everything in the database again with a new ENCRYPTION_KEY.

    python -m app.cli.rotate_encryption_key check                    # changes nothing
    python -m app.cli.rotate_encryption_key rotate < new-key-file    # Sutra must be stopped

The old key is ENCRYPTION_KEY, the new one comes from standard input, so it is in no command line. It
looks at every text, JSON and binary column of every table instead of a list that could be outdated.

All in one transaction: each value is decrypted with the old key, encrypted with the new one, and
read back before the commit. If anything doesn't fit, nothing changes. Values that the old key can't
open stop it too, unless --keep-unreadable says to leave them as they are. It prints names of columns
and figures, never a value.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import re
import sys
from collections import Counter

import asyncpg
from cryptography.fernet import Fernet, InvalidToken

from app.config import settings

TOKEN = re.compile(rb"gAAAAA[A-Za-z0-9_-]{70,}={0,2}")
TEXT, BINARY = ("text", "character varying", "character", "json", "jsonb"), ("bytea",)


class Stopped(Exception):
    pass


async def columns(db: asyncpg.Connection) -> list[asyncpg.Record]:
    return await db.fetch(
        "SELECT c.table_schema, c.table_name, c.column_name, c.data_type FROM information_schema.columns c JOIN information_schema.tables t "
        "USING (table_schema, table_name) WHERE t.table_type = 'BASE TABLE' AND c.table_schema NOT IN ('pg_catalog', 'information_schema') "
        "AND c.data_type = ANY($1) ORDER BY 1, 2, 3", [*TEXT, *BINARY])


def quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def values(db: asyncpg.Connection, c: asyncpg.Record):
    """Each row of a column that holds something encrypted: where it is, and its bytes."""
    table, column = f"{quoted(c['table_schema'])}.{quoted(c['table_name'])}", quoted(c["column_name"])
    if c["data_type"] in BINARY:
        found = await db.fetch(f"SELECT ctid, {column} AS v FROM {table} WHERE position('gAAAAA'::bytea IN {column}) > 0")
    else:
        found = await db.fetch(f"SELECT ctid, {column}::text AS v FROM {table} WHERE {column}::text LIKE '%gAAAAA%'")
    for row in found:
        yield table, column, row["ctid"], row["v"] if isinstance(row["v"], bytes) else row["v"].encode()


def opened(key: Fernet, token: bytes) -> bytes | None:
    try:
        return key.decrypt(token)
    except InvalidToken:
        return None


async def count(db: asyncpg.Connection, key: Fernet) -> tuple[Counter, Counter, str]:
    """Values it can and can't open, by column, and one fingerprint of all contents together."""
    good, bad, contents = Counter(), Counter(), []
    for c in await columns(db):
        name = f"{c['table_name']}.{c['column_name']}"
        async for _, _, _, value in values(db, c):
            for token in TOKEN.findall(value):
                plain = opened(key, token)
                (good if plain is not None else bad)[name] += 1
                if plain is not None:
                    contents.append(name.encode() + b"\0" + hashlib.sha256(plain).digest())
    return good, bad, hashlib.sha256(b"".join(sorted(contents))).hexdigest()


async def rotate(db: asyncpg.Connection, old: Fernet, new: Fernet, keep_unreadable: bool = False) -> Counter:
    others = await db.fetchval("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                               "AND pid <> pg_backend_pid() AND backend_type = 'client backend'")
    if others:
        raise Stopped(f"{others} other programs use the database. Stop Sutra first.")
    async with db.transaction():
        for table in sorted({f"{quoted(c['table_schema'])}.{quoted(c['table_name'])}" for c in await columns(db)}):
            await db.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT")
        before, bad, contents = await count(db, old)
        if bad and not keep_unreadable:
            raise Stopped("The current key can't open: " + ", ".join(f"{name} ({n})" for name, n in sorted(bad.items())))

        def again(match: re.Match) -> bytes:
            plain = opened(old, match[0])
            return match[0] if plain is None else new.encrypt_at_time(plain, old.extract_timestamp(match[0]))

        for c in await columns(db):
            binary = c["data_type"] in BINARY
            # Read completely before the first change: a change moves a row to another place.
            for table, column, ctid, value in [v async for v in values(db, c)]:
                if (changed := TOKEN.sub(again, value)) != value:
                    done = await db.execute(f"UPDATE {table} SET {column} = {'$1' if binary else '$1::text::' + c['data_type']} WHERE ctid = $2",
                                            changed if binary else changed.decode(), ctid)
                    if done != "UPDATE 1":
                        raise Stopped(f"{table} changed in the meantime")
        after, left, same = await count(db, new)
        if (after, left, same) != (before, bad, contents):
            raise Stopped("Reading it back gave something else. Nothing was changed.")
        if sum((await count(db, old))[0].values()):
            raise Stopped("Something can still be opened with the old key. Nothing was changed.")
    return before


def say(title: str, found: Counter) -> None:
    print(f"{title}: {sum(found.values())}")
    for name, n in sorted(found.items()):
        print(f"  {name}: {n}")


async def main() -> int:
    args = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    args.add_argument("what", choices=("check", "rotate"))
    args.add_argument("--keep-unreadable", action="store_true")
    given = args.parse_args()
    old = Fernet(settings.encryption_key)
    db = await asyncpg.connect(settings.database_url.replace("+asyncpg", ""))
    try:
        if given.what == "check":
            good, bad, _ = await count(db, old)
            say("Can be opened", good)
            say("Can't be opened", bad)
            return 1 if bad else 0
        try:
            key = sys.stdin.readline().strip()
            new = Fernet(key)
        except ValueError:
            raise Stopped("Standard input has no valid new key.") from None
        if key == settings.encryption_key:
            raise Stopped("The new key is the old one.")
        say("Encrypted again and read back", await rotate(db, old, new, given.keep_unreadable))
        print("Now put the new key into ENCRYPTION_KEY, before Sutra starts.")
        return 0
    except (Stopped, asyncpg.LockNotAvailableError) as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1
    finally:
        await db.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
