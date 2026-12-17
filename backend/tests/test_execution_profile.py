"""S1.1: the private_local profile keeps a turn's data on this machine."""

import asyncio
import re
import socket
from pathlib import Path

import httpx
import pytest
from langchain_core.tools import tool

from app.agents import factory
from app.core import execution_profile as ep
from app.core import llm_registry as reg_mod
from app.core.execution_profile import PrivacyViolation, profile_scope
from app.core.llm_registry import LLMRegistry

PRIVATE = {"id": "p", "execution_profile": "private_local", "enabled_tools": []}
STANDARD = {"id": "s", "execution_profile": "standard", "enabled_tools": []}


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    r = LLMRegistry()
    r.register_provider("local", "openai_compatible", "k", "http://127.0.0.1:1/v1")
    r.register_provider("remote", "openai_compatible", "k", "https://llm.example.com/v1")
    r.register_provider("groq", "groq", "dummy")
    monkeypatch.setattr(reg_mod, "llm_registry", r)
    monkeypatch.setattr(factory, "llm_registry", r)
    return r


# ── Models ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("provider,model,local", [
    ("local", "m", True),
    ("remote", "m", False),
    ("groq", "llama", False),
    ("claude_code", "sonnet", False),
    ("ollama", "qwen3:4b", True),
    ("ollama", "gpt-oss:120b-cloud", False),
    ("unknown", "m", False),
])
def test_model_locality(provider, model, local, monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434")
    assert ep.model_is_local(provider, model) is local


def test_registry_refuses_cloud_models_only_when_private(registry):
    assert registry.get_chat_model("groq", "llama")
    with profile_scope(True):
        assert registry.get_chat_model("local", "m")
        with pytest.raises(PrivacyViolation):
            registry.get_chat_model("groq", "llama")


def _cfg(base, **kw):
    return {**base, "llm_provider": "local", "llm_model": "m", **kw}


def test_no_hidden_fallback_chain():
    """The orchestrator moves to another model and says so (test_model_choice.py)."""
    cfg = {"fallback_provider": "groq", "fallback_model": "llama"}
    assert not hasattr(factory.build_agent_shell(_cfg(STANDARD, **cfg)).llm, "fallbacks")
    assert not hasattr(factory.build_agent_shell(_cfg(PRIVATE, **cfg)).llm, "fallbacks")


def test_private_agent_on_cloud_model_does_not_start():
    with pytest.raises(PrivacyViolation):
        factory.build_agent_shell({**PRIVATE, "llm_provider": "groq", "llm_model": "llama"})


def test_delegation_to_cloud_agent_is_refused():
    shell = factory.build_agent_shell({**STANDARD, "llm_provider": "groq", "llm_model": "llama"})
    with profile_scope(True), pytest.raises(PrivacyViolation):
        factory.build_executor_for_turn(shell)


async def test_smart_router_skips_cloud_slots(monkeypatch):
    from app.core import smart_router

    class Purpose:
        name = "p"

        def __init__(self, slots):
            self.slots = slots

        def get_slots(self):
            return self.slots

    class Db:
        def __init__(self, *slots):
            self.purpose = Purpose([{"provider": p, "model": "m"} for p in slots])

        async def get(self, *_a):
            return self.purpose

    async def capacity(*_a, **_k):
        return True, ""

    monkeypatch.setattr(smart_router, "check_capacity", capacity)
    assert (await smart_router.resolve_model("x", 1, Db("groq", "local")))[0] == "groq"
    with profile_scope(True):
        assert (await smart_router.resolve_model("x", 1, Db("groq", "codex", "local")))[0] == "local"
        with pytest.raises(smart_router.SmartRouterError, match="not local"):
            await smart_router.resolve_model("x", 1, Db("groq"))


# ── Scope ────────────────────────────────────────────────────────────────────


async def test_scope_follows_tasks_and_never_loosens():
    async def child():
        return ep.is_private()

    assert not ep.is_private()
    with profile_scope(True):
        with profile_scope(False):
            assert ep.is_private()
        assert await asyncio.create_task(child())
        assert await asyncio.to_thread(ep.is_private)
    assert not ep.is_private()


def test_unknown_system_profile_fails_closed(monkeypatch):
    from app.core.system_settings import sys_settings

    monkeypatch.setitem(sys_settings._overrides, "execution_profile", "private-local")
    assert ep.is_private() and ep.agent_is_private(STANDARD)


def test_every_agent_config_carries_the_profile():
    """A config dict without it would silently run a private agent as standard."""
    root = Path(factory.__file__).parents[1]
    for path in root.rglob("*.py"):
        src = path.read_text()
        dicts = len(re.findall(r'"fallback_model": agent\.fallback_model', src))
        assert src.count('"execution_profile": agent.execution_profile') >= dicts, path


# ── Capabilities ─────────────────────────────────────────────────────────────


def test_default_tools():
    ids = ["search_memory", "ask_agent", "send_email", "run_shell_command", "brand_new_tool"]
    assert ep.allowed_tool_ids(ids, STANDARD) == ids
    assert ep.allowed_tool_ids(ids, PRIVATE) == ["search_memory"]


def test_ask_agent_is_not_injected_without_delegation(monkeypatch):
    seen = {}

    def fake_tools(ids, agent_id=None):
        seen["ids"] = ids
        return []

    monkeypatch.setattr(factory, "get_tools_by_ids", fake_tools)
    for cfg, expected in [
        (STANDARD, ["ask_agent"]),
        ({**STANDARD, "capabilities": {"agent_delegation": False}}, []),
        (PRIVATE, []),
        ({**PRIVATE, "capabilities": {"agent_delegation": True}}, ["ask_agent"]),
    ]:
        shell = factory.build_agent_shell(_cfg(cfg))
        with profile_scope(ep.agent_is_private(cfg), cfg):
            factory.build_executor_for_turn(shell)
        assert seen["ids"] == expected


@pytest.mark.parametrize("transport,url,capability", [
    ("streamable_http", "http://localhost:9/mcp", "local_mcp"),
    ("streamable_http", "https://mcp.example.com", "external_network"),
    ("stdio", None, "stdio_mcp"),
    (None, None, "external_network"),
])
def test_mcp_tools_rank_by_server_location(monkeypatch, transport, url, capability):
    from app.core.mcp_manager import mcp_manager

    monkeypatch.setattr(mcp_manager, "server_location", lambda _id: (transport, url))
    assert ep.tool_capability("mcp_abc_do") == capability


def test_called_agent_cannot_exceed_its_caller():
    helper = {**PRIVATE, "capabilities": {"external_network": True}}
    assert ep.capability_granted(helper, "external_network")
    with profile_scope(True, PRIVATE):
        assert not ep.capability_granted(helper, "external_network")


async def test_tool_rechecks_when_it_runs(monkeypatch):
    @tool
    def send_email(to: str) -> str:
        """Send."""
        return "sent"

    cfg = {**PRIVATE, "capabilities": {"external_network": True}}
    [guarded] = ep.guard_tools([send_email], cfg)
    assert await guarded.ainvoke({"to": "x"}) == "sent"
    cfg["capabilities"] = {}
    assert "not permitted" in await guarded.ainvoke({"to": "x"})


# ── Network backstop ─────────────────────────────────────────────────────────


@pytest.fixture
def guard():
    ep.install_network_guard()


@pytest.mark.parametrize("host,ok", [
    ("localhost", True), ("127.0.0.1", True), ("::1", True), ("host.docker.internal", True),
    ("mlflow", True), ("api.openai.com", False), ("192.168.1.5", False),
    ("localhost.evil.com", False), ("", False),
])
def test_local_hosts(host, ok):
    assert ep.is_local_host(host) is ok


async def test_http_clients_are_blocked(guard):
    import aiohttp
    import requests

    with profile_scope(True):
        async with httpx.AsyncClient() as c:
            with pytest.raises(PrivacyViolation):
                await c.get("https://api.openai.com/v1/models")
        with pytest.raises(PrivacyViolation):
            httpx.get("https://api.groq.com")
        with pytest.raises(PrivacyViolation):
            requests.get("https://example.com", timeout=1)
        async with aiohttp.ClientSession() as s:
            with pytest.raises(PrivacyViolation):
                await s.get("https://example.com")


def test_raw_sockets_to_public_addresses_are_blocked(guard):
    with profile_scope(True), socket.socket() as s, pytest.raises(PrivacyViolation):
        s.connect(("8.8.8.8", 443))


@pytest.mark.parametrize("failure", ["refused", "timeout", "503"])
async def test_local_model_failure_is_visible_and_never_leaves(guard, registry, failure):
    """Connection refused, timeout and 503 all surface; nothing goes to the cloud."""
    async def handle(reader, writer):
        await reader.read(1024)
        if failure == "503":
            writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        else:
            await asyncio.sleep(1)
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    if failure == "refused":
        server.close()
    registry.register_provider("down", "openai_compatible", "k", f"http://127.0.0.1:{port}/v1")
    cfg = {**PRIVATE, "llm_provider": "down", "llm_model": "m",
           "fallback_provider": "groq", "fallback_model": "llama"}
    before = dict(ep.blocked_counts)
    with profile_scope(True, cfg):
        llm = factory.build_agent_shell(cfg).llm
        llm.max_retries = 0
        with pytest.raises(Exception) as err:
            await asyncio.wait_for(llm.bind(timeout=0.2).ainvoke("hi"), 8)
    assert not isinstance(err.value, PrivacyViolation)
    assert ep.blocked_counts == before  # no cloud attempt was even made
    server.close()


# ── Speech, channels, tracing ────────────────────────────────────────────────


def test_speech_chains_are_local_only(monkeypatch):
    from app.core.voice_registry import VoiceRegistry

    v = VoiceRegistry()
    v.register_stt("whisper_local", "whisper_local", base_url="http://localhost:8081", priority=10)
    v.register_stt("groq_whisper", "groq_whisper", base_url="https://api.groq.com/openai/v1", priority=20)
    v.register_tts("openai_tts", "openai_tts", base_url="https://api.openai.com/v1", priority=10)
    assert v.get_stt_chain() == ["whisper_local", "groq_whisper"]
    with profile_scope(True):
        assert v.get_stt_chain("groq_whisper") == ["whisper_local"]
        assert v.get_tts_chain() == []


async def test_private_agent_refuses_outside_channels_and_remote_tracing(monkeypatch):
    from app.config import settings
    from app.core import orchestrator as om

    monkeypatch.setattr(om.agent_manager, "get_info", lambda _id: PRIVATE)
    reply = await om.orchestrator.route_message("p", "hi", reply_channel="Telegram")
    assert reply["error"] and "Telegram" in reply["output"]

    monkeypatch.setattr(settings, "mlflow_enabled", True)
    monkeypatch.setattr(settings, "mlflow_tracking_uri", "https://mlflow.example.com")
    chunks = [c async for c in om.orchestrator.stream_message("p", "hi")]
    assert chunks[0]["type"] == "error" and "MLflow" in chunks[0]["content"]


def test_workflow_agent_ids_are_found():
    from app.core.workflow_engine import _agent_ids_in

    definition = {"nodes": [{"data": {"agent_id": "a"}}, {"data": {"branches": [{"agentId": "b"}]}},
                            {"data": {"participant_agent_ids": ["c"]}}]}
    assert _agent_ids_in(definition) == {"a", "b", "c"}


@pytest.mark.parametrize("profile,sent", [("private_local", 0), ("standard", 1)])
async def test_private_agent_sends_no_online_notice(monkeypatch, profile, sent):
    from app.core import agent_manager as am
    from app.integrations import telegram_bot

    calls = []

    async def send(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(am, "build_agent_shell", lambda _c: object())
    monkeypatch.setattr(telegram_bot, "send_telegram_message", send)
    manager = am.AgentManager()
    result = await manager.start_agent({
        "id": f"notice-{profile}", "name": "A", "llm_model": "m", "execution_profile": profile,
        "telegram_enabled": True, "telegram_chat_id": "1", "online_notification_enabled": True,
    })
    await asyncio.sleep(0)
    am.watchdog.unregister(f"notice-{profile}")
    assert result["status"] == "running" and len(calls) == sent


async def test_refused_start_is_reported_as_a_refusal():
    from app.core.agent_manager import AgentManager

    result = await AgentManager().start_agent({
        "id": "cloud", "name": "C", "llm_provider": "groq", "llm_model": "m",
        "enabled_tools": [], "execution_profile": "private_local",
    })
    assert result["status"] == "error" and result["refused"]
