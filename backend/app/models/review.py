"""One review of a commit (app/core/reviews.py)."""

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, generate_uuid


class Review(Base, TimestampMixin):
    __tablename__ = "reviews"
    __table_args__ = (Index("ix_reviews_status", "status", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    automation_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    repo: Mapped[str] = mapped_column(String(100), nullable=False)  # a name in the worker's list
    sha: Mapped[str] = mapped_column(String(40), nullable=False)

    # waiting (for the worker) → testing → tested. The execution then writes the report.
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="waiting")
    lease: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # every claim raises it
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    result: Mapped[str | None] = mapped_column(String(15), nullable=True)  # passed, failed, could_not_run
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)  # private, encrypted
    report: Mapped[str | None] = mapped_column(Text, nullable=True)  # private, encrypted
