"""Execution profiles: what an agent's turn may reach.

``standard`` changes nothing. ``private_local`` keeps a turn's data on this Mac:
only local models, embeddings and speech; tools limited to granted capabilities;
no outbound network. Anything that breaks the profile fails visibly rather than
falling back to a cloud service.

The active profile lives in a context variable, so it follows a turn into
nested agent calls, tool calls and tasks it starts. It only ever tightens: a
private turn stays private when it calls a standard agent.

Enforcement points:
  - ``LLMRegistry.get_chat_model`` refuses non-local models (covers every caller)
  - ``smart_router`` skips non-local slots; the agent factory builds no fallbacks
  - the embedding service and the speech chains use local providers only
  - the agent factory filters tools, and each tool checks again when it runs
  - ``install_network_guard`` refuses outbound requests as a backstop
"""

from __future__ import annotations

import contextvars
import ipaddress
import logging
import sys
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

STANDARD = "standard"
PRIVATE_LOCAL = "private_local"
PROFILES = (STANDARD, PRIVATE_LOCAL)

_active: contextvars.ContextVar[str] = contextvars.ContextVar("execution_profile", default=STANDARD)
_network_granted: contextvars.ContextVar[bool] = contextvars.ContextVar("network_granted", default=False)

# Capabilities held by every private agent up the call chain; None = no limit.
_ceiling: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar("capability_ceiling", default=None)

# Tools a turn may call, whatever its agent has; None = no limit.
_tool_limit: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar("tool_limit", default=None)

# Outbound attempts refused since start, by enforcement point.
blocked_counts: dict[str, int] = {}


class PrivacyViolation(RuntimeError):
    """An operation the private_local profile does not allow."""


def _block(point: str, message: str) -> PrivacyViolation:
    blocked_counts[point] = blocked_counts.get(point, 0) + 1
    logger.warning("private_local blocked (%s): %s", point, message)
    return PrivacyViolation(f"Blocked by the private_local profile: {message}")


# ── Which profile applies ────────────────────────────────────────────────────


def system_profile() -> str:
    """The system-wide profile. An unrecognised value counts as private."""
    from app.core.system_settings import sys_settings

    value = str(sys_settings.get("execution_profile") or STANDARD).strip().lower()
    return STANDARD if value == STANDARD else PRIVATE_LOCAL


def is_private() -> bool:
    return _active.get() == PRIVATE_LOCAL or system_profile() == PRIVATE_LOCAL


def agent_is_private(agent: Any) -> bool:
    """True if this agent (config dict or ORM row) must run privately."""
    if isinstance(agent, dict):
        value = agent.get("execution_profile")
    else:
        value = getattr(agent, "execution_profile", None)
    return (value or STANDARD) != STANDARD or system_profile() == PRIVATE_LOCAL


