"""Durable agent runs (see app/core/runs)."""

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, generate_uuid

# The other states are queued, running, paused and waiting_approval.
FINISHED = ("succeeded", "failed", "cancelled", "outcome_unknown")


class AgentRun(Base, TimestampMixin):
    """One agent turn that survives disconnects and restarts.

    Columns marked *private* hold conversation text and are emptied after
    RUNS_CONTENT_RETENTION_DAYS.
    """

    __tablename__ = "agent_runs"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_agent_runs_user_key"),
        # One run at a time per conversation, so turns see each other's replies.
        Index("uq_agent_runs_conversation_running", "conversation_id", unique=True,
              postgresql_where=text("status = 'running'")),
        Index("ix_agent_runs_claim", "status", "background", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    # No foreign keys to users or agents: deleting one must not delete the
    # record of an action whose outcome is still unknown.
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    conversation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    user_message_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    request: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # private
    background: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # The person may still be speaking. Nothing is saved until the run is confirmed;
    # request["tentative"] stays true after that, and means that it has no tools.
    tentative: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Permissions when the run was made; recovery applies the stricter of then and now.
    private: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    capabilities: Mapped[list | None] = mapped_column(JSON, nullable=True)
    enforced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # actions need approval

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    stop_requested: Mapped[str | None] = mapped_column(String(10), nullable=True)  # pause, cancel
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    crashes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # leases that ran out
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Every claim raises lease_token. A write must quote the current one.
    lease_owner: Mapped[str | None] = mapped_column(String(60), nullable=True)
    lease_token: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    last_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Text up to this event belongs to finished model calls.
    safe_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    result: Mapped[str | None] = mapped_column(Text, nullable=True)  # private
    error: Mapped[str | None] = mapped_column(Text, nullable=True)  # private: may quote input
    error_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    content_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RunEvent(Base):
    """Numbered from 1 without gaps, in commit order, so a client can resume after any."""

    __tablename__ = "run_events"

    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    type: Mapped[str] = mapped_column(String(30), nullable=False)
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)  # metadata only
    content: Mapped[str | None] = mapped_column(Text, nullable=True)  # private
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )


class RunEffect(Base, TimestampMixin):
    """One tool call. Written before the tool starts and again when it returns."""

    __tablename__ = "run_effects"
    __table_args__ = (UniqueConstraint("run_id", "call_key", name="uq_run_effects_call"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    call_key: Mapped[str] = mapped_column(String(64), nullable=False)
    tool: Mapped[str] = mapped_column(String(200), nullable=False)
    read_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # intended, returned, failed (did not run), unknown, resolved
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="intended")
    arguments: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # private
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # private
    lease_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    resolution: Mapped[str | None] = mapped_column(String(20), nullable=True)  # applied, not_applied
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RunCheckpoint(Base):
    """LangGraph state after each step. Deleted when the run ends."""

    __tablename__ = "run_checkpoints"

    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True
    )
    thread_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    checkpoint_ns: Mapped[str] = mapped_column(String(200), primary_key=True, default="")
    checkpoint_id: Mapped[str] = mapped_column(String(60), primary_key=True)
    parent_id: Mapped[str | None] = mapped_column(String(60), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    meta_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    meta: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class RunCheckpointWrite(Base):
    """Results of tasks that finished before their step did."""

    __tablename__ = "run_checkpoint_writes"

    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True
    )
    thread_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    checkpoint_ns: Mapped[str] = mapped_column(String(200), primary_key=True, default="")
    checkpoint_id: Mapped[str] = mapped_column(String(60), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(60), primary_key=True)
    idx: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
