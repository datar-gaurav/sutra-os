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
  - ``app/core/deployment.py`` locks a whole installation and proves the backstop at start-up
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import ipaddress
import logging
import socket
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
# Inside a tool that may start programs (a granted shell, MCP or network capability).
_programs_granted: contextvars.ContextVar[bool] = contextvars.ContextVar("programs_granted", default=False)
_quiet: contextvars.ContextVar[bool] = contextvars.ContextVar("quiet_blocks", default=False)

# Capabilities held by every private agent up the call chain; None = no limit.
_ceiling: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar("capability_ceiling", default=None)

# Tools a turn may call, whatever its agent has; None = no limit.
_tool_limit: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar("tool_limit", default=None)

# A turn or job whose model may be anywhere, so it must not read what private agents know.
_open_turn: contextvars.ContextVar[bool] = contextvars.ContextVar("open_turn", default=False)

# Outbound attempts refused since start, by enforcement point.
blocked_counts: dict[str, int] = {}


class PrivacyViolation(RuntimeError):
    """An operation the private_local profile does not allow."""


@contextmanager
def quiet_blocks():
    """For the start-up check, whose own attempts are no incidents."""
    token = _quiet.set(True)
    try:
        yield
    finally:
        _quiet.reset(token)


def _block(point: str, message: str) -> PrivacyViolation:
    if _quiet.get():
        return PrivacyViolation(message)
    blocked_counts[point] = blocked_counts.get(point, 0) + 1
    logger.warning("private_local blocked (%s): %s", point, message)
    return PrivacyViolation(f"Blocked by the private_local profile: {message}")


# ── Which profile applies ────────────────────────────────────────────────────


unprotected: str | None = None  # why private agents can't run here, in a connected deployment
_locked = False  # a Private Local deployment; see app/core/deployment.py


def lock_deployment() -> None:
    """Keep this whole process private until it ends. No setting or agent can undo it."""
    global _locked
    _locked = True
    install_network_guard()


def deployment_locked() -> bool:
    return _locked


def system_profile() -> str:
    """The system-wide profile. An unrecognised value counts as private."""
    from app.core.system_settings import sys_settings

    if _locked:
        return PRIVATE_LOCAL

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
        with open_scope() if agent_config is not None else contextlib.nullcontext():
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


@contextmanager
def open_scope():
    """For a turn or job that may use a cloud model. Inside a private one it changes nothing."""
    token = _open_turn.set(True)
    try:
        yield
    finally:
        try:
            _open_turn.reset(token)
        except ValueError:
            pass  # an abandoned stream closed from another task


def in_open_turn(job: Any) -> Any:
    """Decorator: run this async job in an ``open_scope``."""
    import functools

    @functools.wraps(job)
    async def run(*args, **kwargs):
        with open_scope():
            return await job(*args, **kwargs)

    return run


def hides_private() -> bool:
    return _open_turn.get() and not is_private()


def refuses_private_agent(agent: Any) -> bool:
    """An open turn can't ask a private agent: the answer would go to the asking agent's model."""
    return hides_private() and agent_is_private(agent)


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
    "mac_apps": False,          # asking Powerdial's Mac app about steps in Mac apps (app/core/desktop.py)
    # Read-only answers from this Mac's own apps through local bridges: Cadence (tasks, goals, brief, agenda) and
    # Apple Mail (sender, subject, time, body). The words stay on this Mac, so a private agent may hold it; it is off
    # unless the agent is given it (app/tools/personal_tools.py).
    "personal_read": False,
}
CAPABILITIES = frozenset(DEFAULT_PRIVATE_CAPABILITIES)

