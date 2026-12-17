"""Smart Router — resolves the best available model for a given purpose."""

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.execution_profile import is_private, model_is_local
from app.core.model_choice import may_switch
from app.core.tracing import set_attrs, span
from app.core.usage_tracker import check_capacity
from app.models.llm_purpose import LLMPurpose

logger = logging.getLogger(__name__)


class SmartRouterError(Exception):
    """Raised when no model slot has capacity for a request."""

    def __init__(self, purpose_name: str, reasons: list[str]):
        self.purpose_name = purpose_name
        self.reasons = reasons
        super().__init__(
            f"All model slots exhausted for purpose '{purpose_name}': "
            + "; ".join(reasons)
        )


async def resolve_model(
    purpose_id: str,
    estimated_tokens: int,
    db: AsyncSession,
    exclude: set[tuple[str, str]] | None = None,
) -> tuple[str, str]:
    """Walk priority slots for a purpose, return first model with capacity.

    Args:
        purpose_id: The purpose to resolve a model for.
        estimated_tokens: Estimated token count for capacity checking.
        db: Database session.
        exclude: Optional set of (provider, model) tuples to skip
                 (e.g. models that failed at runtime).

    Returns:
        (provider, model) tuple.

    Raises:
        SmartRouterError: if all slots are exhausted or purpose not found.
    """
    exclude = exclude or set()

    with span(
        "smart_router.resolve",
        purpose_id=str(purpose_id),
        est_tokens=estimated_tokens,
        excluded_count=len(exclude),
    ) as s:
        purpose = await db.get(LLMPurpose, purpose_id)
        if not purpose:
            set_attrs(s, error="purpose_not_found")
            raise SmartRouterError(
                purpose_name=purpose_id,
                reasons=[f"Purpose '{purpose_id}' not found"],
            )

        slots = purpose.get_slots()
        set_attrs(s, purpose=purpose.name, slot_count=len(slots) if slots else 0)
        if not slots:
            set_attrs(s, error="no_slots_configured")
            raise SmartRouterError(
                purpose_name=purpose.name,
                reasons=["No model slots configured"],
            )

        if not may_switch():
            # Only the first choice, or for a private turn the first one on this machine.
            slots = [s for s in slots if not is_private() or model_is_local(s["provider"], s["model"])][:1]
            if not slots or (slots[0]["provider"], slots[0]["model"]) in exclude:
                raise SmartRouterError(purpose.name, ["moving to another model is switched off"])

        rejection_reasons: list[str] = []

        for i, slot in enumerate(slots, 1):
            provider = slot["provider"]
            model = slot["model"]

            if (provider, model) in exclude:
                rejection_reasons.append(
                    f"P{i} {provider}/{model}: skipped (failed at runtime)"
                )
                continue

            if is_private() and not model_is_local(provider, model):
                rejection_reasons.append(
                    f"P{i} {provider}/{model}: not local (private_local profile)"
                )
                continue

            has_capacity, reason = await check_capacity(
                provider, model, estimated_tokens, db=db
            )

            if has_capacity:
                if i > 1 or exclude:
                    logger.info(
                        f"Purpose '{purpose.name}': fell back to P{i} "
                        f"({provider}/{model})"
                    )
                set_attrs(
                    s,
                    chosen_slot=i,
                    chosen_provider=provider,
                    chosen_model=model,
                    fell_back=(i > 1 or bool(exclude)),
                    rejections=rejection_reasons,
                )
                return provider, model

            rejection_reasons.append(f"P{i} {provider}/{model}: {reason}")
            logger.debug(f"Purpose '{purpose.name}' P{i} rejected: {reason}")

        set_attrs(s, exhausted=True, rejections=rejection_reasons)
        raise SmartRouterError(
            purpose_name=purpose.name,
            reasons=rejection_reasons,
        )
