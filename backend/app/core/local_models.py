"""Whether a local model has to be loaded first, so that a wait can be explained.

Asks scripts/model_keeper.py, if the model's address is behind one. Anything else
counts as ready: then nothing is said, and the request shows whether it works.
"""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from app.core.execution_profile import is_local_url
from app.core.llm_registry import llm_registry

STARTING = "Starting the local model"


async def must_start(provider: str) -> bool:
    url = llm_registry.base_url(provider)
    parts = urlsplit(url or "")
    name = parts.path.strip("/").split("/")[0]
    if not name or name.startswith("v") or not is_local_url(url):
        return False
    try:
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            told = (await client.get(f"{parts.scheme}://{parts.netloc}/status")).json()
        return told["models"][name]["state"] in ("stopped", "starting")
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return False