_TOOL_CAPABILITY: dict[str, str] = {
    "desktop_dry_run": "mac_apps",
    "desktop_act": "mac_apps",
    **dict.fromkeys(
        ["cadence_brief", "cadence_tasks", "cadence_goals", "cadence_agenda", "cadence_review", "mail_recent", "mail_read_message"],
        "personal_read",
    ),
    "list_agents": "local_search",
    "recent_activity": "local_search",
    **dict.fromkeys(["search_memory"], "memory_read"),
    **dict.fromkeys(["save_memory", "memory_update", "memory_forget", "memory_promote"], "memory_write"),
    **dict.fromkeys(
        [
            "search_knowledge_base", "read_file", "list_directory", "search_files", "get_system_info",
            "read_skill_file", "create_task", "update_task", "get_task", "list_tasks",
            "get_my_goals", "update_goal_progress", "request_goal_completion", "request_approval",
            "list_playbooks", "load_playbook", "read_review",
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
            "send_notification", "list_processes", "analyze_data", "start_review",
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


# What a spoken request may add, and only when the person's words were a request about the Mac
# (``desktop_request``). Neither is a read-only tool, so the general voice allowlist stays as it was.
# ``desktop_dry_run`` only asks the Mac what it would do. ``desktop_act`` can do nothing without a
# Touch ID signature over exactly its steps (app/core/desktop.py), which speech can't give.
VOICE_DESKTOP_TOOLS = frozenset({"desktop_dry_run", "desktop_act"})
_desktop_turn: contextvars.ContextVar[bool] = contextvars.ContextVar("desktop_turn", default=False)


def desktop_turn() -> bool:
    """Whether this turn may call the two desktop tools in spite of its limits, so that it isn't told it can do nothing."""
    return _desktop_turn.get()


@contextmanager
def tool_limit(allowlist: list[str] | None, desktop: bool = False):
    """Let a block call only these tools, and of those only ones that just read.

    None means no limit. An empty list means no tools at all. ``desktop``: also the two desktop tools,
    for a spoken request that was marked as one, and only if the list names them.
    """
    if allowlist is None:
        yield
        return
    from app.core.read_only_tools import is_read_only

    current = _tool_limit.get()
    wanted = frozenset(t for t in allowlist if is_read_only(t) or (desktop and t in VOICE_DESKTOP_TOOLS))
    token = _tool_limit.set(wanted if current is None else current & wanted)
    marked = _desktop_turn.set(bool((wanted if current is None else current & wanted) & VOICE_DESKTOP_TOOLS))
    try:
        yield
    finally:
        for var, t in ((_tool_limit, token), (_desktop_turn, marked)):
            try:
                var.reset(t)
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
            programs = _programs_granted.set(capability in ("external_network", "desktop_control", "stdio_mcp"))
            try:
                return await tool.ainvoke(kwargs)
            finally:
                _programs_granted.reset(programs)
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
    # Catches what the HTTP hooks below don't: SMTP, raw sockets, DNS, other programs.
    if event not in _AUDITED:
        return
    if not is_private():
        return  # an open turn, or the server itself, in a connected deployment
    if event in _PROGRAM_EVENTS:
        if not _programs_granted.get() and not _program_allowed(args):
            raise _block("program", f"starting {_program_name(args)!r}, whose connections can't be checked")
    elif _network_granted.get():
        return
    elif event in _CONNECT_EVENTS:
        address = args[1] if len(args) > 1 else None
        # Anything but an IP address is a Unix socket, which stays on this machine.
        if isinstance(address, tuple) and address and not _address_allowed(str(address[0])):
            raise _block("socket", f"connection to {address[0]}")
    # Looking up an address asks nobody; connecting to it is checked on its own.
    elif args and not _is_address(args[0]) and not _name_allowed(args[0]):
        raise _block("dns", f"lookup of {args[0]}")


_CONNECT_EVENTS = frozenset({"socket.connect", "socket.sendto", "socket.sendmsg"})
_LOOKUP_EVENTS = frozenset({"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"})
_PROGRAM_EVENTS = frozenset({"subprocess.Popen", "os.posix_spawn", "os.exec", "os.system"})
_AUDITED = _CONNECT_EVENTS | _LOOKUP_EVENTS | _PROGRAM_EVENTS

# Programs that Python's own libraries ask about this machine.
_LOCAL_PROGRAMS = frozenset({
    "uname", "sysctl", "ioreg", "sw_vers", "ldconfig", "lsb_release", "file", "cc", "gcc", "ld", "pbcopy", "pbpaste",
})
_LOCAL_GIT = frozenset({"version", "--version", "rev-parse", "cat-file"})

_resolved: set[str] = set()  # addresses that allowed names turned out to have


def infrastructure_urls() -> dict[str, str]:
    from app.config import settings

    return {"Postgres": settings.database_url, "Redis": settings.redis_url,
            "the Celery broker": settings.celery_broker_url, "the Celery result store": settings.celery_result_backend}


def _infrastructure_hosts() -> set[str]:
    return {(urlsplit(u).hostname or "").lower() for u in infrastructure_urls().values()} - {""}


def _address_allowed(host: str) -> bool:
    return is_local_host(host.split("%")[0]) or host in _resolved or host.lower() in _infrastructure_hosts()


def _name_allowed(host: Any) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not host:
        return True  # this machine
    host = str(host)
    return is_local_host(host) or host.lower() in _infrastructure_hosts() or host == socket.gethostname()


def _is_address(host: Any) -> bool:
    try:
        ipaddress.ip_address((host.decode("ascii", "replace") if isinstance(host, bytes) else str(host)).split("%")[0])
        return True
    except ValueError:
        return False


def _program_name(args: tuple) -> str:
    program = args[0] if args else ""
    argv = args[1] if len(args) > 1 else None
    if not program and isinstance(argv, (list, tuple)) and argv:
        program = argv[0]
    return str(program.decode() if isinstance(program, bytes) else program)


def _program_allowed(args: tuple) -> bool:
    from app.config import settings

    name = _program_name(args).rsplit("/", 1)[-1]
    if name == "git":
        argv = args[1] if len(args) > 1 and isinstance(args[1], (list, tuple)) else ()
        return len(argv) > 1 and str(argv[1]) in _LOCAL_GIT
    extra = {p.strip() for p in settings.private_local_allowed_programs.split(",") if p.strip()}
    return name in _LOCAL_PROGRAMS or name in extra


def _carry_into_threads() -> None:
    """A thread starts without knowing whose turn it works for. Work that a private turn hands on stays private."""
    import concurrent.futures
    import functools
    import threading

    submit = concurrent.futures.ThreadPoolExecutor.submit
    start = threading.Thread.start

    @functools.wraps(submit)
    def private_submit(self, fn, /, *args, **kwargs):
        if _active.get() == PRIVATE_LOCAL:
            return submit(self, contextvars.copy_context().run, fn, *args, **kwargs)
        return submit(self, fn, *args, **kwargs)

    @functools.wraps(start)
    def private_start(self):
        # A pool's own threads outlive the turn that happened to need them first.
        if _active.get() == PRIVATE_LOCAL and not self.name.startswith(("ThreadPoolExecutor", "asyncio_", "AnyIO")):
            self.run = functools.partial(contextvars.copy_context().run, self.run)
        return start(self)

    concurrent.futures.ThreadPoolExecutor.submit = private_submit
    threading.Thread.start = private_start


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

    # Remember the addresses of allowed names, so that connecting to them is allowed too.
    lookup = socket.getaddrinfo

    @functools.wraps(lookup)
    def getaddrinfo(host, *args, **kwargs):
        found = lookup(host, *args, **kwargs)
        if host and not _is_address(host) and _name_allowed(host):
            _resolved.update(str(entry[4][0]) for entry in found)
        return found

    socket.getaddrinfo = getaddrinfo

    # asyncio looks names up in a thread that doesn't know which turn is asking.
    async def loop_getaddrinfo(self, host, port, *, family=0, type=0, proto=0, flags=0):
        context = contextvars.copy_context()
        return await self.run_in_executor(
            None, context.run, socket.getaddrinfo, host, port, family, type, proto, flags)

    asyncio.BaseEventLoop.getaddrinfo = loop_getaddrinfo
    _carry_into_threads()

    sys.addaudithook(_audit)
