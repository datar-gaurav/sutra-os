"""S1.7: thinking control, empty answers, and retries that never repeat a tool.

Uses a scripted OpenAI-compatible server on localhost and the real orchestrator,
agent graph and chat model.
"""

import asyncio
import json

import pytest
from aiohttp import web
from langchain_core.tools import tool

from app.agents import factory
from app.core import orchestrator as orch_mod
from app.core import thinking
from app.core.agent_manager import agent_manager
from app.core.callbacks import UsageCallbackHandler
from app.core.chat_models import EmptyCompletionError
from app.core.llm_registry import llm_registry
from app.core.orchestrator import orchestrator
from app.core.priority import background_scope, priority_gate
from app.core.system_settings import sys_settings

TOOL_CALL = {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "send_note", "arguments": "{}"}}]}


def text(t):
    return {"content": t}


THOUGHT = {"reasoning_content": "hmm"}


class Server:
    """Answers each request with the next scripted step."""

    def __init__(self):
        self.script, self.requests, self.closed = [], [], 0

    async def handle(self, request):
        body = await request.json()
        self.requests.append(body)
        step = self.script.pop(0) if self.script else [text("ok")]
        if isinstance(step, int):
            return web.json_response({"error": {"message": "busy"}}, status=step)
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        try:
            for delta in step:
                if delta == "hang":
                    await asyncio.sleep(30)
                chunk = {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
                         "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
            chunk["choices"] = [{"index": 0, "delta": {}, "finish_reason": "stop"}]
            await resp.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())
        except (ConnectionError, asyncio.CancelledError):
            self.closed += 1
            raise
        return resp


async def _serve():
    server = Server()
    app = web.Application()
    app.router.add_post("/v1/chat/completions", server.handle)
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    server.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1"
    return server, runner


@pytest.fixture
async def env(monkeypatch):
    sent = []
    monkeypatch.setattr("app.core.circuit_breaker._breakers", {})  # failures of one test are not the next one's

    @tool
    def send_note() -> str:
        """Send a note."""
        sent.append(1)
        return "sent"

    monkeypatch.setattr(factory, "get_tools_by_ids", lambda ids, agent_id=None: [send_note] if "send_note" in ids else [])

    async def no_db(self, *a, **k):
        return None

    async def no_usage(*a, **k):
        return None

    monkeypatch.setattr(UsageCallbackHandler, "on_chat_model_start", no_db)
    monkeypatch.setattr("app.core.usage_tracker.record_usage", no_usage)
    monkeypatch.setattr(orch_mod.prompt_cache, "should_cache", lambda _m: False)
    monkeypatch.setitem(sys_settings._overrides, "llm_retry_base_delay", 0.01)
    monkeypatch.setattr(thinking, "stats", {})
    main, r1 = await _serve()
    backup, r2 = await _serve()
    for name, server in (("guard-main", main), ("guard-backup", backup)):
        llm_registry.register_provider(name, "openai_compatible", base_url=server.url)
    started = []

    async def agent(tools=("send_note",), **extra):
        aid = f"guard-{len(started)}"
        started.append(aid)
        result = await agent_manager.start_agent({
            "id": aid, "name": aid, "llm_provider": "guard-main", "llm_model": "m", "max_tokens": 100,
            "enabled_tools": list(tools), "capabilities": {"agent_delegation": False}, **extra,
        })
        assert result["status"] == "running", result
        return aid

    yield type("Env", (), {"main": main, "backup": backup, "sent": sent, "agent": staticmethod(agent), "mp": monkeypatch})
    for aid in started:
        await agent_manager.stop_agent(aid)
    for name in ("guard-main", "guard-backup"):
        llm_registry.unregister_provider(name)
    await r1.cleanup()
    await r2.cleanup()


async def stream(aid, message="hi"):
    return [c async for c in orchestrator.stream_message(aid, message)]


def said(chunks):
    return "".join(c["content"] for c in chunks if c["type"] == "token")


def thinking_flag(request):
    return request.get("chat_template_kwargs", {}).get("enable_thinking")


# ── Thinking ─────────────────────────────────────────────────────────────────


async def test_thinking_follows_the_kind_of_request(env):
    with_tools, plain = await env.agent(), await env.agent(tools=())
    await stream(with_tools)
    assert thinking_flag(env.main.requests[-1]) is False  # choosing tools
    await stream(plain)
    assert thinking_flag(env.main.requests[-1]) is None   # ordinary chat: model decides
    with thinking.request_kind(thinking.VOICE):
        await stream(plain)
    assert thinking_flag(env.main.requests[-1]) is False
    with thinking.request_kind(thinking.MEMORY_EXTRACTION):
        await llm_registry.get_chat_model("guard-main", "m").ainvoke("x")
    assert thinking_flag(env.main.requests[-1]) is False


