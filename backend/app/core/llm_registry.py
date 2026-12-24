"""LLM Registry — unified interface for managing LLM providers."""

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from langchain_anthropic import ChatAnthropic
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq
from langchain_openai import ChatOpenAI

from app.config import settings
from app.core.redact import know

logger = logging.getLogger(__name__)

# Providers whose APIs reject requests that include a `tools` parameter
NO_TOOL_SUPPORT_PROVIDERS: frozenset[str] = frozenset({"perplexity"})

# Anthropic Claude 4+ models have deprecated the `temperature` parameter.
_ANTHROPIC_NO_TEMP_RE = re.compile(r"claude-(?:opus|sonnet|haiku)-4")


# Provider types the registry can build a client for. A bare type in an agent or
# slot means "the default endpoint of that type".
PROVIDER_TYPES: frozenset[str] = frozenset({
    "ollama", "openai", "anthropic", "google", "groq", "openrouter", "perplexity",
    "clod", "nvidia_nim", "openai_compatible", "claude_code", "codex",
})

DEFAULT_COMPATIBLE_URL = "http://localhost:8080/v1"
_HEALTH_TIMEOUT_SECONDS = 3.0


class LLMRegistry:
    """Registry of model endpoints, and factory for LangChain chat models.

    Endpoints are keyed by their unique configured name, so several can share a
    provider type (two local servers, say), each with its own URL, key, context
    size and health. An agent or purpose slot refers to one by endpoint name, or
    by provider type, which resolves to that type's default endpoint.
    """

    def __init__(self):
        self._endpoints: dict[str, dict[str, Any]] = {}

    def register_provider(
        self,
        name: str,
        provider_type: str,
        api_key: str = "",
        base_url: str = "",
        supports_tool_calling: bool = True,
        is_default: bool = False,
        context_window: int | None = None,
    ):
        """Register an endpoint, or replace the one with the same name."""
        know(api_key)
        # Re-registering keeps the position, so editing never changes a default.
        self._endpoints[name] = {
            "name": name,
            "type": provider_type,
            "api_key": api_key,
            "base_url": base_url,
            "supports_tool_calling": supports_tool_calling,
            "is_default": is_default,
            "context_window": context_window,
            "health": None,
        }

    def unregister_provider(self, name: str) -> None:
        self._endpoints.pop(name, None)

    def resolve(self, provider: str) -> dict[str, Any] | None:
        """Find the endpoint for an endpoint name or a provider type.

        Types win over names. A type resolves to its endpoint marked default,
        else the first registered one: never simply the last one loaded.
        """
        if provider in PROVIDER_TYPES:
            same_type = [e for e in self._endpoints.values() if e["type"] == provider]
            return next((e for e in same_type if e["is_default"]), same_type[0] if same_type else None)
        return self._endpoints.get(provider)

    def provider_type(self, provider: str) -> str:
        """The provider type behind an endpoint name; a type maps to itself."""
        if provider in PROVIDER_TYPES:
            return provider
        endpoint = self._endpoints.get(provider)
        return endpoint["type"] if endpoint else provider

    def base_url(self, provider: str) -> str:
        """The URL requests for this provider go to, or "" for a vendor's cloud API."""
        ptype = self.provider_type(provider)
        endpoint = self.resolve(provider) or {}
        if ptype == "ollama":
            from app.core.ollama_options import ollama_base_url

            # The bare type keeps using OLLAMA_BASE_URL, as it always has.
            named = provider not in PROVIDER_TYPES
            return (named and endpoint.get("base_url")) or ollama_base_url()
        if ptype == "openai_compatible":
            return endpoint.get("base_url") or DEFAULT_COMPATIBLE_URL
        return ""

    def context_window(self, provider: str) -> int | None:
        return (self.resolve(provider) or {}).get("context_window")

    @property
    def _providers(self) -> dict[str, dict[str, Any]]:
        """Default endpoint per provider type (view for type-keyed callers)."""
        return {t: self.resolve(t) for t in {e["type"] for e in self._endpoints.values()}
                if t in PROVIDER_TYPES}

    async def check_health(self, name: str) -> dict[str, Any]:
        """Probe one endpoint's model list. Cloud vendors are not contacted."""
        endpoint = self._endpoints.get(name)
        if not endpoint:
            return {"status": "unregistered"}
        base = self.base_url(name if name not in PROVIDER_TYPES else endpoint["type"]).rstrip("/")
        if not base:
            return {"status": "not_probed"}
        ollama = endpoint["type"] == "ollama"
        headers = {"Authorization": f"Bearer {endpoint['api_key']}"} if endpoint["api_key"] else {}
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=_HEALTH_TIMEOUT_SECONDS) as client:
                resp = await client.get(f"{base}/api/tags" if ollama else f"{base}/models", headers=headers)
            if resp.status_code in (401, 403):
                status = "unauthorized"
            else:
                status = "up" if resp.is_success else "down"
            detail = None if resp.is_success else f"HTTP {resp.status_code}"
        except Exception as e:
            status, detail = "down", type(e).__name__
        endpoint["health"] = {
            "status": status,
            "detail": detail,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
        return endpoint["health"]

    def provider_supports_tools(self, provider: str) -> bool:
        """Return True if the provider supports tool/function calling.

        Checks the registered endpoint first, then falls back to the static
        NO_TOOL_SUPPORT_PROVIDERS set for providers not yet registered.
        """
        endpoint = self.resolve(provider)
        if endpoint:
            return endpoint.get("supports_tool_calling", True)
        return self.provider_type(provider) not in NO_TOOL_SUPPORT_PROVIDERS

    def get_chat_model(
        self,
        provider: str,
        model: str,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        streaming: bool = True,
        patient: bool = True,
    ):
        """Create a LangChain chat model instance for the given provider/model.

        ``patient``: wait out a busy provider. Not when another model can answer instead.
        """
        waiting: dict[str, Any] = {} if patient else {"max_retries": 0}
        # Tags keep the endpoint name, so usage and limits are tracked per endpoint.
        tags = [f"provider:{provider}", f"model:{model}"]
        ptype = self.provider_type(provider)

        from app.core.chat_models import SutraChatOllama, SutraChatOpenAI
        from app.core.execution_profile import is_local_url, require_local_model
        from app.core.system_settings import sys_settings
        from app.core.thinking import control_for

        require_local_model(provider, model)
        from app.core.usage_tracker import max_output_tokens

        if cap := max_output_tokens(provider, model):
            max_tokens = min(max_tokens, cap)

        if ptype == "ollama":
            from app.core.ollama_options import model_options

            opts = model_options(model)
            ollama_kwargs: dict[str, Any] = dict(
                model=model,
                base_url=self.base_url(provider),
                temperature=temperature,
                num_predict=max_tokens,
                keep_alive=opts["keep_alive"],
                tags=tags,
            )
            if opts["num_ctx"]:
                ollama_kwargs["num_ctx"] = opts["num_ctx"]
            return SutraChatOllama(thinking_control=control_for(provider, model), **ollama_kwargs)
        elif ptype == "openai":
            api_key = self._get_api_key(provider, settings.openai_api_key)
            return ChatOpenAI(
                model=model,
                api_key=api_key,
                temperature=temperature,
                max_tokens=max_tokens,
                streaming=streaming,
                tags=tags,
                **waiting,
            )
        elif ptype == "anthropic":
            api_key = self._get_api_key(provider, settings.anthropic_api_key)
            anthropic_kwargs: dict[str, Any] = dict(
                model=model,
                api_key=api_key,
                max_tokens=max_tokens,
                streaming=streaming,
                tags=tags,
                **waiting,
            )
            if not _ANTHROPIC_NO_TEMP_RE.search(model):
                anthropic_kwargs["temperature"] = temperature
            return ChatAnthropic(**anthropic_kwargs)
        elif ptype == "google":
            api_key = self._get_api_key(provider, settings.google_api_key)
            return ChatGoogleGenerativeAI(
                model=model,
                google_api_key=api_key,
                temperature=temperature,
                max_output_tokens=max_tokens,
                tags=tags,
                **waiting,
            )
        elif ptype == "groq":
            api_key = self._get_api_key(provider, settings.groq_api_key)
            return ChatGroq(
                model=model,
                api_key=api_key,
                temperature=temperature,
                max_tokens=max_tokens,
                tags=tags,
                **waiting,
            )
        elif ptype == "openrouter":
            api_key = self._get_api_key(provider, settings.openrouter_api_key)
            return ChatOpenAI(
                model=model,
                api_key=api_key,
                base_url="https://openrouter.ai/api/v1",
                stream_usage=True,  # or its tokens escape the daily limit
                temperature=temperature,
                max_tokens=max_tokens,
                streaming=streaming,
                default_headers={
                    "HTTP-Referer": "https://sutra.local",
                    "X-Title": "Sutra AI Orchestrator",
                },
                tags=tags,
                **waiting,
            )
        elif ptype == "perplexity":
            api_key = self._get_api_key(provider, settings.perplexity_api_key)
            return ChatOpenAI(
                model=model,
                api_key=api_key,
                base_url="https://api.perplexity.ai",
                temperature=temperature,
                max_tokens=max_tokens,
                streaming=streaming,
                tags=tags,
                **waiting,
            )
        elif ptype == "clod":
            api_key = self._get_api_key(provider, settings.clod_api_key)
            return ChatOpenAI(
                model=model,
                api_key=api_key,
                base_url="https://api.clod.io/v1",
                temperature=temperature,
                max_tokens=max_tokens,
                streaming=streaming,
                tags=tags,
                **waiting,
            )
        elif ptype == "nvidia_nim":
            api_key = self._get_api_key(provider, settings.nvidia_nim_api_key)
            return ChatOpenAI(
                model=model,
                api_key=api_key,
                base_url="https://integrate.api.nvidia.com/v1",
                stream_usage=True,  # or its tokens escape the daily limit
                temperature=temperature,
                max_tokens=max_tokens,
                streaming=streaming,
                tags=tags,
                **waiting,
            )
        elif ptype == "openai_compatible":
            api_key = self._get_api_key(provider)
            base_url = self.base_url(provider)
            limit = float(sys_settings.get("llm_request_timeout_seconds"))
            return SutraChatOpenAI(
                model=model,
                api_key=api_key,
                base_url=base_url,
                thinking_control=control_for(provider, model),
                # Time without any bytes; a queue or a long prompt counts too.
                timeout=httpx.Timeout(limit, connect=5.0),
                stream_chunk_timeout=limit,
                # Retries would multiply that wait. Sutra retries and falls back itself.
                max_retries=0 if is_local_url(base_url) or not patient else 2,
                temperature=temperature,
                max_tokens=max_tokens,
                streaming=streaming,
                tags=tags,
            )
        else:
            raise ValueError(f"Unknown LLM provider: {provider}")

    def _get_api_key(self, provider: str, fallback: str = "") -> str:
        """Get API key from the endpoint, os.environ, or settings fallback."""
        import os as _os
        ptype = self.provider_type(provider)
        endpoint = self.resolve(provider) or {}
        key = endpoint.get("api_key", "")
        if not key and ptype == "openai_compatible" and provider not in PROVIDER_TYPES:
            # A named endpoint never borrows another server's key. Many local
            # servers need none, but the client insists on a value.
            return "not-needed"
        # Live os.environ catches runtime env changes for non-vault keys.
        key = key or _os.environ.get(f"{ptype.upper()}_API_KEY", "") or fallback
        if not key:
            raise ValueError(
                f"No API key configured for provider '{provider}'. "
                "Set it via the UI or environment variable."
            )
        return key

    async def discover_ollama_models(self) -> list[dict]:
        """Query the local Ollama instance for available models."""
        import os as _os
        ollama_url = _os.environ.get("OLLAMA_BASE_URL") or settings.ollama_base_url
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(f"{ollama_url}/api/tags")
                response.raise_for_status()
                data = response.json()
                models = []
                for m in data.get("models", []):
                    models.append({
                        "name": m["name"],
                        "size": self._format_size(m.get("size", 0)),
                        "modified_at": m.get("modified_at", ""),
                        "details": m.get("details"),
                    })
                return models
        except Exception as e:
            logger.warning(f"Failed to connect to Ollama: {e}")
            return []

    async def check_ollama_connection(self) -> bool:
        """Check if Ollama is reachable."""
        import os as _os
        ollama_url = _os.environ.get("OLLAMA_BASE_URL") or settings.ollama_base_url
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{ollama_url}/api/tags")
                return response.status_code == 200
        except Exception:
            return False

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        """Format byte count to human-readable string."""
        for unit in ["B", "KB", "MB", "GB"]:
            if size_bytes < 1024:
                return f"{size_bytes:.1f} {unit}"
            size_bytes /= 1024
        return f"{size_bytes:.1f} TB"

    async def fetch_openrouter_models(self) -> list[dict]:
        """Fetch available models from the OpenRouter API."""
        import os as _os
        api_key = self._providers.get("openrouter", {}).get("api_key", "") or _os.environ.get("OPENROUTER_API_KEY", "") or settings.openrouter_api_key
        if not api_key:
            logger.warning("No OpenRouter API key configured — cannot fetch model list.")
            return []
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    "https://openrouter.ai/api/v1/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                response.raise_for_status()
                data = response.json()
                models = []
                for m in data.get("data", []):
                    ctx = m.get("context_length", 0)
                    models.append({
                        "id": m["id"],
                        "name": m.get("name", m["id"]),
                        "context_length": ctx,
                        "description": m.get("description", ""),
                        "pricing": m.get("pricing", {}),
                    })
                # Sort by name for readability
                models.sort(key=lambda x: x["name"].lower())
                return models
        except Exception as e:
            logger.warning(f"Failed to fetch OpenRouter models: {e}")
            return []

    async def fetch_gemini_models(self) -> list[dict]:
        """Fetch available models from the Google Gemini API."""
        import os as _os
        api_key = self._providers.get("google", {}).get("api_key", "") or _os.environ.get("GOOGLE_API_KEY", "") or settings.google_api_key
        if not api_key:
            logger.warning("No Google API key configured — cannot fetch model list.")
            return []
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    "https://generativelanguage.googleapis.com/v1beta/models",
                    params={"key": api_key},
                )
                response.raise_for_status()
                data = response.json()
                models = []
                for m in data.get("models", []):
                    # Only include models that support content generation (chat)
                    methods = m.get("supportedGenerationMethods", [])
                    if "generateContent" not in methods:
                        continue
                    # Model name comes as "models/gemini-1.5-pro" — strip the prefix
                    model_id = m.get("name", "").removeprefix("models/")
                    models.append({
                        "id": model_id,
                        "name": m.get("displayName", model_id),
                        "description": m.get("description", ""),
                        "input_token_limit": m.get("inputTokenLimit", 0),
                        "output_token_limit": m.get("outputTokenLimit", 0),
                    })
                models.sort(key=lambda x: x["name"].lower())
                return models
        except Exception as e:
            logger.warning(f"Failed to fetch Google Gemini models: {e}")
            return []

    async def fetch_openrouter_quota(self) -> dict:
        """Fetch remaining quota/credits from the OpenRouter API."""
        import os as _os
        api_key = self._providers.get("openrouter", {}).get("api_key", "") or _os.environ.get("OPENROUTER_API_KEY", "") or settings.openrouter_api_key
        if not api_key:
            return {"error": "No OpenRouter API key configured"}
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    "https://openrouter.ai/api/v1/key",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                response.raise_for_status()
                data = response.json().get("data", {})
                return {
                    "limit": data.get("limit"),
                    "limit_remaining": data.get("limit_remaining"),
                    "usage": data.get("usage"),
                    "usage_daily": data.get("usage_daily"),
                }
        except Exception as e:
            logger.warning(f"Failed to fetch OpenRouter quota: {e}")
            return {"error": str(e)}

    async def fetch_perplexity_models(self) -> list[dict]:
        """Return hardcoded available models from the Perplexity API."""
        return [
            {
                "id": "sonar-pro",
                "name": "Sonar Pro",
                "description": "Perplexity's most capable model for complex search and reasoning tasks.",
                "context_length": 200000,
            },
            {
                "id": "sonar",
                "name": "Sonar",
                "description": "Perplexity's fast, capable model for general search and everyday queries.",
                "context_length": 127000,
            },
            {
                "id": "sonar-reasoning-pro",
                "name": "Sonar Reasoning Pro",
                "description": "Perplexity's most advanced reasoning model.",
                "context_length": 127000,
            },
            {
                "id": "sonar-reasoning",
                "name": "Sonar Reasoning",
                "description": "Perplexity's advanced reasoning model.",
                "context_length": 127000,
            },
        ]

    async def fetch_clod_models(self) -> list[dict]:
        """Fetch available models from the Clod.io API."""
        import os as _os
        api_key = self._providers.get("clod", {}).get("api_key", "") or _os.environ.get("CLOD_API_KEY", "") or settings.clod_api_key
        if not api_key:
            logger.warning("No Clod.io API key configured — cannot fetch model list.")
            return []
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    "https://api.clod.io/v1/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                response.raise_for_status()
                data = response.json()
                models = []
                for m in data.get("data", []):
                    models.append({
                        "id": m["id"],
                        "name": m.get("id", m["id"]),
                        "context_length": m.get("context_length", 0),
                        "description": m.get("description", ""),
                    })
                models.sort(key=lambda x: x["name"].lower())
                return models
        except Exception as e:
            logger.warning(f"Failed to fetch Clod.io models: {e}")
            return []

    async def fetch_groq_models(self) -> list[dict]:
        """Fetch available models from the Groq API."""
        import os as _os
        api_key = self._providers.get("groq", {}).get("api_key", "") or _os.environ.get("GROQ_API_KEY", "") or settings.groq_api_key
        if not api_key:
            logger.warning("No Groq API key configured — cannot fetch model list.")
            return []
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    "https://api.groq.com/openai/v1/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                response.raise_for_status()
                data = response.json()
                models = []
                for m in data.get("data", []):
                    # Filter out purely audio models or internal ones if necessary
                    models.append({
                        "id": m["id"],
                        "name": m.get("id", m["id"]),
                        "context_length": m.get("context_window", 0),
                        "description": m.get("description", ""),
                    })
                models.sort(key=lambda x: x["name"].lower())
                return models
        except Exception as e:
            logger.warning(f"Failed to fetch Groq models: {e}")
            return []

    async def fetch_anthropic_models(self) -> list[dict]:
        """Fetch available models from the Anthropic API.

        Filters out dated aliases (e.g. `claude-opus-4-5-20251101`) — only
        stable ids like `claude-opus-4-7` are returned, keeping the picker clean.
        """
        import os as _os
        import re as _re
        api_key = (
            self._providers.get("anthropic", {}).get("api_key", "")
            or _os.environ.get("ANTHROPIC_API_KEY", "")
            or settings.anthropic_api_key
        )
        if not api_key:
            logger.warning("No Anthropic API key configured — cannot fetch model list.")
            return []
        dated_suffix = _re.compile(r"-\d{8}$")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    "https://api.anthropic.com/v1/models",
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                    },
                )
                response.raise_for_status()
                data = response.json()
                models = []
                for m in data.get("data", []):
                    mid = m.get("id", "")
                    if not mid or dated_suffix.search(mid):
                        continue
                    models.append({
                        "id": mid,
                        "name": m.get("display_name") or mid,
                        "context_length": 200000,
                        "description": "",
                    })
                models.sort(key=lambda x: x["id"], reverse=True)
                return models
        except Exception as e:
            logger.warning(f"Failed to fetch Anthropic models: {e}")
            return []

    async def fetch_openai_models(self) -> list[dict]:
        """Fetch available chat-capable models from the OpenAI API."""
        import os as _os
        api_key = (
            self._providers.get("openai", {}).get("api_key", "")
            or _os.environ.get("OPENAI_API_KEY", "")
            or settings.openai_api_key
        )
        if not api_key:
            logger.warning("No OpenAI API key configured — cannot fetch model list.")
            return []
        # Skip non-chat model families (embeddings, tts, stt, moderation, image)
        skip_prefixes = (
            "text-embedding", "text-moderation", "omni-moderation",
            "whisper", "tts", "dall-e", "davinci", "babbage", "ada",
        )
        chat_prefixes = ("gpt-", "o1", "o3", "o4", "chatgpt")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    "https://api.openai.com/v1/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                response.raise_for_status()
                data = response.json()
                models = []
                for m in data.get("data", []):
                    mid = m.get("id", "")
                    if not mid or mid.startswith(skip_prefixes):
                        continue
                    if not mid.startswith(chat_prefixes):
                        continue
                    models.append({
                        "id": mid,
                        "name": mid,
                        "context_length": 0,
                        "description": "",
                    })
                models.sort(key=lambda x: x["id"])
                return models
        except Exception as e:
            logger.warning(f"Failed to fetch OpenAI models: {e}")
            return []

    async def fetch_nvidia_nim_models(self) -> list[dict]:
        """Fetch available models from the NVIDIA NIM API."""
        import os as _os
        api_key = (
            self._providers.get("nvidia_nim", {}).get("api_key", "")
            or _os.environ.get("NVIDIA_NIM_API_KEY", "")
            or settings.nvidia_nim_api_key
        )
        if not api_key:
            logger.warning("No NVIDIA NIM API key configured — cannot fetch model list.")
            return []
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    "https://integrate.api.nvidia.com/v1/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                response.raise_for_status()
                data = response.json()
                seen = set()
                models = []
                for m in data.get("data", []):
                    mid = m["id"]
                    if mid in seen:
                        continue
                    seen.add(mid)
                    models.append({
                        "id": mid,
                        "name": m.get("id", mid),
                        "context_length": m.get("context_window", 0),
                        "description": m.get("description", ""),
                    })
                models.sort(key=lambda x: x["name"].lower())
                return models
        except Exception as e:
            logger.warning(f"Failed to fetch NVIDIA NIM models: {e}")
            return []


# Global singleton
llm_registry = LLMRegistry()
