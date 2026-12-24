"""Saved agent settings reach the running agent without a restart."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.routes import agents as routes
from app.api.schemas import AgentUpdate
from app.core import agent_manager as mod

OLD = {"id": "a", "name": "Ink", "purpose_id": "small", "llm_model": "m"}


@pytest.fixture
def manager(monkeypatch):
    m = mod.AgentManager()
    m._running_agents["a"] = {"shell": "old", "config": dict(OLD), "status": "running"}
    monkeypatch.setattr(mod, "build_agent_shell", lambda config: f"shell for {config['purpose_id']}")
    return m


def test_refresh_replaces_settings_and_shell(manager):
    assert asyncio.run(manager.refresh_agent({**OLD, "purpose_id": "qwen4"})) is True
    assert manager.get_info("a")["purpose_id"] == "qwen4"
    assert manager.get_shell("a") == "shell for qwen4"
    assert manager.is_running("a")


def test_refresh_does_not_start_a_stopped_agent(manager):
    assert asyncio.run(manager.refresh_agent({**OLD, "id": "b"})) is False
    assert not manager.is_running("b")


def test_settings_that_cannot_be_built_leave_the_agent_running(manager, monkeypatch):
    def broken(config):
        raise RuntimeError("no such provider")

    monkeypatch.setattr(mod, "build_agent_shell", broken)
    assert asyncio.run(manager.refresh_agent({**OLD, "purpose_id": "bad"})) is False
    assert manager.get_info("a")["purpose_id"] == "small"
    assert manager.get_shell("a") == "old"


def test_saving_an_agent_applies_its_purpose(manager, monkeypatch):
    row = SimpleNamespace(id="a", purpose_id="small", execution_profile="standard", capabilities=None)
    db = SimpleNamespace(get=AsyncMock(return_value=row), flush=AsyncMock(), refresh=AsyncMock())
    monkeypatch.setattr(manager, "config_of", lambda agent: {**OLD, "purpose_id": agent.purpose_id})
    monkeypatch.setattr(routes, "agent_manager", manager)
    monkeypatch.setattr(routes, "record_audit", AsyncMock())
    monkeypatch.setattr(routes.AgentResponse, "model_validate", lambda agent: agent)

    asyncio.run(routes.update_agent(
        SimpleNamespace(client=None), "a", AgentUpdate(purpose_id="qwen4"), db, SimpleNamespace(id="u")))
    assert manager.get_info("a")["purpose_id"] == "qwen4"
    assert manager.get_shell("a") == "shell for qwen4"
