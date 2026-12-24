"""Approvals of single actions, and the devices that may give them (see app/core/action_approvals.py)."""

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, generate_uuid


class ActionApproval(Base, TimestampMixin):
    """One tool call of one run, as it was when the run stopped to ask."""

    __tablename__ = "action_approvals"
    __table_args__ = (
        # One live question per call. An outdated one is set aside as superseded.
        Index("uq_action_approvals_call", "run_id", "call_key", unique=True,
              postgresql_where=text("status <> 'superseded'")),
        Index("ix_action_approvals_open", "status", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False)
    call_key: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False)
    tool: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    touch_id: Mapped[bool] = mapped_column(Boolean, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(16), nullable=False)
    target: Mapped[str | None] = mapped_column(Text, nullable=True)  # private
    arguments: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # private, credentials hidden
    hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # some credentials were hidden
    already_used: Mapped[list | None] = mapped_column(JSON, nullable=True)  # tools the run used before asking

    # pending → approved → used; or rejected, expired, withdrawn (the run ended), superseded
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    decided_via: Mapped[str | None] = mapped_column(String(20), nullable=True)  # session, screen, device, ...
    device_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    signature: Mapped[str | None] = mapped_column(String(400), nullable=True)  # the device's; the Mac checks it again before it acts
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ApprovalDevice(Base, TimestampMixin):
    """A Mac whose Secure Enclave signs approvals. The key can only be used with Touch ID."""

    __tablename__ = "approval_devices"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    public_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)  # base64 of the X9.63 point
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="pending")  # active, revoked
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
