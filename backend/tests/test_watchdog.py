"""The watchdog restarts an agent whose turn hangs, and leaves an idle one alone."""

import logging
import time

import pytest

from app.core import watchdog as wd
from app.core.system_settings import sys_settings

pytestmark = pytest.mark.asyncio


class Agents:
    def __init__(self, dog):
        self.dog, self.restarted = dog, []

    def get_running_agents(self):
        return ["a"]

    def get_info(self, agent_id):
        return {"id": agent_id, "name": "A"}

    async def restart_agent(self, config):
        self.restarted.append(config["id"])
        self.dog.unregister("a")
        self.dog.register("a")
        return {"status": "running"}


async def test_idle_is_fine_and_stuck_is_not(monkeypatch, caplog):
    values = {"watchdog_check_interval": 60, "watchdog_timeout_multiplier": 3, "watchdog_max_restarts": 2}
    monkeypatch.setattr(sys_settings, "get", values.get)
    now = [time.monotonic()]
    monkeypatch.setattr(wd.time, "monotonic", lambda: now[0])
    dog = wd.AgentWatchdog()
    agents = Agents(dog)
    dog.register("a")
    now[0] += 86400
    with caplog.at_level(logging.WARNING):
        await dog._check_agents(agents)
        assert not agents.restarted and not caplog.records  # a day without a message
        with dog.turn("a") as alive:
            for _ in range(5):
                now[0] += 1700
                alive()
                await dog._check_agents(agents)
            assert not agents.restarted  # long, but at work
            for _ in range(10):
                now[0] += 1801
                await dog._check_agents(agents)
        assert agents.restarted == ["a", "a"]
        assert sum("Giving up" in r.message for r in caplog.records) == 1  # said once
        now[0] += 86400
        await dog._check_agents(agents)
        assert len(agents.restarted) == 2
