"""Proactive suggestions in shadow mode (app/core/proactive)."""

from datetime import date, datetime

from sqlalchemy import JSON, Date, DateTime, Float, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, generate_uuid


class Signal(Base, TimestampMixin):
    """Something a source says is the case now. Facts are typed figures and names, never text to read."""

    __tablename__ = "signals"
    __table_args__ = (UniqueConstraint("user_id", "source", "key", name="uq_signals_key"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    key: Mapped[str] = mapped_column(String(200), nullable=False)
    facts: Mapped[dict] = mapped_column(JSON, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # no longer the case


class Suggestion(Base, TimestampMixin):
    """What would have been suggested, and what each formula would have done with it."""

    __tablename__ = "suggestions"
    __table_args__ = (
        Index("uq_suggestions_open", "user_id", "subject", unique=True, postgresql_where=text("closed_at IS NULL")),
        Index("ix_suggestions_user", "user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    rule: Mapped[str] = mapped_column(String(40), nullable=False)
    subject: Mapped[str] = mapped_column(String(230), nullable=False)  # source and key of its signal
    facts: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # emptied after 30 days
    parts: Mapped[dict] = mapped_column(JSON, nullable=False)  # urgency, importance, confidence, feedback at their highest

    # For each formula: the highest score, when it would have interrupted, and why it hasn't yet.
    product: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    product_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    product_held: Mapped[str | None] = mapped_column(String(10), nullable=True)
    weighted: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    weighted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    weighted_held: Mapped[str | None] = mapped_column(String(10), nullable=True)

    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    answer: Mapped[str | None] = mapped_column(String(15), nullable=True)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MissedOpportunity(Base, TimestampMixin):
    """Something a person would have wanted to be told, in their words."""

    __tablename__ = "missed_opportunities"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    note: Mapped[str] = mapped_column(Text, nullable=False)  # private, encrypted


class ShadowDay(Base):
    """How long shadow mode watched on each day, so that days when the Mac slept don't count as quiet ones."""

    __tablename__ = "shadow_days"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    looks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