async def test_thinking_can_be_set_per_model(env):
    env.mp.setitem(sys_settings._overrides, "model_thinking", '{"*": {"chat": "off"}, "m": {"tool_selection": "on"}}')
    await stream(await env.agent())
    assert thinking_flag(env.main.requests[-1]) is True
    await stream(await env.agent(tools=()))
    assert thinking_flag(env.main.requests[-1]) is False
    env.mp.setitem(sys_settings._overrides, "model_thinking", '{"m": {"control": "none"}}')
    agent = await env.agent()
    await stream(agent)
    assert thinking_flag(env.main.requests[-1]) is None


@pytest.mark.parametrize("raw", ["[]", "{", '{"m": {"voice": "maybe"}}', '{"m": {"song": "off"}}', '{"m": 1}'])
def test_bad_thinking_settings_are_rejected(raw):
    with pytest.raises(ValueError):
        thinking.parse_policy(raw)


async def test_cloud_apis_get_no_unknown_fields():
    llm_registry.register_provider("guard-cloud", "openai_compatible", api_key="x", base_url="https://api.example.com/v1")
    try:
        assert thinking.control_for("guard-cloud", "m") == "none"
    finally:
        llm_registry.unregister_provider("guard-cloud")


async def test_a_server_that_ignores_the_setting_is_reported(env):
    env.main.script = [[THOUGHT, text("answer")], [text("answer")]]
    aid = await env.agent()
    assert said(await stream(aid)) == "answer"
    await stream(aid)
    assert thinking.stats["m"] == {"off_ignored": 1, "off_honored": 1}


# ── Empty answers ────────────────────────────────────────────────────────────


async def test_empty_answer_is_retried_without_thinking(env):
    env.main.script = [[THOUGHT, THOUGHT], [text("here "), text("you go")]]
    chunks = await stream(await env.agent(tools=()))
    assert said(chunks) == "here you go" and chunks[-1]["type"] == "done"
    first, second = env.main.requests
    assert thinking_flag(first) is None and thinking_flag(second) is False
    assert (second.get("max_tokens") or second.get("max_completion_tokens")) == 512


@pytest.mark.parametrize("streaming", [True, False])
async def test_two_empty_answers_are_an_error_not_silence(env, streaming):
    env.main.script = [[text("")], [text("  ")]]
    aid = await env.agent()
    if streaming:
        assert [c["type"] for c in await stream(aid)] == ["model", "error"]
    else:
        result = await orchestrator.route_message(aid, "hi")
        assert result["error"] and "empty" in result["output"]
    assert len(env.main.requests) == 2 and env.sent == []


@pytest.mark.parametrize("streaming", [True, False])
async def test_empty_summary_after_a_tool_reports_the_tool_and_does_not_repeat_it(env, streaming):
    env.main.script = [[TOOL_CALL], [text("")], [text("")]]
    aid = await env.agent()
    if streaming:
        chunks = await stream(aid)
        assert chunks[-1]["type"] == "done"
        out = said(chunks)
    else:
        result = await orchestrator.route_message(aid, "hi")
        assert not result.get("error")
        out = result["output"]
    assert "send_note" in out and "not repeated" in out and env.sent == [1]


async def test_empty_reply_never_returns_an_older_one(env):
    env.main.script = [[text("")], [text("")]]
    history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "OLD REPLY"}]
    result = await orchestrator.route_message(await env.agent(), "hi", chat_history=history)
    assert result["error"] and "OLD REPLY" not in result["output"]


# ── Failures after a tool ran ────────────────────────────────────────────────


async def test_retry_after_timeout_continues_after_the_tool(env):
    env.mp.setitem(sys_settings._overrides, "llm_request_timeout_seconds", 1)
    env.main.script = [[TOOL_CALL], ["hang"], [text("done")]]
    result = await orchestrator.route_message(await env.agent(), "hi")
    assert result["output"] == "done" and env.sent == [1]
    assert [m["role"] for m in env.main.requests[2]["messages"]][-2:] == ["assistant", "tool"]


@pytest.mark.parametrize("failure", [503, ["hang"]])
@pytest.mark.parametrize("after_tool", [False, True])
async def test_standard_agent_falls_back_once_on_503_and_timeout(env, failure, after_tool):
    env.mp.setitem(sys_settings._overrides, "llm_request_timeout_seconds", 1)
    env.main.script = [[TOOL_CALL], failure] if after_tool else [failure]
    env.backup.script = [[text("from backup")]]
    aid = await env.agent(fallback_provider="guard-backup", fallback_model="m2")
    assert said(await stream(aid)) == "from backup"
    assert len(env.sent) == int(after_tool) and len(env.backup.requests) == 1


