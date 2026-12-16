"""S1.7: hybrid search, settings, trimming and speech defaults. No database."""

from types import SimpleNamespace

import os
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.core import memory_service as ms
from app.core.memory_extraction import explicit_fact, wants_critical
from app.core.system_settings import SystemSettings, sys_settings
from app.core.token_guard import estimate_messages_tokens, trim_messages_to_fit


def _db(vectors):
    rows = [SimpleNamespace(memory_id=k, vector=str(v)) for k, v in vectors.items()]

    class Db:
        async def execute(self, _stmt):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

    return Db()


@pytest.mark.parametrize("mode,first", [("hybrid", "code"), ("semantic", "near"), ("keyword", "code")])
async def test_search_modes(monkeypatch, mode, first):
    """Vectors blur exact names and numbers; keywords bring them back."""
    texts = {"near": "Invoice from the plumber", "code": "Invoice 4471 from Acme", "far": "User likes tea"}
    memories = [SimpleNamespace(id=k, content=t, embedding=None, importance_score=0.5, decay_score=0.5)
                for k, t in texts.items()]

    async def embed(_text, kind="document"):
        return [1.0, 0.0]

    monkeypatch.setattr(ms.embedding_service, "aembed", embed)
    monkeypatch.setattr(ms.embedding_service, "mode", lambda: "local")
    monkeypatch.setitem(sys_settings._overrides, "memory_search_mode", mode)
    db = _db({"near": [0.80, 0.60], "code": [0.78, 0.626], "far": [0.2, 0.98]})
    ranked = [m.id for _, m in await ms.score_memories(db, "Where is invoice 4471?", memories)]
    assert ranked[0] == first and len(ranked) == 3


@pytest.mark.parametrize("value,expected", [
    (False, False), ("false", False), ("False", False), ("0", False), ("", False), (True, True), ("true", True), (1, True),
])
def test_boolean_settings(value, expected):
    s = SystemSettings()
    s._overrides["memory_auto_delete_enabled"] = value
    assert s.get("memory_auto_delete_enabled") is expected


def test_safe_defaults():
    s = SystemSettings()
    assert s.get("memory_auto_delete_enabled") is False
    assert s.get("background_max_defer_minutes") == 30
    assert s.get("background_interrupt_inference") is False


def test_native_speech_services_default_to_loopback():
    from app.config import Settings

    host = "host.docker.internal" if os.path.exists("/.dockerenv") else "127.0.0.1"  # this Mac, from a container
    for key in ("whisper_local_url", "kokoro_local_url", "xtts_local_url"):
        assert Settings.model_fields[key].default.startswith(f"http://{host}:")


@pytest.mark.parametrize("message,critical", [
    ("Always remember that I'm allergic to peanuts", True),
    ("hey sutra, never forget my blood type is O negative", True),
    ("Remember that I like tea", False),
    ("I always remember that day", False),
])
def test_critical_requests(message, critical):
    assert wants_critical(message) is critical
    assert bool(explicit_fact(message)) is (critical or message.startswith("Remember"))


def test_trimming_keeps_the_question_and_tool_results():
    question = HumanMessage("[Context] allergic to peanuts [/Context] Can I eat this?")
    call = AIMessage("", tool_calls=[{"name": "t", "args": {}, "id": "1"}])
    result = ToolMessage("label text", tool_call_id="1")
    history = [m for i in range(30) for m in (HumanMessage(f"q{i} " * 40), AIMessage(f"a{i} " * 40))]
    messages = [SystemMessage("prompt"), *history, question, call, result]
    trimmed = trim_messages_to_fit(messages, 400)
    assert trimmed[-3:] == [question, call, result] and trimmed[0].content == "prompt"
    assert estimate_messages_tokens(trimmed) <= 400
