"""What people permitted services to do on their own, and how often actions were allowed or not."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ServicePermission(Base):
    """One person's permission for one service; see app/core/service_permissions.py."""

    __tablename__ = "service_permissions"

    subject: Mapped[str] = mapped_column(String(80), primary_key=True)  # "job:<id>", "webhook:<id>", "service:fleet"
    digest: Mapped[str | None] = mapped_column(String(64), nullable=True)  # null: not permitted
    granted_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class GateCount(Base):
    """How often something happened on a day. No arguments, targets, users or conversations."""

    __tablename__ = "gate_counts"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    tool: Mapped[str] = mapped_column(String(200), primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), primary_key=True)
    outcome: Mapped[str] = mapped_column(String(20), primary_key=True)
    n: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
