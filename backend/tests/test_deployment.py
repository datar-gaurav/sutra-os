"""The start-up check notices every hole, and an installation can't be opened by accident."""

import asyncio
import contextlib
import socket
import subprocess

import httpx
import pytest

from app.config import settings
from app.core import deployment, scheduled_jobs
from app.core import execution_profile as ep
from app.core.deployment import NetworkProtectionError
from app.core.execution_profile import PrivacyViolation
from app.core.scheduled_jobs import Scheduler, needs_network, stays_local
from app.core.system_settings import sys_settings


@pytest.fixture
def locked(monkeypatch):
    ep.install_network_guard()
    monkeypatch.setattr(ep, "_locked", True)
    monkeypatch.setattr(ep, "blocked_counts", {})


@pytest.fixture
def undecided(monkeypatch):
    monkeypatch.setattr(ep, "_locked", False)
    monkeypatch.setattr(sys_settings, "_loaded", True)
    monkeypatch.setattr(sys_settings, "_overrides", {})
    monkeypatch.setattr(settings, "deployment_profile", "")

    async def agents(db, ids=None):
        return agents.private
    agents.private = False
    monkeypatch.setattr(ep, "agents_are_private", agents)
    return agents


async def test_protection_holds_and_the_check_leaves_no_incidents(locked):
    await deployment.verify()
    assert ep.blocked_counts == {}


@pytest.mark.parametrize("way", list(deployment._WAYS_OUT))
async def test_each_hole_is_noticed(locked, monkeypatch, way):
    async def gets_out():
        return None
    monkeypatch.setitem(deployment._WAYS_OUT, way, gets_out)
    with pytest.raises(NetworkProtectionError, match="was not blocked"):
        await deployment.verify()


async def test_missing_hook_is_noticed(locked, monkeypatch):
    """The real attempts, with the guard off for DNS and programs. Names ending in .invalid don't exist."""
    monkeypatch.setattr(ep, "_LOOKUP_EVENTS", frozenset())
    monkeypatch.setattr(ep, "_AUDITED", frozenset())
    monkeypatch.setattr(deployment, "_WAYS_OUT", {k: deployment._WAYS_OUT[k] for k in ("a DNS lookup", "starting another program")})
    with pytest.raises(NetworkProtectionError) as e:
        await deployment.verify()
    assert "DNS lookup was not blocked" in str(e.value) and "another program was not blocked" in str(e.value)


async def test_without_a_private_profile_the_check_fails(undecided):
    with pytest.raises(NetworkProtectionError):
        await deployment.verify()


@pytest.mark.parametrize("value,private", [
    ("connected", False), (" Connected ", False), ("private_local", True), ("conected", True), ("off", True)])
async def test_explicit_choice(undecided, monkeypatch, value, private):
    monkeypatch.setattr(settings, "deployment_profile", value)
    assert await deployment.establish(None) is private
    assert ep.deployment_locked() is private


async def test_not_set(undecided):
    assert await deployment.establish(None) is False
    undecided.private = True
    assert await deployment.establish(None) is True
    assert ep.system_profile() == ep.PRIVATE_LOCAL


async def test_unreadable_settings_stop_the_start(undecided, monkeypatch):
    monkeypatch.setattr(sys_settings, "_loaded", False)
    with pytest.raises(NetworkProtectionError, match="couldn't be read"):
        await deployment.establish(None)


async def test_private_system_setting_wins_over_connected(undecided, monkeypatch):
    monkeypatch.setattr(settings, "deployment_profile", "connected")
    monkeypatch.setattr(sys_settings, "_overrides", {"execution_profile": "private_local"})
    assert await deployment.establish(None) is True


async def test_settings_page_cannot_open_a_private_deployment(locked):
    with pytest.raises(ValueError, match="can't be changed here"):
        await sys_settings._check_profile("standard")


async def test_settings_page_refuses_a_protection_that_does_not_work(undecided, monkeypatch):
    async def broken():
        raise NetworkProtectionError("no")
    monkeypatch.setattr(deployment, "verify", broken)
    with pytest.raises(ValueError):
        await sys_settings._check_profile("private_local")
    assert sys_settings._overrides == {}


# ── What is refused, what isn't ──────────────────────────────────────────────


@pytest.mark.parametrize("address", ["8.8.8.8", "192.168.1.5", "10.0.0.1", "169.254.1.1", "2606:4700::1"])
def test_only_this_machine_is_reachable(locked, address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family) as s, pytest.raises(PrivacyViolation):
        s.settimeout(0.1)
        s.connect((address, 9))


