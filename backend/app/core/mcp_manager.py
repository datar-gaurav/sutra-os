import asyncio
import logging
import re
from typing import Any, Dict, List, Optional, Type, Union
from functools import partial
from types import SimpleNamespace

import mcp
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from langchain_core.tools import tool, BaseTool, StructuredTool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import create_model, Field

from app.core.turn_run import NotStarted
from app.models.mcp_server import MCPServer
from app.api.schemas import ToolInfo

logger = logging.getLogger(__name__)

# mcp 2.x renamed its error and brings its own httpx, whose client and timeout it insists on.
if hasattr(mcp, "MCPError"):
    import httpx2 as mcp_httpx

    McpError = mcp.MCPError
else:
    import httpx as mcp_httpx

    McpError = mcp.McpError


def _input_schema(tool: Any) -> Dict[str, Any]:
    """A tool's JSON schema; mcp 2.x renamed `inputSchema` to `input_schema`."""
    schema = getattr(tool, "input_schema", None)
    if schema is None:
        schema = getattr(tool, "inputSchema", None)
    return schema or {}

_CONNECTION_CLOSED = -32000
_NO_SESSION = re.compile("session (terminated|not found)|connection closed", re.I)  # 1.x and 2.x word it differently
_TOOL_TIMEOUT_SECONDS = 300
_HOLD_SECONDS = 1.0
ALIVE, GONE, SILENT = "alive", "gone", "silent"
_CHECK_SECONDS = 30.0  # how often an idle session is checked
_PING_SECONDS = 5.0
_RECONNECT_SECONDS = 10.0  # how long a call waits for a server that is being restarted
_MAX_RECONNECT_DELAY = 60.0


def _reason(error: BaseException) -> str:
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    return f"{type(error).__name__}: {error}"


