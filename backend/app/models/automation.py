"""One execution of a job, workflow, trigger or check-in (see app/core/automations.py)."""

from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, generate_uuid

FINISHED = ("succeeded", "failed", "cancelled", "outcome_unknown")


class AutomationRun(Base, TimestampMixin):
    __tablename__ = "automation_runs"
    __table_args__ = (Index("ix_automation_runs_status", "status", "created_at"),
                      Index("ix_automation_runs_source", "kind", "source_id", "status"))

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)  # job, workflow, trigger, checkin
    source_id: Mapped[str] = mapped_column(String(36), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)  # who is asked for approvals
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    private: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # only ever becomes true

    # queued → running → waiting (for agent runs) or waiting_gate (for a person) → running → ... → finished
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    waiting_on: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # ids of agent runs
    gate_approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    state: Mapped[str | None] = mapped_column(Text, nullable=True)  # private, encrypted; emptied at the end
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # After outcome_unknown a person looks whether it happened: applied or not_applied. It is never repeated.
    settled: Mapped[str | None] = mapped_column(String(12), nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # As for agent runs: every claim raises the token, and a write must quote the current one.
    lease_token: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    crashes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
