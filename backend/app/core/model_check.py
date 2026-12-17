"""Does each provider still offer the models that agents and purposes are set to use?

Providers retire models without notice, and then every turn on them fails. This asks for the
providers' lists, which costs nothing and holds nothing about the person.

    python -m app.core.model_check
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.llm_registry import llm_registry
from app.models.agent import Agent
from app.models.llm_purpose import LLMPurpose

logger = logging.getLogger(__name__)

# Where the list is, for each type of provider that has one.
_LISTS = {
    "groq": "https://api.groq.com/openai/v1/models",
    "openrouter": "https://openrouter.ai/api/v1/models",
    "nvidia_nim": "https://integrate.api.nvidia.com/v1/models",
    "openai": "https://api.openai.com/v1/models",
    "anthropic": "https://api.anthropic.com/v1/models?limit=1000",
    "google": "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
}


async def _offered(provider: str) -> tuple[set[str] | None, str]:
    """(the models, why they aren't known)"""
    kind = llm_registry.provider_type(provider)
    if kind == "ollama":
        url, headers = f"{llm_registry.base_url(provider).removesuffix('/v1').rstrip('/')}/api/tags", {}
    elif kind in _LISTS:
        key, url = llm_registry._get_api_key(provider), _LISTS[kind]
        headers = ({"x-api-key": key, "anthropic-version": "2023-06-01"} if kind == "anthropic" else
                   {"x-goog-api-key": key} if kind == "google" else {"Authorization": f"Bearer {key}"})
        if not key:
            return None, "no key is set"
    else:
        return None, "it has no list to ask for"
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.get(url, headers=headers)
        if response.status_code in (400, 401, 403):
            return None, "it doesn't accept the key"
        response.raise_for_status()
        found = response.json()
        names = {m.get("id") or m.get("name") or "" for m in found.get("data") or found.get("models") or []}
        return {n.removeprefix("models/") for n in names} | {n.removesuffix(":latest") for n in names}, ""
    except Exception as e:
        logger.info("Model list of %s: %s", provider, type(e).__name__)
        return None, "it couldn't be reached"


async def check(db: AsyncSession) -> list[dict[str, Any]]:
    """One entry per model in use: provider, model, offered (None if unknown), why, used_by."""
    used: dict[tuple[str, str], list[str]] = defaultdict(list)
    for purpose in (await db.execute(select(LLMPurpose))).scalars():
        for slot in purpose.get_slots():
            used[(slot["provider"], slot["model"])].append(purpose.name)
    for a in (await db.execute(select(Agent).where(Agent.is_archived == False))).scalars():  # noqa: E712
        pairs = {(a.llm_provider, a.llm_model), (a.secondary_provider, a.secondary_model), (a.fallback_provider, a.fallback_model)}
        for pair in pairs:
            if all(pair):
                used[pair].append(a.name)
    await db.commit()
    providers = sorted({p for p, _ in used})
    lists = dict(zip(providers, await asyncio.gather(*(_offered(p) for p in providers))))
    return [{"provider": p, "model": m, "offered": None if lists[p][0] is None else m in lists[p][0],
             "why": lists[p][1], "used_by": sorted(names)} for (p, m), names in sorted(used.items())]


async def _main() -> None:
    from app.core.execution_profile import profile_scope
    from app.core.provider_sync import load_providers
    from app.db.session import async_session_factory

    async with async_session_factory() as db:
        await load_providers(db)
        with profile_scope(False):
            for e in await check(db):
                state = {True: "offered", False: "GONE", None: "unknown: " + e["why"]}[e["offered"]]
                print(f"{state:32} {e['provider']}/{e['model']}  ({', '.join(e['used_by'])})")


if __name__ == "__main__":
    asyncio.run(_main())
