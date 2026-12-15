"""LLM provider management routes."""

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import LLMProviderCreate, LLMProviderResponse, LLMProviderUpdate, OllamaModel, GroqModel
from app.core import thinking
from app.core.llm_registry import PROVIDER_TYPES, llm_registry
from app.core.priority import priority_gate
from app.core.vault import decrypt_secret, encrypt_secret
from app.db.session import get_db
from app.models.agent import Agent
from app.models.llm_provider import LLMProvider

router = APIRouter(prefix="/llms", tags=["llms"])


def _to_response(provider: LLMProvider) -> LLMProviderResponse:
    data = LLMProviderResponse.model_validate(provider)
    data.has_api_key = bool(provider.api_key_encrypted)
    data.health = (llm_registry._endpoints.get(provider.name) or {}).get("health")
    return data


def _register(provider: LLMProvider) -> None:
    """Bring the registry in line with a saved endpoint."""
    if not provider.is_enabled:
        llm_registry.unregister_provider(provider.name)
        return
    llm_registry.register_provider(
        name=provider.name,
        provider_type=provider.provider_type,
        api_key=decrypt_secret(provider.api_key_encrypted) if provider.api_key_encrypted else "",
        base_url=provider.base_url or "",
        supports_tool_calling=provider.supports_tool_calling,
        is_default=provider.is_default,
        context_window=provider.context_window,
    )


def _check_name(name: str, provider_type: str) -> None:
    """A provider type used as a name would be ambiguous in agents and slots."""
    if name in PROVIDER_TYPES and name != provider_type:
        raise HTTPException(
            status_code=400,
            detail=f"'{name}' is a provider type; choose another name for this endpoint",
        )


async def _clear_other_defaults(db: AsyncSession, provider: LLMProvider) -> None:
    """Keep at most one default endpoint per provider type."""
    result = await db.execute(
        select(LLMProvider).where(
            LLMProvider.provider_type == provider.provider_type,
            LLMProvider.id != provider.id,
            LLMProvider.is_default == True,  # noqa: E712
        )
    )
    for other in result.scalars().all():
        other.is_default = False
        if other.name in llm_registry._endpoints:
            llm_registry._endpoints[other.name]["is_default"] = False


@router.get("/", response_model=list[LLMProviderResponse])
async def list_providers(db: AsyncSession = Depends(get_db)):
    """List all configured LLM endpoints."""
    result = await db.execute(select(LLMProvider).order_by(LLMProvider.name))
    return [_to_response(p) for p in result.scalars().all()]


@router.post("/", response_model=LLMProviderResponse, status_code=201)
async def create_provider(payload: LLMProviderCreate, db: AsyncSession = Depends(get_db)):
    """Create a new LLM endpoint. Several may share a provider type."""
    _check_name(payload.name, payload.provider_type)
    provider = LLMProvider(
        name=payload.name,
        provider_type=payload.provider_type,
        base_url=payload.base_url,
        api_key_encrypted=encrypt_secret(payload.api_key) if payload.api_key else "",
        is_default=payload.is_default,
        supports_tool_calling=payload.supports_tool_calling,
        context_window=payload.context_window,
    )
    db.add(provider)
    try:
        await db.flush()
        await db.refresh(provider)
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=400, detail="Provider with this name already exists")

    if provider.is_default:
        await _clear_other_defaults(db, provider)
    _register(provider)
    return _to_response(provider)