@contextmanager
def profile_scope(private: bool, agent_config: dict[str, Any] | None = None):
    """Run a block under private_local if ``private``; never loosens the profile.

    With ``agent_config``, agents called from inside the block are also limited
    to the capabilities that agent holds.
    """
    if not private and not is_private():
        yield
        return
    tokens = [(_active, _active.set(PRIVATE_LOCAL))]
    if agent_config is not None:
        held = frozenset(c for c in CAPABILITIES if capability_granted(agent_config, c))
        tokens.append((_ceiling, _ceiling.set(held)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            try:
                var.reset(token)
            except ValueError:
                # An abandoned stream can be closed from another task's context,
                # where there is nothing to restore.
                pass


def held_capabilities(agent_config: dict[str, Any]) -> list[str]:
    return sorted(c for c in CAPABILITIES if capability_granted(agent_config, c))


@contextmanager
def capability_limit(capabilities: list[str]):
    """Limit a block to these capabilities, on top of any limit already set."""
    current = _ceiling.get()
    token = _ceiling.set(frozenset(capabilities) if current is None else current & frozenset(capabilities))
    try:
        yield
    finally:
        _ceiling.reset(token)


async def agents_are_private(db: Any, agent_ids: Any = None) -> bool:
    """True if any of these agents is private; with no ids, if any agent is.

    Work that mixes agents' data (workflows, discussions, maintenance jobs,
    events with no agent attached) runs privately when one of them is.
    """
    if system_profile() == PRIVATE_LOCAL:
        return True
    from sqlalchemy import select

    from app.models.agent import Agent

    stmt = select(Agent.id).where(Agent.execution_profile != STANDARD).limit(1)
    if agent_ids is not None:
        stmt = stmt.where(Agent.id.in_([a for a in agent_ids if a]))
    return (await db.execute(stmt)).first() is not None


def background_model(provider: str, model: str) -> tuple[str, str]:
    """The model a maintenance job should use: its usual one, or a local one.

    Under private_local that is the model of a running private agent.
    """
    if not is_private():
        return provider, model
    from app.core.agent_manager import agent_manager

    for agent_id in agent_manager.get_running_agents():
        info = agent_manager.get_info(agent_id) or {}
        candidate = info.get("llm_provider") or "", info.get("llm_model") or ""
        if agent_is_private(info) and model_is_local(*candidate):
            return candidate
    raise _block("model", "no local model is available for background work")


def tracing_refusal() -> str | None:
    """Why a private turn can't run, if tracing would send its prompts away."""
    from app.config import settings

    if is_private() and settings.mlflow_enabled and not is_local_url(settings.mlflow_tracking_uri):
        return (
            "Blocked by the private_local profile: MLflow tracing records full prompts on "
            "another host. Turn it off, or add the host to PRIVATE_LOCAL_ALLOWED_HOSTS."
        )
    return None


# ── What counts as local ─────────────────────────────────────────────────────


def _allowed_hosts() -> set[str]:
    from app.config import settings

    extra = {h.strip().lower() for h in settings.private_local_allowed_hosts.split(",") if h.strip()}
    return {"localhost", "host.docker.internal"} | extra


def is_local_host(host: str | None) -> bool:
    """True for this machine (loopback, the Docker host) or an allowlisted host."""
    if not host:
        return False
    host = host.strip("[]").lower().rstrip(".")
    if host in _allowed_hosts():
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_local_url(url: str | None) -> bool:
    try:
        return is_local_host(urlsplit(url or "").hostname)
    except ValueError:
        return False


def model_is_local(provider: str, model: str = "") -> bool:
    """True if requests for this provider/model are served on this machine."""
    from app.core.llm_registry import llm_registry

    if not is_local_url(llm_registry.base_url(provider)):
        return False
    # Ollama's cloud models are requested from the local daemon but run remotely.
    return not (
        llm_registry.provider_type(provider) == "ollama" and model.lower().endswith(("-cloud", ":cloud"))
    )


def require_local_model(provider: str, model: str = "") -> None:
    if is_private() and not model_is_local(provider, model):
        raise _block("model", f"{provider}/{model} is not a local model")


# ── Capabilities ─────────────────────────────────────────────────────────────

DEFAULT_PRIVATE_CAPABILITIES: dict[str, bool] = {
    "memory_read": True,
    "memory_write": True,
    "local_search": True,       # knowledge base, files, tasks and goals stored in Sutra
    "local_mcp": True,          # MCP servers reached over HTTP on this machine
    "stdio_mcp": False,         # MCP programs Sutra starts; what they contact is unknown
    "agent_delegation": False,
    "external_network": False,
    "desktop_control": False,   # shell, file writes, clipboard, notifications
}
CAPABILITIES = frozenset(DEFAULT_PRIVATE_CAPABILITIES)

_TOOL_CAPABILITY: dict[str, str] = {
    **dict.fromkeys(["search_memory"], "memory_read"),
    **dict.fromkeys(["save_memory", "memory_update", "memory_forget", "memory_promote"], "memory_write"),
    **dict.fromkeys(
        [
            "search_knowledge_base", "read_file", "list_directory", "search_files", "get_system_info",
            "read_skill_file", "create_task", "update_task", "get_task", "list_tasks",
            "get_my_goals", "update_goal_progress", "request_goal_completion", "request_approval",
            "list_playbooks", "load_playbook",
        ],
        "local_search",
    ),
    **dict.fromkeys(
        ["ask_agent", "discuss_with_agent", "control_agent", "start_discussion", "decompose_task"],
        "agent_delegation",
    ),
    # analyze_data executes model-written Python, so it ranks with the shell.
    **dict.fromkeys(
        [
            "run_shell_command", "write_file", "set_clipboard", "get_clipboard", "open_url",
            "send_notification", "list_processes", "analyze_data",
        ],
        "desktop_control",
    ),
}


def tool_capability(tool_id: str) -> str:
    """The capability a tool needs. Anything unclassified counts as external."""
    if tool_id.startswith("mcp_"):
        from app.core.mcp_manager import mcp_manager

        transport, url = mcp_manager.server_location(tool_id)
        if transport == "stdio":
            return "stdio_mcp"
        return "local_mcp" if is_local_url(url) else "external_network"
    return _TOOL_CAPABILITY.get(tool_id, "external_network")


def capability_granted(agent_config: dict[str, Any], capability: str) -> bool:
    """Standard agents hold every capability except ones explicitly set false."""
    ceiling = _ceiling.get()
    if ceiling is not None and capability not in ceiling:
        return False
    granted = (agent_config.get("capabilities") or {}).get(capability)
    if granted is not None:
        return granted is True
    if agent_is_private(agent_config) or is_private():
        return DEFAULT_PRIVATE_CAPABILITIES.get(capability, False)
    return True


@contextmanager
def tool_limit(allowlist: list[str] | None):
    """Let a block call only these tools, and of those only ones that just read.

    None means no limit. An empty list means no tools at all.
    """
    if allowlist is None:
        yield
        return
    from app.core.read_only_tools import is_read_only

    current, wanted = _tool_limit.get(), frozenset(t for t in allowlist if is_read_only(t))
    token = _tool_limit.set(wanted if current is None else current & wanted)
    try:
        yield
    finally:
        try:
            _tool_limit.reset(token)
        except ValueError:
            pass  # an abandoned stream closed from another task


def tools_limited() -> bool:
    return _tool_limit.get() is not None


def turn_allowlist(input_mode: str | None, allowlist: list[str] | None) -> list[str] | None:
    """The tools a request may use. A spoken request that names none gets none, not all."""
    return [] if allowlist is None and input_mode == "voice" else allowlist


def outside_limit(tool: str) -> bool:
    """Checked again when a tool is called, whatever the model was offered."""
    limit = _tool_limit.get()
    return limit is not None and tool not in limit


def allowed_tool_ids(tool_ids: list[str], agent_config: dict[str, Any]) -> list[str]:
    limit = _tool_limit.get()
    kept = [t for t in tool_ids if (limit is None or t in limit) and capability_granted(agent_config, tool_capability(t))]
    if len(kept) < len(tool_ids):
        logger.info(
            "Agent %s: tools withheld by capability: %s",
            agent_config.get("id"), sorted(set(tool_ids) - set(kept)),
        )
    return kept


def guard_tools(tools: list, agent_config: dict[str, Any]) -> list:
    """Make each tool re-check its capability when it runs.

    A cached agent, a changed setting or a moved MCP server can make a tool
    that was allowed at build time not allowed at call time.
    """
    from langchain_core.tools import StructuredTool

    if not (agent_is_private(agent_config) or is_private() or agent_config.get("capabilities")):
        return tools

    def _wrap(tool):
        async def _run(**kwargs):
            capability = tool_capability(tool.name)
            if not capability_granted(agent_config, capability):
                _block("tool", f"{tool.name} needs the '{capability}' capability")
                return f"Error: '{tool.name}' is not permitted for this agent ({capability} is off)."
            token = _network_granted.set(capability == "external_network")
            try:
                return await tool.ainvoke(kwargs)
            finally:
                _network_granted.reset(token)

        return StructuredTool.from_function(
            coroutine=_run, name=tool.name, description=tool.description,
            args_schema=tool.args_schema, return_direct=tool.return_direct,
        )

    return [_wrap(t) for t in tools]


# ── Network backstop ─────────────────────────────────────────────────────────


def check_outbound(host: str | None) -> None:
    """Refuse a request to another machine from a private turn."""
    if is_private() and not _network_granted.get() and not is_local_host(host):
        raise _block("network", f"outbound request to {host or 'unknown host'}")


def _audit(event: str, args: tuple) -> None:
    # Catches what the HTTP hooks below don't (SMTP, raw sockets, other
    # clients). Only public addresses are refused here: in Docker, Postgres and
    # Redis sit on private ones.
    if event != "socket.connect" or _network_granted.get() or not is_private():
        return
    address = args[1]
    if not isinstance(address, tuple) or not address:
        return
    try:
        public = ipaddress.ip_address(str(address[0]).split("%")[0]).is_global
    except ValueError:
        return
    if public:
        raise _block("socket", "connection to a public address")


_guard_installed = False


def install_network_guard() -> None:
    """Hook the HTTP clients and sockets once per process.

    HTTP is checked per request, not per connection, so a pooled connection
    opened by a standard agent can't be reused by a private one, and redirects
    are checked too.
    """
    global _guard_installed
    if _guard_installed:
        return
    _guard_installed = True

    import functools

    import httpx

    sync_send, async_send = httpx.HTTPTransport.handle_request, httpx.AsyncHTTPTransport.handle_async_request

    @functools.wraps(sync_send)
    def handle_request(self, request):
        check_outbound(request.url.host)
        return sync_send(self, request)

    @functools.wraps(async_send)
    async def handle_async_request(self, request):
        check_outbound(request.url.host)
        return await async_send(self, request)

    httpx.HTTPTransport.handle_request = handle_request
    httpx.AsyncHTTPTransport.handle_async_request = handle_async_request

    try:
        import requests.adapters

        send = requests.adapters.HTTPAdapter.send

        @functools.wraps(send)
        def guarded_send(self, request, *args, **kwargs):
            check_outbound(urlsplit(request.url).hostname)
            return send(self, request, *args, **kwargs)

        requests.adapters.HTTPAdapter.send = guarded_send
    except ImportError:
        pass

    try:
        import aiohttp

        aio_request = aiohttp.ClientSession._request

        @functools.wraps(aio_request)
        async def guarded_request(self, method, str_or_url, **kwargs):
            base = getattr(self, "_base_url", None)
            host = urlsplit(str(str_or_url)).hostname or (base.host if base else None)
            check_outbound(host)
            if is_private() and not _network_granted.get():
                kwargs["allow_redirects"] = False
            return await aio_request(self, method, str_or_url, **kwargs)

        aiohttp.ClientSession._request = guarded_request
    except ImportError:
        pass

    sys.addaudithook(_audit)
