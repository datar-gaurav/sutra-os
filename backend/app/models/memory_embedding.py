"""Memory vectors, one per embedding model.

Kept apart from ``memories.embedding`` (written only by the OpenAI/Ollama
providers) so switching models never overwrites or mixes existing vectors.
"""

from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin


class MemoryEmbedding(Base, TimestampMixin):
    __tablename__ = "memory_embeddings"

    memory_id: Mapped[str] = mapped_column(
        String, ForeignKey("memories.id", ondelete="CASCADE"), primary_key=True
    )
    model: Mapped[str] = mapped_column(String(100), primary_key=True)
    dim: Mapped[int] = mapped_column(Integer, nullable=False)
    vector: Mapped[str] = mapped_column(Text, nullable=False)  # JSON list[float]