@router.get("/{provider_id}/health")
async def provider_health(provider_id: str, db: AsyncSession = Depends(get_db)):
    """Probe one endpoint with its own key."""
    provider = await db.get(LLMProvider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    return await llm_registry.check_health(provider.name)


@router.post("/{provider_id}/thinking-check")
async def check_thinking(
    provider_id: str, model: str = Query(...), db: AsyncSession = Depends(get_db)
):
    """Ask a local server a short question with thinking off and on: does it obey?"""
    provider = await db.get(LLMProvider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    name = provider.name
    await db.commit()  # this can take a while
    try:
        with priority_gate.foreground():
            return await thinking.verify(name, model)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"{name} did not answer: {type(e).__name__}")


@router.put("/{provider_id}", response_model=LLMProviderResponse)
async def update_provider(
    provider_id: str, payload: LLMProviderUpdate, db: AsyncSession = Depends(get_db)
):
    """Update an LLM endpoint. Every change applies immediately."""
    provider = await db.get(LLMProvider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")

    old_name = provider.name
    if payload.name is not None and payload.name != old_name:
        _check_name(payload.name, provider.provider_type)
        in_use = await db.execute(
            select(Agent.name).where(
                or_(
                    Agent.llm_provider == old_name,
                    Agent.secondary_provider == old_name,
                    Agent.fallback_provider == old_name,
                )
            )
        )
        users = in_use.scalars().all()
        if users and old_name not in PROVIDER_TYPES:
            raise HTTPException(
                status_code=409,
                detail=f"Endpoint '{old_name}' is used by: {', '.join(users)}. Repoint them before renaming.",
            )
        provider.name = payload.name
    if payload.base_url is not None:
        provider.base_url = payload.base_url
    if payload.api_key is not None:
        provider.api_key_encrypted = encrypt_secret(payload.api_key) if payload.api_key else ""
    if payload.is_enabled is not None:
        provider.is_enabled = payload.is_enabled
    if payload.is_default is not None:
        provider.is_default = payload.is_default
    if payload.supports_tool_calling is not None:
        provider.supports_tool_calling = payload.supports_tool_calling
    if payload.context_window is not None:
        provider.context_window = payload.context_window

    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=400, detail="Provider with this name already exists")
    await db.refresh(provider)

    if payload.is_default:
        await _clear_other_defaults(db, provider)
    if provider.name != old_name:
        llm_registry.unregister_provider(old_name)
    _register(provider)
    return _to_response(provider)


@router.delete("/{provider_id}", status_code=204)
async def delete_provider(provider_id: str, db: AsyncSession = Depends(get_db)):
    """Delete an LLM endpoint."""
    provider = await db.get(LLMProvider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    await db.delete(provider)
    llm_registry.unregister_provider(provider.name)


# ─── Ollama Discovery ─────────────────────────────────────────────────────────

@router.get("/ollama/models", response_model=list[OllamaModel])
async def list_ollama_models():
    """List locally available Ollama models."""
    models = await llm_registry.discover_ollama_models()
    return models


@router.get("/ollama/status")
async def ollama_status():
    """Check Ollama connection status."""
    connected = await llm_registry.check_ollama_connection()
    return {"connected": connected}


# ─── OpenRouter Discovery ──────────────────────────────────────────────────────

@router.get("/openrouter/models")
async def list_openrouter_models():
    """Fetch available models from OpenRouter API."""
    models = await llm_registry.fetch_openrouter_models()
    return models


# ─── Google Gemini Discovery ───────────────────────────────────────────────────

@router.get("/google/models")
async def list_google_models():
    """Fetch available models from Google Gemini API."""
    models = await llm_registry.fetch_gemini_models()
    return models


# ─── Perplexity Discovery ──────────────────────────────────────────────────────

@router.get("/perplexity/models")
async def list_perplexity_models():
    """Fetch available models from Perplexity API."""
    models = await llm_registry.fetch_perplexity_models()
    return models


# ─── Groq Discovery ────────────────────────────────────────────────────────────

@router.get("/groq/models", response_model=list[GroqModel])
async def list_groq_models():
    """Fetch available models from Groq API."""
    models = await llm_registry.fetch_groq_models()
    return models


# ─── Clod.io Discovery ─────────────────────────────────────────────────────────

@router.get("/clod/models", response_model=list[GroqModel])
async def list_clod_models():
    """Fetch available models from Clod.io API."""
    models = await llm_registry.fetch_clod_models()
    return models


# ─── OpenRouter Quota ──────────────────────────────────────────────────────────

@router.get("/openrouter/quota")
async def openrouter_quota():
    """Fetch remaining credits/quota from OpenRouter."""
    quota = await llm_registry.fetch_openrouter_quota()
    return quota


# ─── Anthropic Discovery ───────────────────────────────────────────────────────

@router.get("/anthropic/models")
async def list_anthropic_models():
    """Fetch available models from the Anthropic API."""
    return await llm_registry.fetch_anthropic_models()


# ─── OpenAI Discovery ──────────────────────────────────────────────────────────

@router.get("/openai/models")
async def list_openai_models():
    """Fetch available chat-capable models from the OpenAI API."""
    return await llm_registry.fetch_openai_models()


# ─── Codex (ChatGPT subscription via host Fleet worker) ──────────────────────

@router.get("/codex/models")
async def list_codex_models():
    """Models the host's Codex login offers, plus "default" (Codex's own config)."""
    from app.core.cli_agent_executor import fetch_codex_models
    return await fetch_codex_models()


# ─── NVIDIA NIM Discovery ──────────────────────────────────────────────────────

@router.get("/nvidia_nim/models", response_model=list[GroqModel])
async def list_nvidia_nim_models():
    """Fetch available models from the NVIDIA NIM API."""
    models = await llm_registry.fetch_nvidia_nim_models()
    return models
