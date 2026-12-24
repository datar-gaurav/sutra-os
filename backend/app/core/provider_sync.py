"""Puts the providers set in Settings into the registry that builds the models."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.llm_registry import llm_registry
from app.core.vault import decrypt_secret
from app.models.llm_provider import LLMProvider


async def load_providers(db: AsyncSession) -> None:
    enabled = select(LLMProvider).where(LLMProvider.is_enabled == True)  # noqa: E712
    for p in (await db.execute(enabled.order_by(LLMProvider.created_at, LLMProvider.id))).scalars().all():
        api_key = ""
        if p.api_key_encrypted:
            try:
                api_key = decrypt_secret(p.api_key_encrypted)
            except Exception:
                pass  # its requests then fail with a clear message
        llm_registry.register_provider(
            name=p.name, provider_type=p.provider_type, api_key=api_key, base_url=p.base_url or "",
            supports_tool_calling=p.supports_tool_calling, is_default=p.is_default, context_window=p.context_window,
        )