def test_looking_an_address_up_does_not_allow_it(locked):
    socket.getaddrinfo("192.0.2.7", 9)
    with socket.socket() as s, pytest.raises(PrivacyViolation):
        s.settimeout(0.1)
        s.connect(("192.0.2.7", 9))


def test_database_host_is_reachable(locked, monkeypatch):
    monkeypatch.setattr(settings, "database_url", "postgresql+asyncpg://u@db:5432/x")
    monkeypatch.setattr(ep, "_resolved", {"172.18.0.2"})
    ep._audit("socket.getaddrinfo", ("db", 5432))
    ep._audit("socket.connect", (None, ("172.18.0.2", 5432)))
    with pytest.raises(PrivacyViolation):
        ep._audit("socket.connect", (None, ("172.18.0.3", 5432)))


@pytest.mark.parametrize("argv,allowed", [
    (["git", "version"], True), (["git", "clone", "https://x"], False), (["git", "push"], False),
    (["uname", "-a"], True), (["/usr/bin/curl", "x"], False), (["npx", "x"], False), (["claude"], False)])
def test_programs(locked, argv, allowed):
    with contextlib.nullcontext() if allowed else pytest.raises(PrivacyViolation):
        ep._audit("subprocess.Popen", (argv[0], argv, None, None))


async def test_a_granted_shell_still_works(locked):
    from langchain_core.tools import tool

    @tool
    def run_shell_command() -> str:
        """Run."""
        return subprocess.run(["echo", "hi"], capture_output=True, text=True).stdout

    def agent(granted):
        return {"id": "a", "execution_profile": "private_local", "capabilities": {"desktop_control": granted}}
    granted, = ep.guard_tools([run_shell_command], agent(True))
    assert (await granted.ainvoke({})).strip() == "hi"
    refused, = ep.guard_tools([run_shell_command], agent(False))
    assert "not permitted" in await refused.ainvoke({})


async def test_a_granted_tool_can_look_names_up(locked):
    """asyncio resolves names in another thread, which has to know that the tool may go out."""
    token = ep._network_granted.set(True)
    try:
        with pytest.raises(socket.gaierror):  # tried, and the name doesn't exist
            await asyncio.get_running_loop().getaddrinfo("sutra-check.invalid", 1)
    finally:
        ep._network_granted.reset(token)
    with pytest.raises(PrivacyViolation):
        await asyncio.get_running_loop().getaddrinfo("sutra-check.invalid", 1)


async def test_no_profile_changes_nothing(undecided):
    ep.install_network_guard()
    ep._audit("subprocess.Popen", ("curl", ["curl"], None, None))
    ep._audit("socket.getaddrinfo", ("example.com", 1))
    ep._audit("socket.connect", (None, ("8.8.8.8", 1)))


# ── Scheduled jobs ───────────────────────────────────────────────────────────


async def test_undeclared_job_counts_as_needing_the_network(locked):
    ran = []

    async def somebody_forgot():
        ran.append(1)

    @stays_local
    async def local():
        ran.append(2)

    scheduler = Scheduler()
    await scheduler.add_job(somebody_forgot, "interval", minutes=1).func()
    await scheduler.add_job(local, "interval", minutes=1).func()
    assert ran == [2]


async def test_agent_made_private_after_the_start_stops_jobs(undecided, monkeypatch):
    class Session:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return None
    import app.db.session as session
    monkeypatch.setattr(session, "async_session_factory", Session)
    ran = []

    @needs_network("test")
    async def job():
        ran.append(1)
    await job()
    undecided.private = True
    await job()
    assert ran == [1] and scheduled_jobs.skipped["job"] == 1
    monkeypatch.setattr(settings, "deployment_profile", "connected")  # said so explicitly
    await job()
    assert ran == [1, 1]


async def test_social_pulse_cannot_be_started_by_hand(locked):
    from fastapi import BackgroundTasks, HTTPException

    from app.api.routes.social_pulse import trigger_refresh
    with pytest.raises(HTTPException) as e:
        await trigger_refresh(BackgroundTasks(), "US")
    assert e.value.status_code == 403


async def test_guard_refuses_what_a_job_would_do_anyway(locked):
    from app.core.social_pulse_service import refresh_all_platforms  # noqa: F401  the service itself has no check
    async with httpx.AsyncClient() as client:
        with pytest.raises(PrivacyViolation):
            await client.get("https://www.reddit.com/r/x/hot.json")
