"""Durable queue for background model work (see app/core/job_runner.py)."""

from datetime import datetime

from sqlalchemy import JSON, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, generate_uuid


class BackgroundJob(Base, TimestampMixin):
    __tablename__ = "background_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    kind: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    # Pending jobs of one kind and group run together, e.g. a conversation's turns.
    group_key: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    # Cleared once the job is done, so conversation text isn't kept twice.
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default="pending", index=True
    )  # pending, running, done, failed
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    preemptions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    not_before: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
