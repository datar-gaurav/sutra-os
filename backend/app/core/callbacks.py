"""Langchain callbacks for tracking LLM model usage and enforcing limits."""

import datetime
import json
import logging
from collections.abc import Iterable
from typing import Any, Dict, List, Optional
from uuid import UUID

from langchain_core.callbacks.base import AsyncCallbackHandler
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult, LLMResult
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.execution_profile import model_is_local
from app.core.priority import is_background, priority_gate
from app.core.token_guard import estimate_messages_tokens
from app.db.session import async_session_factory
from app.models.usage import ModelUsage, ModelLimit
from app.config import settings

logger = logging.getLogger(__name__)


class ProviderLimitExceeded(Exception):
    """Exception raised when a provider's limits are exceeded."""
    pass


class UsageCallbackHandler(AsyncCallbackHandler):
    """
    A Langchain callback handler that intercepts LLM calls to:
    1. Check if the provider's specific model limit has been exceeded.
    2. Record the usage of the specific provider and model.
    3. Capture token counts for cost calculation.
    """
    raise_error: bool = True
    tokens_used: int = 0

    def __init__(self):
        super().__init__()
        self.raise_error = True
        self.tokens_used = 0
        self.input_used = 0
        self._asked: dict[UUID, int] = {}  # estimated size of the requests under way
        self._models: dict[UUID, tuple[str, str]] = {}  # provider and model of each call under way
        self.calls = 0
        # We don't maintain a session directly since we might be called
        # concurrently, we'll spawn ad-hoc async paths via sessionmaker.

    async def on_chat_model_start(
        self,
        serialized: Dict[str, Any],
        messages: List[List[BaseMessage]],
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Any:
        """Run when chat model starts running."""
        from app.core import turn_budget

        turn_budget.check_hard()
        tools = (kwargs.get("invocation_params") or {}).get("tools") or []
        self._asked[run_id] = sum(map(estimate_messages_tokens, messages)) + (len(json.dumps(tools, default=str)) // 4 if tools else 0)
        
        provider = None
        model = None

        if tags:
            for tag in tags:
                if tag.startswith("provider:"):
                    provider = tag.split(":", 1)[1]
                elif tag.startswith("model:"):
                    model = tag.split(":", 1)[1]

        if provider and model:
            self._models[run_id] = (provider, model)
        if not provider or not model:
            # We didn't tag it properly, so we skip usage tracking
            logger.debug(f"Missing tracking tags in tags: {tags}")
            return

        # Background agent runs yield a local model to the user between calls.
        if is_background() and model_is_local(provider, model):
            await priority_gate.wait_for_quiet(quiet=3.0, max_wait=300.0)

        today = datetime.datetime.now(datetime.timezone.utc).date()

        async with async_session_factory() as session:
            # 1. Check Limits (search for exact model match, then fallback to wildcard)
            limit_stmt = select(ModelLimit).where(
                ModelLimit.provider == provider,
                ModelLimit.model.in_([model, "*"])
            )
            result = await session.execute(limit_stmt)
            limits = result.scalars().all()
            
            # Prefer exact model limit, else fallback to wildcard '*'
            model_limit = next((l for l in limits if l.model == model), None)
            if not model_limit:
                model_limit = next((l for l in limits if l.model == "*"), None)

            # Get exact usage for this provider/model today
            usage_stmt = select(ModelUsage).where(
                ModelUsage.provider == provider, 
                ModelUsage.model == model,
                ModelUsage.usage_date == today
            )
            result = await session.execute(usage_stmt)
            specific_usage = result.scalar_one_or_none()
            
            total_model_usage_today = specific_usage.request_count if specific_usage else 0

            if model_limit and total_model_usage_today >= model_limit.daily_limit:
                logger.warning(
                    f"Model limit exceeded for {provider}/{model}: "
                    f"{total_model_usage_today}/{model_limit.daily_limit} used today."
                )
                # Raising an exception here will trigger the fallback mechanism
                # configured natively in langchain through .with_fallbacks()
                raise ProviderLimitExceeded(
                    f"Daily limit of {model_limit.daily_limit} reached for provider '{provider}' and model '{model}'"
                )

            # 2. Record usage atomically: concurrent turns would otherwise lose
            # counts, or fail on the unique key on a model's first call of a day.
            stmt = pg_insert(ModelUsage).values(
                provider=provider, model=model, usage_date=today, request_count=1,
            )
            await session.execute(
                stmt.on_conflict_do_update(
                    constraint="uq_provider_model_date",
                    set_={"request_count": ModelUsage.request_count + 1},
                )
            )

            await session.commit()
            logger.debug(f"Recorded usage for {provider}/{model}. Total for this model today: {total_model_usage_today + 1}")

    async def on_llm_end(
        self,
        response: LLMResult,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ) -> Any:
        """Add up what the provider counted, or an estimate if it didn't say."""
        asked = self._asked.pop(run_id, 0)
        try:
            given, total = _counted(response)
            if not total:
                given, total = asked, asked + sum(len(g.text) for gens in response.generations for g in gens) // 4
            self.input_used += given
            self.tokens_used += total
            self.calls += 1
            from app.core import turn_budget

            turn_budget.spend(total)
        except Exception as e:
            logger.warning("Couldn't count the tokens of a model call: %s", type(e).__name__)
            return
        if which := self._models.pop(run_id, None):
            try:
                from app.core.usage_tracker import record_call

                await record_call(*which, given, max(total - given, 0))
            except Exception as e:
                logger.debug("Input and output of %s/%s not counted: %s", *which, type(e).__name__)

    async def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> Any:
        self._asked.pop(run_id, None)
        self._models.pop(run_id, None)


def _counted(response: LLMResult) -> tuple[int, int]:
    """(input, all) tokens of a call as its provider reports them, or zeros."""
    found = [(response.llm_output or {}).get("token_usage"), (response.llm_output or {}).get("usage")]
    found += [getattr(getattr(g, "message", None), "usage_metadata", None) for gens in response.generations for g in gens]
    for usage in found:
        if usage:
            given = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
            total = int(usage.get("total_tokens") or given + int(usage.get("output_tokens") or usage.get("completion_tokens") or 0))
            if total:
                return given, total
    return 0, 0


def spent(counts: Iterable[UsageCallbackHandler], estimated_input: int) -> dict[str, int | None]:
    """What all attempts of a turn used, as its trace keeps it."""
    counts = list(counts)
    return {"total_tokens": sum(c.tokens_used for c in counts) or None,
            "input_tokens": sum(c.input_used for c in counts) or estimated_input}
