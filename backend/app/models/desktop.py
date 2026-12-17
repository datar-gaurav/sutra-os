"""What an agent asked the Mac to do (app/core/desktop.py), or only what it would do."""

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, generate_uuid


class DesktopRequest(Base, TimestampMixin):
    """The record stays for 90 days. What it was about is encrypted, and deleted when the request ends."""

    __tablename__ = "desktop_requests"
    __table_args__ = (Index("ix_desktop_requests_open", "user_id", "status", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="waiting")  # taken, planned, done, refused, expired, stopped, unknown
    mode: Mapped[str] = mapped_column(String(8), nullable=False, default="dry_run", server_default="dry_run")  # or act
    approval_id: Mapped[str | None] = mapped_column(String(36), nullable=True, unique=True)  # used for this one request
    app: Mapped[str] = mapped_column(String(20), nullable=False)
    actions: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    way: Mapped[str | None] = mapped_column(String(15), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(30), nullable=True)  # why it was refused, from a fixed list
    steps: Mapped[int] = mapped_column(Integer, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)  # keyed, so that nobody can try out texts against it
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
