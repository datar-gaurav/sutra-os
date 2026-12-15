"""Per-model Ollama options and context-window discovery."""

import json
from unittest.mock import MagicMock, patch

import pytest

from app.config import settings
from app.core import ollama_options
from app.core.llm_registry import llm_registry
from app.core.token_guard import CONTEXT_SAFETY_MARGIN, DEFAULT_CONTEXT_WINDOW, get_context_limit

INKLING = "hf.co/ISTA-DASLab/Inkling-2-Mini-GSQ-RCO-GGUF"


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(settings, "ollama_model_options", "")
    ollama_options._native_ctx_cache.clear()
    ollama_options._parsed_raw = None
    yield
    ollama_options._native_ctx_cache.clear()
    ollama_options._parsed_raw = None


def _set_options(monkeypatch, data):
    monkeypatch.setattr(settings, "ollama_model_options", json.dumps(data))


def _show_response(context_length):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"model_info": {"inkling.context_length": context_length}}
    return resp


class TestModelOptions:
    def test_defaults_when_unconfigured(self):
        assert ollama_options.model_options("qwen3:4b") == {"num_ctx": None, "keep_alive": "1m"}

    def test_untagged_key_matches_any_tag(self, monkeypatch):
        _set_options(monkeypatch, {INKLING: {"num_ctx": 32768, "keep_alive": "30m"}})
        opts = ollama_options.model_options(f"{INKLING}:IQ3_S")
        assert opts == {"num_ctx": 32768, "keep_alive": "30m"}

    def test_exact_tag_overrides_base(self, monkeypatch):
        _set_options(
            monkeypatch,
            {INKLING: {"num_ctx": 32768, "keep_alive": "30m"}, f"{INKLING}:IQ2_S": {"num_ctx": 8192}},
        )
        opts = ollama_options.model_options(f"{INKLING}:IQ2_S")
        assert opts == {"num_ctx": 8192, "keep_alive": "30m"}

    def test_invalid_json_is_ignored(self, monkeypatch):
        monkeypatch.setattr(settings, "ollama_model_options", "{not json")
        assert ollama_options.model_options("qwen3:4b")["num_ctx"] is None

    def test_bad_num_ctx_is_ignored(self, monkeypatch):
        _set_options(monkeypatch, {"qwen3:4b": {"num_ctx": "lots"}})
        assert ollama_options.model_options("qwen3:4b")["num_ctx"] is None


class TestContextLimit:
    def test_configured_num_ctx_drives_limit(self, monkeypatch):
        _set_options(monkeypatch, {INKLING: {"num_ctx": 65536}})
        with patch.object(ollama_options.httpx, "post", return_value=_show_response(1_048_576)):
            limit = get_context_limit("ollama", f"{INKLING}:IQ3_S")
        assert limit == int(65536 * CONTEXT_SAFETY_MARGIN)

    def test_native_length_caps_window(self):
        with patch.object(ollama_options.httpx, "post", return_value=_show_response(2048)):
            limit = get_context_limit("ollama", "tinyllama:latest")
        assert limit == int(2048 * CONTEXT_SAFETY_MARGIN)

    def test_ollama_unreachable_falls_back_and_caches(self):
        with patch.object(ollama_options.httpx, "post", side_effect=ConnectionError) as post:
            first = get_context_limit("ollama", "qwen3:4b")
            second = get_context_limit("ollama", "qwen3:4b")
        assert first == second == int(DEFAULT_CONTEXT_WINDOW * CONTEXT_SAFETY_MARGIN)
        assert post.call_count == 1

    def test_non_ollama_providers_unchanged(self):
        with patch.object(ollama_options.httpx, "post") as post:
            get_context_limit("openai", "gpt-4o")
        post.assert_not_called()


class TestChatModel:
    def test_overrides_reach_chat_ollama(self, monkeypatch):
        _set_options(monkeypatch, {INKLING: {"num_ctx": 32768, "keep_alive": "30m"}})
        llm = llm_registry.get_chat_model("ollama", f"{INKLING}:IQ3_S")
        assert llm.num_ctx == 32768
        assert llm.keep_alive == "30m"

    def test_unconfigured_model_keeps_previous_behaviour(self):
        llm = llm_registry.get_chat_model("ollama", "qwen3:4b")
        assert llm.num_ctx is None
        assert llm.keep_alive == "1m"
