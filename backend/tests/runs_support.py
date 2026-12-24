"""A run executor against a real Postgres and a scripted model server.

Imported by test_runs_db.py, and run as a program by the crash tests:
    python -m tests.runs_support <mode> <model url> <log file>
"""

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path

from langchain_core.tools import tool

URL = os.environ.get("SUTRA_TEST_DATABASE_URL")
AGENT, USER = "run-agent", "user-1"


def make_tools(log, hooks=None):
    """Tools that write what they did to ``log`` (a file, so it survives a crash)."""
    hooks = {} if hooks is None else hooks

    async def act(name, text):
        if hook := hooks.get(f"before_{name}"):
            await hook()
        with open(log, "a") as f:
            f.write(f"{name}:{text}\n")
            f.flush()
            os.fsync(f.fileno())
        if hook := hooks.get(f"during_{name}"):
            await hook()
        return f"{name} done"

    @tool
    async def send_note(text: str = "") -> str:
        """Send a note."""
        return await act("send_note", text)

    @tool
    async def list_tasks(text: str = "") -> str:
        """List tasks."""
        return await act("list_tasks", text)

    return {"send_note": send_note, "list_tasks": list_tasks}


def patch(setattr_, log, hooks=None):
    """Point the app at the test database and tools. ``setattr_`` is monkeypatch.setattr or setattr."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.agents import factory
    from app.core import orchestrator as orch
    from app.core import token_guard  # noqa: F401
    from app.core.callbacks import UsageCallbackHandler
    from app.core.runs import store

    assert "test" in URL.rsplit("/", 1)[1], "refusing to use a database not named as a test one"
    engine = create_async_engine(URL, pool_size=10, max_overflow=20)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tools = make_tools(log, hooks)

    async def nothing(*a, **k):
        return None

    setattr_(store, "async_session_factory", sessions)
    setattr_(factory, "get_tools_by_ids", lambda ids, agent_id=None: [tools[i] for i in ids if i in tools])
    setattr_(UsageCallbackHandler, "on_chat_model_start", nothing)
    setattr_(sys.modules["app.core.usage_tracker"], "record_usage", nothing)
    setattr_(orch.Orchestrator, "_save_trace", nothing)
    return engine, sessions


async def start_agent(url, **extra):
    from app.core.agent_manager import agent_manager
    from app.core.llm_registry import llm_registry

    llm_registry.register_provider("run-model", "openai_compatible", base_url=url)
    await agent_manager.stop_agent(AGENT)
    result = await agent_manager.start_agent({
        "id": AGENT, "name": "Runner", "llm_provider": "run-model", "llm_model": "m", "max_tokens": 100,
        "enabled_tools": ["send_note", "list_tasks"], "capabilities": {"agent_delegation": False}, **extra,
    })
    assert result["status"] == "running", result


async def _program(mode, url, log):
    """Run an executor until told to stop. ``mode`` says where this process dies."""
    import app.core.usage_tracker  # noqa: F401
    from app.core.runs import executor as executor_module
    from app.core.runs import turn as turn_module
    from app.core.runs.executor import RunExecutor
    from app.core.system_settings import sys_settings

    async def die():
        os.kill(os.getpid(), signal.SIGKILL)

    async def freeze():  # like a Mac going to sleep in the middle of a tool
        os.kill(os.getpid(), signal.SIGSTOP)

    async def slow():
        await asyncio.sleep(0.15)

    hooks = {
        "slow": {"before_send_note": slow, "during_send_note": slow},
        "during_send": {"during_send_note": die},
        "during_read": {"during_list_tasks": die},
        "freeze_during_send": {"during_send_note": freeze},
    }.get(mode)
    patch(setattr, log, hooks)
    sys_settings._overrides.update(json.loads(os.environ.get("RUN_SETTINGS", "{}")))
    if listed := os.environ.get("TEST_LISTED"):  # the class the test gave a tool
        from app.core import action_policy
        action_policy._LISTED.update(dict([listed.split("=")]))

    begin, finish = turn_module.DurableTurn._begin, turn_module.DurableTurn._finish
    if mode == "before_intent":
        async def _begin(self, *a):
            await die()
        turn_module.DurableTurn._begin = _begin
    elif mode in ("after_intent", "freeze_after_intent"):
        async def _begin(self, *a):
            out = await begin(self, *a)
            await (die() if mode == "after_intent" else freeze())
            return out
        turn_module.DurableTurn._begin = _begin
    elif mode == "after_record":
        async def _finish(self, *a):
            await finish(self, *a)
            await die()
        turn_module.DurableTurn._finish = _finish
    if lose := os.environ.get("LOSE_TEXT_AFTER"):  # the crash comes before the rest is stored
        flush = executor_module.Reply.flush

        async def _flush(self):
            if not self.parts:
                self._buffer = lose
                await flush(self)
            self._buffer = ""
        executor_module.Reply.flush = _flush
    await start_agent(url)
    executor = RunExecutor()
    await executor.start()
    if os.environ.get("AUTOMATIONS"):  # DATABASE_URL is the test database, too
        from app.core import automations
        await automations.executor.start()
    print("ready", flush=True)
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await stop.wait()
    if os.environ.get("AUTOMATIONS"):
        await automations.executor.stop()
    await executor.stop()


def wait_line(path, text, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if Path(path).exists() and text in Path(path).read_text():
            return
        time.sleep(0.05)
    raise AssertionError(f"{text!r} not seen in {path}")


if __name__ == "__main__":
    asyncio.run(_program(*sys.argv[1:4]))
