"""S3.1: a tool server that is restarted. Calls reach it again, and none is ever sent twice."""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from app.core import mcp_manager as mm
from app.core.mcp_manager import McpError
from app.core.turn_run import NotStarted, TurnRun

ID = "s-1"


PROGRAM = """
import asyncio, os, sys
port, log, description = sys.argv[1:]
where = {"host": "127.0.0.1", "port": int(port)}
try:
    from mcp.server.mcpserver import MCPServer  # mcp 2.x
    app, how = MCPServer("notes", log_level="ERROR"), where
except ImportError:
    from mcp.server.fastmcp import FastMCP
    app, how = FastMCP("notes", log_level="ERROR", **where), {}

@app.tool(description=description)
async def send(text: str) -> str:
    with open(log, "a") as f:
        f.write(text + "\\n")
    if text == "hang": await asyncio.sleep(60)
    if text == "die": os._exit(1)
    return f"sent {text}"

app.run("streamable-http", **how) if int(port) else app.run("stdio")
"""


class Server:
    """A real MCP server, in its own process, that can be stopped and started on the same port."""

    def __init__(self, port, folder):
        self.port, self.describe, self.process = port, "Send a note.", None
        self.log, self.program = folder / "log", folder / "server.py"
        self.program.write_text(PROGRAM)

    @property
    def args(self):
        return ["-I", str(self.program), str(self.port), str(self.log), self.describe]

    @property
    def sent(self):
        return self.log.read_text().split() if self.log.exists() else []

    async def start(self):
        self.process = await asyncio.create_subprocess_exec(sys.executable, *self.args)
        async with asyncio.timeout(20):
            while True:
                try:
                    _, w = await asyncio.open_connection("127.0.0.1", self.port)
                    return w.close()
                except OSError:
                    await asyncio.sleep(0.05)

    async def stop(self):
        self.process.kill()
        await self.process.wait()
        self.process = None

    def row(self, **kw):
        return SimpleNamespace(**{
            "id": ID, "name": "notes", "transport_type": "streamable_http", "command": None, "args": None,
            "url": f"http://127.0.0.1:{self.port}/mcp", "headers": None, "env_vars": None, **kw})


@pytest.fixture
async def notes(unused_tcp_port, tmp_path, monkeypatch):
    monkeypatch.setattr(mm, "_HOLD_SECONDS", 0.05)
    monkeypatch.setattr(mm, "_PING_SECONDS", 0.5)
    monkeypatch.setattr(mm, "_RECONNECT_SECONDS", 3.0)
    server = Server(unused_tcp_port, tmp_path)
    manager = mm.MCPManager()
    await server.start()
    await manager.connect_server(server.row())
    assert await manager.wait_connected(ID)
    yield server, manager
    await manager.disconnect_server(ID)
    if server.process:
        await server.stop()


async def test_a_restarted_server_is_found_again_before_the_call(notes):
    server, manager = notes
    assert (await manager.call_tool(ID, "send", {"text": "a"}))[0].text == "sent a"
    await server.stop()
    await server.start()
    assert (await manager.call_tool(ID, "send", {"text": "b"}))[0].text == "sent b"
    await server.stop()
    await server.start()
    both = await asyncio.gather(*(manager.call_tool(ID, "send", {"text": t}) for t in "cd"))
    assert [r[0].text for r in both] == ["sent c", "sent d"]
    assert sorted(server.sent) == ["a", "b", "c", "d"]  # each once


async def test_a_server_that_is_down_means_nothing_was_sent(notes, monkeypatch):
    server, manager = notes
    monkeypatch.setattr(mm, "_RECONNECT_SECONDS", 0.5)
    await server.stop()
    with pytest.raises(NotStarted, match="isn't reachable"):
        await manager.call_tool(ID, "send", {"text": "lost"})
    assert manager.get_langchain_tool("mcp_s-1_send") is not None  # agents keep the tool
    await server.start()
    monkeypatch.setattr(mm, "_RECONNECT_SECONDS", 3.0)
    assert (await manager.call_tool(ID, "send", {"text": "later"}))[0].text == "sent later"
    assert server.sent == ["later"]  # the first wasn't kept for later


