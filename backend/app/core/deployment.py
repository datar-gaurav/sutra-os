"""Is this a Private Local deployment, and does its network protection work?

``DEPLOYMENT_PROFILE`` answers the first question for the whole installation:

  connected      external services are allowed; private agents still stay private
  private_local  nothing leaves this machine, whatever the settings in the database say
  (not set)      undecided. With any private agent, or a private system profile, it
                 counts as private_local: a forgotten setting must not open the network

``establish`` runs when a process starts and raises ``NetworkProtectionError`` if a
private deployment isn't actually protected, so the process doesn't start. It doesn't
trust the configuration: it tries to get out in each way Sutra could, and expects to
be refused. Addresses from 192.0.2.0/24 (reserved for documentation) are used, so a
failing check reaches nobody.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import subprocess
from typing import Any
from urllib.parse import urlsplit

from app.core import execution_profile as ep

logger = logging.getLogger(__name__)

CONNECTED = "connected"
_NOWHERE = "192.0.2.1"
_verified = False  # the ways out were tried


class NetworkProtectionError(RuntimeError):
    """A private deployment whose network protection is missing or doesn't work."""


def configured() -> str | None:
    """The explicit choice; None if it wasn't made. A misspelled value counts as private."""
    from app.config import settings

    value = settings.deployment_profile.strip().lower()
    if not value:
        return None
    return CONNECTED if value == CONNECTED else ep.PRIVATE_LOCAL


def status() -> dict[str, Any]:
    return {
        "deployment_profile": configured() or "not set",
        "private_local": ep.system_profile() == ep.PRIVATE_LOCAL,
        "protection_verified": ep.deployment_locked() or _verified and not ep.unprotected,
        "blocked": dict(ep.blocked_counts),
    }


async def establish(db: Any) -> bool:
    """Decide the profile and prove the protection. Returns whether this is a private deployment."""
    from app.core.system_settings import sys_settings

    choice = configured()
    if choice == ep.PRIVATE_LOCAL:
        ep.lock_deployment()  # before anything that could fail
    if not sys_settings.loaded:
        raise NetworkProtectionError(
            "System settings couldn't be read, so it isn't known whether this deployment is private.")
    private = choice == ep.PRIVATE_LOCAL or ep.system_profile() == ep.PRIVATE_LOCAL
    if not private and choice is None and await ep.agents_are_private(db):
        private = True
        logger.warning(
            "DEPLOYMENT_PROFILE is not set and there are private_local agents: treating the whole "
            "deployment as private_local. Set DEPLOYMENT_PROFILE=connected to allow external services.")
    if private:
        ep.lock_deployment()
        await verify()
        logger.info("Private Local deployment: network protection verified.")
    else:
        await _protect_private_turns(await ep.agents_are_private(db))
    return private


async def _protect_private_turns(needed: bool) -> None:
    """Private agents beside open ones get the same protection, or don't run."""
    ep.unprotected = None
    try:
        with ep.profile_scope(True):
            await verify()
    except NetworkProtectionError as e:
        if needed:
            raise
        ep.unprotected = str(e)
        logger.warning("No private_local agent can be started here. %s", e)
    else:
        logger.info("Connected deployment: protection of private turns verified.")


async def jobs_may_go_out() -> bool:
    """Whether scheduled work that needs the internet may run now."""
    if ep.is_private():
        return False
    if configured() == CONNECTED:
        return True
    from app.db.session import async_session_factory

    async with async_session_factory() as db:  # an agent may have become private since the start
        return not await ep.agents_are_private(db)


# ── Proof ────────────────────────────────────────────────────────────────────


async def verify() -> None:
    """Raise unless every way out is refused. Needs a private profile to be in force."""
    ep.install_network_guard()
    problems = _remote_infrastructure()
    loop = asyncio.get_running_loop()
    if "uvloop" in type(loop).__module__:
        problems.append("the server runs on uvloop, which bypasses the guard; start it with --loop asyncio")
    with ep.quiet_blocks():
        for name, attempt in _WAYS_OUT.items():
            try:
                await asyncio.wait_for(attempt(), 2)
            except ep.PrivacyViolation:
                continue
            except Exception as e:  # a timeout or a network error means that it was tried
                problems.append(f"{name} was not blocked ({type(e).__name__})")
            else:
                problems.append(f"{name} was not blocked")
    global _verified
    _verified = True
    if problems:
        raise NetworkProtectionError("Private Local network protection doesn't hold: " + "; ".join(problems))


def _remote_infrastructure() -> list[str]:
    """Postgres and Redis hold everything, so they must be on this machine or its private network."""
    problems = []
    for name, url in ep.infrastructure_urls().items():
        host = urlsplit(url).hostname
        if not host or ep.is_local_host(host) or "." not in host and ":" not in host:
            continue  # no host: a Unix socket. A bare name: a Compose service
        try:
            if not ipaddress.ip_address(host).is_global:
                continue
        except ValueError:
            pass
        problems.append(f"{name} is on another machine ({host})")
    return problems


async def _httpx() -> None:
    import httpx

    async with httpx.AsyncClient(timeout=1, trust_env=False) as client:
        await client.get(f"http://{_NOWHERE}/")


async def _requests() -> None:
    import requests

    requests.get(f"http://{_NOWHERE}/", timeout=0.5)


async def _aiohttp() -> None:
    import aiohttp

    async with aiohttp.ClientSession() as session:
        await session.get(f"http://{_NOWHERE}/")


async def _socket() -> None:
    with socket.socket() as s:
        s.settimeout(0.2)
        s.connect((_NOWHERE, 9))


async def _datagram() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(b"", (_NOWHERE, 9))


async def _loop_connection() -> None:
    await asyncio.get_running_loop().create_connection(asyncio.Protocol, _NOWHERE, 9)


async def _lookup() -> None:
    socket.getaddrinfo("sutra-check.invalid", 443)


async def _loop_lookup() -> None:
    await asyncio.get_running_loop().getaddrinfo("sutra-check.invalid", 443)


async def _program() -> None:
    subprocess.run(["curl", "--version"], capture_output=True, timeout=1)


_WAYS_OUT = {
    "httpx": _httpx, "requests": _requests, "aiohttp": _aiohttp, "a TCP socket": _socket,
    "a UDP socket": _datagram, "an asyncio connection": _loop_connection, "a DNS lookup": _lookup,
    "an asyncio DNS lookup": _loop_lookup, "starting another program": _program,
}