@pytest.mark.parametrize("failure", [503, ["hang"]])
async def test_private_agent_reports_503_and_timeout_and_never_falls_back(env, failure):
    env.mp.setitem(sys_settings._overrides, "llm_request_timeout_seconds", 1)
    env.main.script = [[TOOL_CALL], failure]
    aid = await env.agent(fallback_provider="guard-backup", fallback_model="m2", execution_profile="private_local",
                          capabilities={"external_network": True})
    chunks = await stream(aid)
    assert chunks[-1]["type"] == "error" and "already done in this turn: send_note" in chunks[-1]["content"]
    assert env.sent == [1] and env.backup.requests == []


@pytest.mark.parametrize("failure", [503, [text("")]])
async def test_smart_routing_moves_on_without_repeating_the_tool(env, failure):
    choices = [("guard-main", "m", 24), ("guard-backup", "m2", 24)]

    async def acquire(_purpose, _tokens, _db, exclude=None):
        return next(c for c in choices if c[:2] not in (exclude or set()))

    async def finalize(*a):
        return None

    env.mp.setattr("app.core.llm_queue.acquire_model", acquire)
    env.mp.setattr("app.core.llm_queue.finalize_usage", finalize)
    env.mp.setattr(orch_mod, "first_choice", lambda *a: asyncio.sleep(0, ("guard-main", "m")))
    env.mp.setattr(orch_mod, "_fetch_memory_context", lambda *a: asyncio.sleep(0, ""))
    for name in ("_check_daily_token_budget", "_save_trace"):
        env.mp.setattr(orch_mod.Orchestrator, name, lambda self, *a, **k: asyncio.sleep(0))
    env.mp.setattr(orch_mod.Orchestrator, "_route_skills", lambda self, *a, **k: asyncio.sleep(0, []))
    env.mp.setattr(orch_mod, "_release_connection", lambda db: asyncio.sleep(0))
    # An empty answer before any tool ran also moves on.
    env.main.script = [[TOOL_CALL], failure] if failure == 503 else [failure, failure]
    env.backup.script = [[text("from backup")]]
    aid = await env.agent(purpose_id="p")

    async def no_others(*_a):
        return False

    monkeypatch.setattr("app.core.orchestrator.others_can_answer", no_others)
    chunks = [c async for c in orchestrator.stream_message(aid, "hi", db=object())]
    assert [c.get("instead_of") for c in chunks if c["type"] == "model"] == [None, {"provider": "guard-main", "model": "m"}]
    assert said(chunks) == "from backup" and len(env.sent) == (1 if failure == 503 else 0)


@pytest.mark.parametrize("text_of_error", ["503 from mail server", "413 attachment too large"])
async def test_a_tool_that_failed_midway_is_not_run_again(env, text_of_error):
    @tool
    def send_note() -> str:
        """Send a note."""
        env.sent.append(1)
        raise ConnectionError(text_of_error)  # looks retryable; the mail may be out

    env.mp.setattr(factory, "get_tools_by_ids", lambda ids, agent_id=None: [send_note])
    env.main.script = [[TOOL_CALL], [TOOL_CALL], [TOOL_CALL]]
    result = await orchestrator.route_message(await env.agent(), "hi")
    assert result["error"] and env.sent == [1]


async def test_delegated_agent_keeps_its_own_checkpoint(env):
    env.mp.setitem(sys_settings._overrides, "llm_request_timeout_seconds", 1)
    helper = await env.agent(tools=())

    @tool
    async def send_note() -> str:
        """Ask the helper."""
        env.sent.append(1)
        return (await orchestrator.route_message(helper, "inner"))["output"]

    env.mp.setattr(factory, "get_tools_by_ids", lambda ids, agent_id=None: [send_note] if "send_note" in ids else [])
    # outer tool call; inner fails, then succeeds; outer fails, then succeeds
    env.main.script = [[TOOL_CALL], ["hang"], [text("inner answer")], ["hang"], [text("outer answer")]]
    result = await orchestrator.route_message(await env.agent(), "outer")
    assert result["output"] == "outer answer" and env.sent == [1]
    assert env.main.requests[-1]["messages"][-1]["content"] == "inner answer"


# ── Interrupting background work ─────────────────────────────────────────────


@pytest.mark.parametrize("enabled", [True, False])
async def test_background_call_yields_to_the_user_and_resumes(env, enabled):
    env.mp.setitem(sys_settings._overrides, "background_interrupt_inference", enabled)
    env.mp.setattr("app.core.chat_models._QUIET_SECONDS", 0.05)
    env.main.script = [[TOOL_CALL], [text("partial"), "hang"] if enabled else [text("finished")], [text("finished")]]
    aid = await env.agent()

    async def job():
        with background_scope():
            return await orchestrator.route_message(aid, "work")

    task = asyncio.create_task(job())
    while len(env.main.requests) < 2:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    with priority_gate.foreground():
        await asyncio.sleep(0.2)
        assert env.main.closed == int(enabled)  # the server's slot is free
    result = await asyncio.wait_for(task, 5)
    assert result["output"] == "finished" and env.sent == [1]


