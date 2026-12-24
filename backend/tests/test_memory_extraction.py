"""S1.3/S1.4: what gets remembered, scored and kept in the prompt. No database."""

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app.core import embeddings as emb_mod
from app.core import local_embeddings as local_mod
from app.core import memory_service as ms
from app.core import priority
from app.core.conversation_window import _older_count
from app.core.embeddings import embedding_service, same_vector_space
from app.core.execution_profile import profile_scope
from app.core.local_embeddings import LocalEmbedder
from app.core.memory_extraction import explicit_fact, parse_facts
from app.core.orchestrator import Orchestrator
from app.core.priority import PriorityGate, background_scope


@pytest.mark.parametrize("message,fact", [
    ("Remember that my dentist is Dr. Rao", "my dentist is Dr. Rao"),
    ("Please remember this: the wifi password is on the fridge", "the wifi password is on the fridge"),
    ("hey, don’t forget my sister's birthday is 4 May", "my sister's birthday is 4 May"),
    ("Remember I prefer aisle seats", "I prefer aisle seats"),
    ("Do you remember my dentist's name?", None),
    ("Remember that my dentist is Dr. Rao?", None),
    ("Remember to call the plumber", None),
    ("I remember that day well", None),
    ("remember this", None),
    ("What's on my calendar today?", None),
])
def test_explicit_remember_requests(message, fact):
    assert explicit_fact(message) == fact


def test_parse_facts():
    assert parse_facts('Sure: ["User lives in Pune [India]", "short"] ok', 2) == ["User lives in Pune [India]"]
    assert parse_facts("<think>[x]</think>[]", 2) == []
    with pytest.raises(ValueError):
        parse_facts("nothing to add", 2)


def test_window_moves_in_steps():
    older = [_older_count(total, 20) for total in range(21, 43)]
    assert set(older) == {10, 20, 30}
    assert older == sorted(older)
    assert all(total - o <= 20 for total, o in zip(range(21, 43), older))


def test_prompt_prefix_is_stable_and_append_only():
    o = Orchestrator()
    history, previous = [{"role": "system", "content": "[Summary] earlier"}], None
    for turn in range(20):
        msgs = o._build_messages(f"q{turn}", history, f"memory {turn}")
        head = [m.content for m in msgs[:-1]]
        if previous is not None:
            assert head[: len(previous)] == previous
        previous = head
        history += [{"role": "user", "content": f"q{turn}"}, {"role": "assistant", "content": "a"}]
    assert "[Summary] earlier" in previous[0]
    assert msgs[-1].content.endswith("q19") and "memory 19" in msgs[-1].content


# ── Vectors ──────────────────────────────────────────────────────────────────


def test_vectors_from_different_models_are_never_compared():
    local, v768, v1536 = "local:nomic-embed-text-v1.5", [0.1] * 768, [0.1] * 1536
    assert same_vector_space(v768, local, v768, local)
    assert not same_vector_space(v768, local, v768)          # legacy Ollama vector, same size
    assert not same_vector_space(v768, local, v1536)
    assert same_vector_space(v1536, "openai:text-embedding-3-small", v1536)


def test_private_turns_use_the_local_embedder(monkeypatch):
    from app.config import settings
    from app.core.system_settings import sys_settings

    monkeypatch.setattr(settings, "embedding_provider", "auto")  # not the machine's .env
    monkeypatch.setattr(sys_settings, "get", lambda k, _g=sys_settings.get: "auto" if k == "embedding_provider" else _g(k))
    assert embedding_service.mode() == "auto"
    with profile_scope(True):
        assert embedding_service.mode() == "local"


async def test_memory_pressure_skips_query_embedding(monkeypatch):
    async def fail(*_a, **_k):
        raise AssertionError("must not embed")

    monkeypatch.setattr(emb_mod.local_embedder, "embed", fail)
    monkeypatch.setattr(emb_mod, "memory_pressure_level", lambda: 4)
    with profile_scope(True):
        assert await embedding_service.aembed("q", kind="query") is None


async def _embedder(handler):
    e = LocalEmbedder()
    e._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    e._client_loop = asyncio.get_running_loop()
    return e


async def test_local_embedder_prefixes_orders_and_backs_off(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "local_embedding_document_prefix", "search_document: ")
    monkeypatch.setattr(settings, "local_embedding_query_prefix", "search_query: ")
    calls = []

    def ok(request):
        calls.append(json.loads(request.content)["input"])
        return httpx.Response(200, json={"data": [{"index": 1, "embedding": [2.0]}, {"index": 0, "embedding": [1.0]}]})

    e = await _embedder(ok)
    assert await e.embed(["a", "b"], "document", 1) == [[1.0], [2.0]]
    assert calls[0] == ["search_document: a", "search_document: b"]

    hits = []

    def down(request):
        hits.append(1)
        return httpx.Response(503)

    e = await _embedder(down)
    assert await e.embed(["a"], "query", 1) is None
    assert await e.embed(["a"], "query", 1) is None
    assert len(hits) == 1  # no retry storm


async def test_local_embedder_respects_the_deadline():
    async def slow(request):
        await asyncio.sleep(2)

    e = await _embedder(slow)
    started = asyncio.get_running_loop().time()
    assert await e.embed(["a"], "query", 0.05) is None
    assert asyncio.get_running_loop().time() - started < 0.5


