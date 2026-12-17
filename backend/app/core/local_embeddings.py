"""Client for a local embedding server (OpenAI-compatible).

Sutra neither downloads the model nor starts the server; see scripts/meaning_server
(macOS's own models) and scripts/local-embeddings.sh (a GGUF file). If it isn't there, callers get None and use
keyword matching.
"""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

_RETRY_AFTER_SECONDS = 30.0
_MAX_CHARS = 6000  # about 1,500 tokens; the model reads at most 2,048


class LocalEmbedder:
    def __init__(self):
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._down_until = 0.0
        self.dim: int | None = None
        self._served = ""

    @property
    def identity(self) -> str:
        """Names the vector space. Vectors are only compared within one.

        A server may say more precisely which one it is ("macos" -> "macos-5C45D94E-1-1-1"). After an
        update of macOS that changes, and memories get new vectors instead of wrong matches.
        """
        served = self._served if self._served.startswith(f"{settings.local_embedding_model}-") else ""
        return f"local:{served or settings.local_embedding_model}"[:100]

    def _http(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is None or self._client_loop is not loop:
            self._client, self._client_loop = httpx.AsyncClient(), loop
        return self._client

    async def embed(self, texts: list[str], kind: str, timeout: float) -> list[list[float]] | None:
        """Embed documents or a query; None if the server can't answer in time."""
        from app.core.execution_profile import is_local_url

        if not texts:
            return []
        if time.monotonic() < self._down_until:
            return None
        if not is_local_url(settings.local_embedding_url):
            logger.error("LOCAL_EMBEDDING_URL is not on this machine; not using it")
            return None
        prefix = (
            settings.local_embedding_query_prefix if kind == "query" else settings.local_embedding_document_prefix
        )
        try:
            # wait_for bounds the whole call; httpx timeouts are per read.
            resp = await asyncio.wait_for(
                self._http().post(
                    f"{settings.local_embedding_url.rstrip('/')}/embeddings",
                    json={
                        "model": settings.local_embedding_model,
                        "input": [prefix + t[:_MAX_CHARS] for t in texts],
                    },
                    timeout=timeout,
                ),
                timeout,
            )
            resp.raise_for_status()
            answer = resp.json()
            data = sorted(answer["data"], key=lambda d: d["index"])
            vectors = [d["embedding"] for d in data]
            if len(vectors) != len(texts) or len({len(v) for v in vectors}) != 1:
                raise ValueError("unexpected embedding response")
        except Exception as e:
            slow = isinstance(e, (asyncio.TimeoutError, httpx.TimeoutException))
            # One slow query says little; a refused connection won't fix itself soon.
            self._down_until = time.monotonic() + (2.0 if slow else _RETRY_AFTER_SECONDS)
            logger.info("Local embeddings unavailable (%s); using keyword matching", type(e).__name__)
            return None
        self.dim, self._served = len(vectors[0]), str(answer.get("model") or "")
        return vectors


local_embedder = LocalEmbedder()