async def test_background_work_is_not_starved(env):
    env.mp.setitem(sys_settings._overrides, "background_interrupt_inference", True)
    env.mp.setattr("app.core.chat_models._QUIET_SECONDS", 0.0)
    calls = []

    async def work():
        calls.append(1)
        await asyncio.sleep(0.05)
        return "done"

    from app.core.chat_models import _yielding

    async def pester():
        while True:
            with priority_gate.foreground():
                await asyncio.sleep(0.005)
            await asyncio.sleep(0.005)

    user = asyncio.create_task(pester())
    with background_scope():
        assert await asyncio.wait_for(_yielding(work), 5) == "done"
    user.cancel()
    assert len(calls) == 4


def test_empty_completion_counts_as_retriable_but_unsafe_does_not():
    from app.core.model_errors import is_retriable
    from app.core.turn_run import UnsafeToRetry

    assert is_retriable(EmptyCompletionError("x"))
    assert not is_retriable(UnsafeToRetry("503"))


def _api_error(status, text="", code=None, library="openai"):
    import importlib

    import httpx

    sdk = importlib.import_module(library)
    response = httpx.Response(status, request=httpx.Request("POST", "http://model/v1"))
    return sdk.APIStatusError(text, response=response, body={"error": {"code": code, "message": text}})


NOT_FROM_A_MODEL = [
    "'mcp_0bd413a4_send_note' failed", "Error code: 413", "429 rate limit", "file does not exist", "not available",
    "503 from mail server", "quota", "attachment too large", "context_length", "timed out", "capacity 4290",
]


@pytest.mark.parametrize("text_of_error", NOT_FROM_A_MODEL)
def test_text_alone_never_causes_a_retry(text_of_error):
    """Only a model client's own error may start a turn again; any other text can say anything."""
    from app.core.model_errors import is_rate_limited, is_retriable, is_too_large
    from app.core.turn_run import mark_tool_error

    for error in (RuntimeError(text_of_error), KeyError(text_of_error), OSError(text_of_error)):
        assert not (is_too_large(error) or is_retriable(error) or is_rate_limited(error))
    for status in (413, 429, 503):  # a tool can use the same libraries as the models
        error = _api_error(status, text_of_error)
        assert is_too_large(error) or is_retriable(error)
        mark_tool_error(error, "mcp_0bd413a4_send_note")
        assert not (is_too_large(error) or is_retriable(error) or is_rate_limited(error))


@pytest.mark.parametrize("library", ["openai", "anthropic", "groq"])
def test_model_errors_are_told_apart_by_status_and_code(library):
    from app.core.model_errors import is_rate_limited, is_retriable, is_too_large

    def kinds(status, text="", code=None):
        e = _api_error(status, text, code, library)
        return is_too_large(e), is_retriable(e), is_rate_limited(e)

    assert kinds(413) == (True, False, False)
    assert kinds(400, code="context_length_exceeded") == (True, False, False)
    assert kinds(400, "request (9000 tokens) exceeds the available context size", "exceed_context_size_error")[0]
    assert kinds(429) == (False, True, True)
    assert kinds(503) == kinds(404) == kinds(529) == (False, True, False)
    assert kinds(400, "Your credit balance is too low") == (False, True, False)
    for status in (400, 401, 422):  # numbers inside other text mean nothing
        assert kinds(status, "bad argument 'mcp_0bd413a4_x', id 4290, field 503") == (False, False, False)


def test_google_errors_without_a_status_are_read_by_phrase():
    from langchain_google_genai.chat_models import ChatGoogleGenerativeAIError

    from app.core.model_errors import is_rate_limited, is_retriable

    busy = ChatGoogleGenerativeAIError("Error calling model 'g' (RESOURCE_EXHAUSTED): 429 RESOURCE_EXHAUSTED")
    assert is_retriable(busy) and is_rate_limited(busy)
    assert not is_retriable(ChatGoogleGenerativeAIError("Invalid argument: id 4290503"))


async def test_a_workflow_does_not_retry_after_an_action(env, monkeypatch):
    from app.core import workflow_engine

    async def no_wait(_s):
        return None

    class NoDb:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr("app.db.session.async_session_factory", NoDb)
    env.main.script = [[TOOL_CALL], ["hang"]]
    out = await workflow_engine._invoke_agent(await env.agent(), "hi", max_retries=2, timeout_seconds=2)
    assert "Not tried again" in out and env.sent == [1]