async def test_embedder_says_which_model_it_is(monkeypatch):
    """After an update of macOS the vectors are others; they must not be compared with the old ones."""
    monkeypatch.setattr(local_mod.settings, "local_embedding_model", "macos")
    served = ["macos-1", "macos-2", "something else"]
    e = await _embedder(lambda _r: httpx.Response(200, json={"model": served[0], "data": [{"index": 0, "embedding": [1.0]}]}))
    seen = [e.identity]
    while served:
        await e.embed(["a"], "query", 1)
        seen.append(e.identity)
        served.pop(0)
    assert seen == ["local:macos", "local:macos-1", "local:macos-2", "local:macos"]


async def test_what_fits_counts_more_than_what_is_new(monkeypatch):
    """With the earlier weights, a new memory came before an old one that answers the question."""
    now = datetime.now(timezone.utc)

    def mem(i, text, days, importance=0.5):
        return SimpleNamespace(id=i, content=text, embedding=None, importance_score=importance, created_at=now - timedelta(days=days))

    memories = [mem("fits", "User is vegetarian", 200), mem("new", "User asked about trains", 0, 0.9),
                mem("old", "User's favourite colour is teal", 100), mem("newer", "User's favourite colour is green", 1)]
    vectors = {"fits": [1.0, 0.0], "new": [0.5, 0.866], "old": [0.0, 1.0], "newer": [0.0, 1.0]}
    rows = [SimpleNamespace(memory_id=k, vector=json.dumps(v)) for k, v in vectors.items()]
    asked = [[1.0, 0.0]]

    class Db:
        async def execute(self, _stmt):
            return SimpleNamespace(all=lambda: rows)

    async def embed(_text, kind="document"):
        return asked[0]

    monkeypatch.setattr(ms.embedding_service, "aembed", embed)
    monkeypatch.setattr(ms.embedding_service, "mode", lambda: "local")
    assert (await ms.score_memories(Db(), "Do I eat meat?", memories))[0][1].id == "fits"
    asked[0] = [0.0, 1.0]
    assert [m.id for _, m in await ms.score_memories(Db(), "What do I like best?", memories)][:2] == ["newer", "old"]


def test_origin_of_a_memory():
    when = datetime(2026, 12, 3, tzinfo=timezone.utc)
    assert ms.origin(SimpleNamespace(source="auto", created_at=when)) == "noted from a conversation, 3 Dec 2026"
    assert ms.origin(SimpleNamespace(source="user", created_at=when)) == "the user said so, 3 Dec 2026"


def test_pressure_is_asked_of_the_keeper_outside_macos(monkeypatch):
    monkeypatch.setattr(priority.sys, "platform", "linux")
    monkeypatch.setattr(priority, "_told", {"level": 1, "at": float("-inf"), "asked": float("-inf")})
    asked = []
    monkeypatch.setattr(priority, "_ask_keeper", lambda url: asked.append(url))
    from app.config import settings

    monkeypatch.setattr(settings, "model_keeper_url", "http://example.com")
    assert priority.memory_pressure_level() == 1 and asked == []  # only ever this machine
    monkeypatch.setattr(settings, "model_keeper_url", "http://127.0.0.1:8090")
    priority.memory_pressure_level(), priority.memory_pressure_level()
    assert asked == ["http://127.0.0.1:8090"]  # not more than every few seconds
    priority._told.update(level=4, at=time.monotonic())
    assert priority.memory_pressure_level() == 4
    priority._told.update(at=time.monotonic() - 61)
    assert priority.memory_pressure_level() == 1  # an old answer says nothing


async def test_fresh_memory_without_a_vector_is_not_buried(monkeypatch):
    def mem(i, text):
        return SimpleNamespace(id=i, content=text, embedding=None, importance_score=0.5, created_at=None)

    memories = [mem("a", "User likes tea"), mem("b", "The car is blue"), mem("c", "Dentist is Dr. Rao")]
    rows = [SimpleNamespace(memory_id="a", vector="[1.0, 0.0]"), SimpleNamespace(memory_id="b", vector="[0.6, 0.8]")]

    class Db:
        async def execute(self, _stmt):
            return SimpleNamespace(all=lambda: rows)

    async def embed(_text, kind="document"):
        return [0.8, 0.6]

    monkeypatch.setattr(ms.embedding_service, "aembed", embed)
    monkeypatch.setattr(ms.embedding_service, "mode", lambda: "local")
    ranked = await ms.score_memories(Db(), "Who is my dentist?", memories)
    assert {m.id for _, m in ranked[:2]} == {"b", "c"}


# ── Priority ─────────────────────────────────────────────────────────────────


async def test_gate_tracks_and_preempts():
    gate, stops = PriorityGate(), []
    gate.on_foreground(lambda: stops.append(1))
    with gate.turn():
        assert gate.idle_seconds() == 0 and stops == [1]
        with gate.turn():  # ask_agent inside a turn
            pass
        assert gate.active == 1
        assert not await gate.wait_for_quiet(0.01, max_wait=0.15)
    assert await gate.wait_for_quiet(0.01, max_wait=1)
    with background_scope(), gate.turn():
        assert (gate.active, gate.background_runs) == (0, 1)
