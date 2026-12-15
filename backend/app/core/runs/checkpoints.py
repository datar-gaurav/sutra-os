"""LangGraph checkpoint saver over Sutra's own tables and database driver."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any

from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    CheckpointTuple,
    get_checkpoint_id,
    get_checkpoint_metadata,
)
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from app.core.runs import store
from app.models.agent_run import RunCheckpoint, RunCheckpointWrite


class RunSaver(BaseCheckpointSaver):
    """Saves one run's state. Writes need the run's current lease.

    Versions are kept inside the checkpoint, each stored whole: a turn has few
    steps, and the rows are deleted when the run ends.
    """

    def __init__(self, lease: store.Lease):
        super().__init__()
        self.lease = lease

    def _config(self, thread: str, ns: str, checkpoint_id: str) -> dict:
        return {"configurable": {"thread_id": thread, "checkpoint_ns": ns, "checkpoint_id": checkpoint_id}}

    async def _tuple(self, db, row: RunCheckpoint) -> CheckpointTuple:
        writes = (await db.execute(
            select(RunCheckpointWrite).where(
                RunCheckpointWrite.run_id == row.run_id, RunCheckpointWrite.thread_id == row.thread_id,
                RunCheckpointWrite.checkpoint_ns == row.checkpoint_ns,
                RunCheckpointWrite.checkpoint_id == row.checkpoint_id,
            ).order_by(RunCheckpointWrite.task_id, RunCheckpointWrite.idx)
        )).scalars()
        return CheckpointTuple(
            config=self._config(row.thread_id, row.checkpoint_ns, row.checkpoint_id),
            checkpoint=self.serde.loads_typed((row.kind, row.data)),
            metadata=self.serde.loads_typed((row.meta_kind, row.meta)),
            parent_config=self._config(row.thread_id, row.checkpoint_ns, row.parent_id) if row.parent_id else None,
            pending_writes=[(w.task_id, w.channel, self.serde.loads_typed((w.kind, w.data))) for w in writes],
        )

    def _query(self, config: dict | None):
        query = select(RunCheckpoint).where(RunCheckpoint.run_id == self.lease.run_id)
        if config:
            conf = config["configurable"]
            query = query.where(RunCheckpoint.thread_id == conf["thread_id"],
                                RunCheckpoint.checkpoint_ns == conf.get("checkpoint_ns", ""))
        return query.order_by(RunCheckpoint.checkpoint_id.desc())  # ids sort by time

    async def latest(self) -> CheckpointTuple | None:
        """The run's newest step, whichever thread it belongs to."""
        async with store.session() as db:
            row = (await db.execute(self._query(None).where(RunCheckpoint.checkpoint_ns == "").limit(1))).scalar()
            return await self._tuple(db, row) if row else None

    async def aget_tuple(self, config: dict) -> CheckpointTuple | None:
        query = self._query(config)
        if checkpoint_id := get_checkpoint_id(config):
            query = query.where(RunCheckpoint.checkpoint_id == checkpoint_id)
        async with store.session() as db:
            row = (await db.execute(query.limit(1))).scalar()
            return await self._tuple(db, row) if row else None

    async def alist(
        self, config: dict | None, *, filter: dict | None = None, before: dict | None = None, limit: int | None = None
    ) -> AsyncIterator[CheckpointTuple]:
        query = self._query(config)
        if before and (checkpoint_id := get_checkpoint_id(before)):
            query = query.where(RunCheckpoint.checkpoint_id < checkpoint_id)
        async with store.session() as db:
            for row in list((await db.execute(query)).scalars()):
                item = await self._tuple(db, row)
                if filter and any(item.metadata.get(k) != v for k, v in filter.items()):
                    continue
                yield item
                if limit is not None and (limit := limit - 1) <= 0:
                    return

    async def aput(self, config: dict, checkpoint: Any, metadata: Any, new_versions: Any) -> dict:
        conf = config["configurable"]
        thread, ns = conf["thread_id"], conf.get("checkpoint_ns", "")
        kind, data = self.serde.dumps_typed(checkpoint)
        meta_kind, meta = self.serde.dumps_typed(get_checkpoint_metadata(config, metadata))
        async with store.fenced(self.lease) as (db, run):
            await db.execute(insert(RunCheckpoint).values(
                run_id=run.id, thread_id=thread, checkpoint_ns=ns, checkpoint_id=checkpoint["id"],
                parent_id=conf.get("checkpoint_id"), kind=kind, data=data, meta_kind=meta_kind, meta=meta,
            ).on_conflict_do_nothing())
            run.safe_seq = run.last_seq
        return self._config(thread, ns, checkpoint["id"])

    async def aput_writes(self, config: dict, writes: Sequence[tuple[str, Any]], task_id: str, task_path: str = "") -> None:
        conf = config["configurable"]
        rows = []
        for i, (channel, value) in enumerate(writes):
            kind, data = self.serde.dumps_typed(value)
            rows.append({
                "run_id": self.lease.run_id, "thread_id": conf["thread_id"], "checkpoint_ns": conf.get("checkpoint_ns", ""),
                "checkpoint_id": conf["checkpoint_id"], "task_id": task_id, "idx": WRITES_IDX_MAP.get(channel, i),
                "channel": channel, "kind": kind, "data": data,
            })
        if rows:
            async with store.fenced(self.lease) as (db, _run):
                await db.execute(insert(RunCheckpointWrite).values(rows).on_conflict_do_nothing())

    async def adelete_thread(self, thread_id: str) -> None:
        async with store.fenced(self.lease) as (db, run):
            for table in (RunCheckpointWrite, RunCheckpoint):
                await db.execute(delete(table).where(table.run_id == run.id, table.thread_id == thread_id))
