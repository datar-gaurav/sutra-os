"""SQLAlchemy base model and common columns."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, false, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""
    pass


class TimestampMixin:
    """Mixin that adds created_at and updated_at columns."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PrivateMixin:
    """Marks what was written in a private turn. Open turns never read it (app/db/privacy.py)."""

    private: Mapped[bool] = mapped_column(Boolean, server_default=false(), default=False, nullable=False)


def generate_uuid() -> str:
    return str(uuid.uuid4())