class MCPManager:
    """Manages connections to MCP servers and tool discovery."""

    def __init__(self):
        self._sessions: Dict[str, ClientSession] = {}
        self._tools: Dict[str, List[Dict[str, Any]]] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._tasks: Dict[str, asyncio.Task] = {}
        self._servers: Dict[str, SimpleNamespace] = {}
        self._calls: Dict[str, int] = {}  # tool calls under way
        self._wake: Dict[str, asyncio.Event] = {}  # reconnect now

    def _get_lock(self, server_id: str) -> asyncio.Lock:
        if server_id not in self._locks:
            self._locks[server_id] = asyncio.Lock()
        return self._locks[server_id]

    async def connect_server(self, server: MCPServer, keep_trying: bool = False) -> bool:
        """Start a background session for an MCP server (no-op if one is already running).

        ``keep_trying``: also when the server doesn't answer the first time.

        The session runs in a task; use wait_connected() to wait for tool discovery.
        """
        async with self._get_lock(server.id):
            task = self._tasks.get(server.id)
            if server.id in self._sessions or (task and not task.done()):
                return True

            # Snapshot the row: the task outlives the request's DB session.
            return self._start(SimpleNamespace(
                id=server.id, name=server.name, transport_type=server.transport_type,
                command=server.command, args=server.args, url=server.url,
                env_vars=server.env_vars, headers=server.headers,
            ), keep_trying)

    def _start(self, server: SimpleNamespace, keep_trying: bool) -> bool:
        if server.transport_type == "stdio":
            params = StdioServerParameters(command=server.command, args=server.args or [], env=server.env_vars or {})
            run = partial(self._run_stdio_session, server, params)
        elif server.transport_type in ["sse", "streamable_http", "streamable-http"]:
            run = partial(self._run_sse_session, server)
        else:
            logger.error(f"Unsupported MCP transport: {server.transport_type}")
            return False
        self._servers[server.id] = server
        self._tasks[server.id] = asyncio.create_task(self._keep_session(server, run, keep_trying))
        return True

    async def _run_stdio_session(self, server: MCPServer, params: StdioServerParameters):
        async with stdio_client(params) as (read, write):
            await self._hold_session(server, read, write)

    async def _run_sse_session(self, server: MCPServer):
        if server.transport_type in ["streamable_http", "streamable-http"]:
            # httpx's own limit is 5 s between bytes. A tool that took longer lost its
            # answer, and the library then waited for it forever.
            timeout = mcp_httpx.Timeout(30, read=_TOOL_TIMEOUT_SECONDS + 30)
            async with mcp_httpx.AsyncClient(headers=server.headers, timeout=timeout) as http_client:
                # mcp 1.x yields (read, write, get_session_id); 2.x yields (read, write)
                async with streamable_http_client(url=server.url, http_client=http_client) as streams:
                    await self._hold_session(server, streams[0], streams[1])
        else:
            async with sse_client(url=server.url, headers=server.headers) as (read, write):
                await self._hold_session(server, read, write)

    async def _hold_session(self, server: MCPServer, read: Any, write: Any) -> None:
        """Keep a session open until it is disconnected or the server has forgotten it."""
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            self._tools[server.id] = [
                {"name": t.name, "description": t.description, "input_schema": _input_schema(t)}
                for t in listed.tools
            ]
            self._sessions[server.id] = session
            logger.info("Connected to MCP server %s, found %d tools.", server.name, len(listed.tools))
            idle = 0.0
            while self._sessions.get(server.id) is session:
                await asyncio.sleep(_HOLD_SECONDS)
                idle += _HOLD_SECONDS
                if idle >= _CHECK_SECONDS and not self._calls.get(server.id):
                    idle = 0.0
                    if await self._check(session) == GONE:
                        raise ConnectionError("the server no longer knows this session")

    async def _keep_session(self, server: MCPServer, run: Any, keep_trying: bool) -> None:
        """Run the session, and open a new one when the server was restarted.

        A server that never answered isn't tried again unless ``keep_trying``: its
        address may be wrong, and whoever pressed Start wants to know.
        """
        delay = 1.0
        while True:
            try:
                await run()
                return  # disconnected on purpose
            except Exception as e:
                logger.error("MCP session of %s ended: %s", server.name, _reason(e))
            finally:
                connected = self._sessions.pop(server.id, None) is not None
            if asyncio.current_task().cancelling():
                return  # replaced or disconnected. mcp 2.x can turn the cancellation into an error of its own.
            if connected:
                keep_trying, delay = True, 1.0
            if not keep_trying:
                self._tools.pop(server.id, None)
                return
            # Its tools stay listed. A call meanwhile is told that nothing was sent.
            wake = self._wake.setdefault(server.id, asyncio.Event())
            try:
                async with asyncio.timeout(delay):
                    await wake.wait()
            except TimeoutError:
                delay = min(delay * 2, _MAX_RECONNECT_DELAY)
            wake.clear()

    @staticmethod
    async def _check(session: ClientSession) -> str:
        """Whether the server still knows the session. Asking has no effect, unlike a tool call."""
        try:
            async with asyncio.timeout(_PING_SECONDS):
                await session.send_ping()
        except McpError as e:  # any other error is an answer too
            return GONE if e.error.code == _CONNECTION_CLOSED or _NO_SESSION.search(str(e)) else ALIVE
        except TimeoutError:
            return SILENT  # busy, or not there
        except Exception:
            return GONE
        return ALIVE

    async def wait_connected(self, server_id: str, timeout: float = 10.0) -> Optional[List[Dict[str, Any]]]:
        """Wait for a started session to discover its tools.

        Returns the tool list once connected, or None if the session ended
        (connection failed) or `timeout` passed first.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if server_id in self._tools:
                return self._tools[server_id]
            task = self._tasks.get(server_id)
            if task is None or task.done():
                return None
            await asyncio.sleep(0.1)
        return None

    def is_connecting(self, server_id: str) -> bool:
        """True while a started session hasn't connected yet and hasn't failed."""
        task = self._tasks.get(server_id)
        return bool(task and not task.done()) and server_id not in self._tools

    async def disconnect_server(self, server_id: str, timeout: float = 5.0) -> None:
        """End a server's session (if any) and drop its tools."""
        async with self._get_lock(server_id):
            self._sessions.pop(server_id, None)  # ends the session's keep-alive loop
            task = self._tasks.pop(server_id, None)
            if task and not task.done():
                if server_id in self._wake:  # no session, only waiting to try again
                    task.cancel()
                await asyncio.wait({task}, timeout=timeout)
                if not task.done():
                    task.cancel()
            self._wake.pop(server_id, None)
            self._tools.pop(server_id, None)

    async def _ready_session(self, server_id: str, tool_name: str) -> ClientSession:
        """A session that the server has just confirmed, opened anew if it was restarted.

        This comes before anything is sent. A call that was sent is never sent again: if its
        answer is lost, nobody knows whether it took effect.
        """
        known = self._tool(server_id, tool_name)
        session = self._sessions.get(server_id)
        state = await self._check(session) if session else GONE
        if state == ALIVE:
            return session
        if state == SILENT and self._calls.get(server_id, 0) > 1 and self._sessions.get(server_id) is session:
            raise NotStarted("its server is busy and didn't answer")  # reconnecting would cut off the other call
        async with self._get_lock(server_id):
            if self._sessions.get(server_id) is session:
                self._sessions.pop(server_id, None)  # _hold_session ends
                task = self._tasks.get(server_id)
                if session and task:
                    task.cancel()
                    await asyncio.wait({task}, timeout=_PING_SECONDS)
                    if (server := self._servers.get(server_id)) is None or not task.done():
                        raise NotStarted("its server isn't reachable")
                    self._start(server, keep_trying=True)
                elif task and server_id in self._wake:
                    self._wake[server_id].set()
        deadline = asyncio.get_running_loop().time() + _RECONNECT_SECONDS
        while (session := self._sessions.get(server_id)) is None:
            task = self._tasks.get(server_id)
            if task is None or task.done() or asyncio.get_running_loop().time() > deadline:
                raise NotStarted("its server isn't reachable")
            await asyncio.sleep(0.05)
        if known != self._tool(server_id, tool_name):
            # The call, and perhaps its approval, was made for the tool as it was.
            raise NotStarted("its server was restarted and now offers a different version of this tool")
        return session

    async def _answer(self, session: ClientSession, call: asyncio.Future) -> Any:
        """Wait for the result. A server that was restarted meanwhile will never send it."""
        try:
            while not (await asyncio.wait({call}, timeout=_CHECK_SECONDS))[0]:
                if await self._check(session) == GONE and not call.done():
                    raise ConnectionError("the server was restarted during the call; it may have taken effect")
            return call.result()
        finally:
            call.cancel()

    def _tool(self, server_id: str, name: str) -> Dict[str, Any] | None:
        return next((t for t in self._tools.get(server_id, []) if t["name"] == name), None)

    async def call_tool(self, server_id: str, tool_name: str, arguments: Dict[str, Any]) -> Any:
        self._calls[server_id] = self._calls.get(server_id, 0) + 1
        try:
            session = await self._ready_session(server_id, tool_name)
            async with asyncio.timeout(_TOOL_TIMEOUT_SECONDS):
                result = await self._answer(session, asyncio.ensure_future(session.call_tool(tool_name, arguments)))
        except TimeoutError:
            raise TimeoutError(
                f"MCP tool {tool_name} gave no answer in {_TOOL_TIMEOUT_SECONDS} s; it may still have taken effect"
            ) from None
        finally:
            self._calls[server_id] -= 1
        return result.content

    def get_all_mcp_tools_metadata(self) -> List[Dict[str, Any]]:
        """Return all discovered tools from all active MCP servers as UI metadata."""
        all_tools = []
        for server_id, tools in self._tools.items():
            # Use a shorter identifier to help LLM tool calling (uuid[:8])
            short_id = server_id[:8]
            for tool_info in tools:
                all_tools.append({
                    "id": f"mcp_{short_id}_{tool_info['name']}",
                    "name": f"MCP: {tool_info['name']}",
                    "description": f"[{server_id}] {tool_info['description']}",
                    "category": "mcp",
                    "is_dangerous": False
                })
        return all_tools

    def server_location(self, tool_id: str) -> tuple[Optional[str], Optional[str]]:
        """(transport, url) of the server behind an MCP tool id; (None, None) if unknown."""
        short_id = tool_id.split("_", 2)[1] if tool_id.count("_") >= 2 else ""
        server = next((s for sid, s in self._servers.items() if sid[:8] == short_id), None)
        return (server.transport_type, server.url) if server else (None, None)

    def get_langchain_tool(self, tool_id: str) -> Optional[BaseTool]:
        """Wrap a specific MCP tool into a LangChain StructuredTool."""
        if not tool_id.startswith("mcp_"):
            return None
        
        parts = tool_id.split("_", 2)
        if len(parts) < 3:
            return None
        
        short_id, tool_name = parts[1], parts[2]
        # Find the full server_id from the short_id
        server_id = next((sid for sid in self._tools.keys() if sid[:8] == short_id), None)
        if not server_id:
            return None
            
        server_tools = self._tools.get(server_id, [])
        tool_info = next((t for t in server_tools if t["name"] == tool_name), None)
        
        if not tool_info:
            return None

        # Build dynamic Pydantic model for LangChain's StructuredTool
        # This ensures the LLM sees the correct parameters instead of generic kwargs
        schema = tool_info.get("input_schema", {})
        properties = schema.get("properties", {})
        required = schema.get("required", [])

        field_definitions = {}
        for prop_name, prop_details in properties.items():
            # Basic type mapping
            prop_type = Any
            mcp_type = prop_details.get("type")
            if mcp_type == "string":
                prop_type = str
            elif mcp_type == "number":
                prop_type = float
            elif mcp_type == "integer":
                prop_type = int
            elif mcp_type == "boolean":
                prop_type = bool
            elif mcp_type == "object":
                prop_type = Dict[str, Any]
            elif mcp_type == "array":
                prop_type = List[Any]
            
            # Use Ellipsis (...) for required fields, None for optional
            default_val = ... if prop_name in required else None
            field_definitions[prop_name] = (
                prop_type, 
                Field(default=default_val, description=prop_details.get("description", ""))
            )

        # Create the model
        args_schema = create_model(f"{tool_name}Schema", **field_definitions) if field_definitions else None

        async def _call(**kwargs):
            return await self.call_tool(server_id, tool_name, kwargs)

        return StructuredTool.from_function(
            func=None,
            coroutine=_call,
            name=tool_id,
            description=tool_info["description"],
            args_schema=args_schema
        )

    async def sync_active_servers(self, db: AsyncSession):
        """Restore connections to all active MCP servers."""
        result = await db.execute(select(MCPServer).where(MCPServer.is_active == True))
        active_servers = result.scalars().all()
        
        for server in active_servers:
            await self.connect_server(server, keep_trying=True)

# Global singleton
mcp_manager = MCPManager()