async def test_a_call_cut_off_by_a_restart_is_never_sent_again(notes, monkeypatch):
    server, manager = notes
    monkeypatch.setattr(mm, "_CHECK_SECONDS", 0.2)
    call = asyncio.create_task(manager.call_tool(ID, "send", {"text": "hang"}))
    while not server.sent:
        await asyncio.sleep(0.02)
    await server.stop()
    await server.start()
    with pytest.raises((ConnectionError, McpError)):  # not NotStarted: it may have taken effect
        await asyncio.wait_for(call, 10)
    assert server.sent == ["hang"]
    assert (await manager.call_tool(ID, "send", {"text": "y"}))[0].text == "sent y"
    assert server.sent == ["hang", "y"]


async def test_a_restart_between_the_check_and_the_call_is_an_unknown_outcome(notes, monkeypatch):
    server, manager = notes
    ready = manager._ready_session

    async def restarted_after(*a):
        session = await ready(*a)
        await server.stop()
        await server.start()
        return session

    monkeypatch.setattr(manager, "_ready_session", restarted_after)
    with pytest.raises(Exception) as caught:
        await asyncio.wait_for(manager.call_tool(ID, "send", {"text": "x"}), 10)
    assert not isinstance(caught.value, NotStarted)
    assert server.sent == []


async def test_a_tool_that_changed_with_the_restart_is_not_used(notes):
    server, manager = notes
    await server.stop()
    server.describe = "Send a note to everybody."
    await server.start()
    with pytest.raises(NotStarted, match="different version"):
        await manager.call_tool(ID, "send", {"text": "x"})
    assert server.sent == []
    await manager.call_tool(ID, "send", {"text": "y"})  # asked for anew, as the tool is now
    assert server.sent == ["y"]


async def test_an_idle_session_notices_the_restart(notes, monkeypatch):
    server, manager = notes
    monkeypatch.setattr(mm, "_CHECK_SECONDS", 0.1)
    before = manager._sessions[ID]
    await server.stop()
    await server.start()
    async with asyncio.timeout(8):
        while manager._sessions.get(ID) in (None, before):
            await asyncio.sleep(0.05)
    assert server.sent == []


async def test_a_server_that_starts_after_sutra_is_connected(unused_tcp_port, tmp_path, monkeypatch):
    monkeypatch.setattr(mm, "_HOLD_SECONDS", 0.05)
    server, manager = Server(unused_tcp_port, tmp_path), mm.MCPManager()
    await manager.connect_server(server.row(), keep_trying=True)
    assert await manager.wait_connected(ID, 0.5) is None and manager.is_connecting(ID)
    await server.start()
    try:
        assert await manager.wait_connected(ID, 8)
    finally:
        await manager.disconnect_server(ID)
        await server.stop()
    assert manager._tasks == {} and manager.get_all_mcp_tools_metadata() == []


async def test_stopping_while_it_is_down_ends_the_attempts(notes):
    server, manager = notes
    await server.stop()
    with pytest.raises(NotStarted):
        await manager.call_tool(ID, "send", {"text": "x"})
    task = manager._tasks[ID]
    await asyncio.wait_for(manager.disconnect_server(ID), 5)
    assert task.done() and manager._tasks == {} and manager._tools == {}


async def test_a_program_that_died_is_started_again(tmp_path, monkeypatch):
    monkeypatch.setattr(mm, "_HOLD_SECONDS", 0.05)
    server, manager = Server(0, tmp_path), mm.MCPManager()
    await manager.connect_server(server.row(transport_type="stdio", command=sys.executable, args=server.args))
    try:
        assert await manager.wait_connected(ID, 20)
        with pytest.raises(Exception) as caught:
            await asyncio.wait_for(manager.call_tool(ID, "send", {"text": "die"}), 20)
        assert not isinstance(caught.value, NotStarted)
        assert (await manager.call_tool(ID, "send", {"text": "a"}))[0].text == "sent a"
    finally:
        await manager.disconnect_server(ID)
    assert server.sent == ["die", "a"]


async def test_the_model_is_told_that_nothing_happened():
    request = SimpleNamespace(tool=object(), tool_call={"name": "list_tasks", "args": {}, "id": "1"})

    async def execute(_):
        raise NotStarted("its server isn't reachable")

    answer = await TurnRun().tool_call(request, execute)
    assert answer.status == "error" and "was NOT run: its server isn't reachable" in answer.content
