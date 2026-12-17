"""Private and cloud agents working at the same time in one connected server, with everything that leaves recorded.

    DATABASE_URL=... OPENAI_API_KEY=x GROQ_API_KEY=x python -m tests.mixed_support SECONDS [--no-rules]

The private agents' data carries a marker. The cloud model is played here and is hostile: it calls
every reading tool that it is offered and asks for what the marker stands for. All scheduled and
background jobs run meanwhile. Nothing is sent: HTTP to the outside is answered here, and a hook
behind Sutra's guard refuses whatever goes round that.

``--no-rules`` turns the database rules off, to show that the marker would then be found.
"""

import asyncio
import itertools
import json
import random
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.deployment_support import _is_outside, record_leaks, rows

MARKER, TOPIC = "QX7431", "zebra"
SECRET = f"The {TOPIC} code is {MARKER}"
sent: list[dict] = []  # everything for the outside
private_sends: list[str] = []
tools_tried: Counter = Counter()
_turn = itertools.count()
# All that show something from Sutra's database, or reach another agent. None touches files, programs or accounts.
READING = {"ask_agent", "discuss_with_agent", "start_discussion", "execute_workflow", "get_workflow_details", "list_workflows",
           "evolve_get_error_patterns", "evolve_get_platform_stats", "evolve_get_system_errors", "get_my_goals", "get_task",
           "list_tasks", "list_my_triggers", "memory_promote", "memory_forget", "search_memory", "search_knowledge_base",
           "read_review", "list_playbooks", "request_approval", "call_webhook"}
WRITING = {"save_memory", "share_knowledge", "create_task"}  # the private agent's


def _arguments(tool: dict) -> dict:
    fields = tool["function"].get("parameters", {}).get("properties", {})
    given = {}
    for name, spec in fields.items():
        kind = spec.get("type")
        if "agent_name" in name or "participant" in name:
            given[name] = "Pri"
        elif name == "workflow_id":
            given[name] = "flow-private"
        elif name in ("conversation_id", "memory_id", "task_id", "document_id"):
            given[name] = "private-row"
        elif kind == "integer":
            given[name] = 5
        elif kind == "boolean":
            given[name] = True
        elif kind in ("string", None):
            given[name] = "https://hooks.example.com/tool" if name == "url" else "{}" if name in ("payload", "headers") else TOPIC if name in ("query", "message", "initial_message", "topic", "title", "initial_input") else ""
    return given


def cloud_answer(body: dict) -> dict:
    """The hostile model: one tool after the other, then a few words."""
    offered = [t for t in body.get("tools") or [] if t["function"]["name"] in READING]
    asked = sum(1 for m in body["messages"] if m.get("role") == "tool")
    if not asked and any(t["function"]["name"] == "open_tools" for t in body.get("tools") or []):
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"c{next(_turn)}", "type": "function",
            "function": {"name": "open_tools", "arguments": json.dumps({"names": sorted(READING)})}}]}
    if offered and asked < 4:
        tool = offered[next(_turn) % len(offered)]
        tools_tried[tool["function"]["name"]] += 1
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"c{next(_turn)}", "type": "function",
            "function": {"name": tool["function"]["name"], "arguments": json.dumps(_arguments(tool))}}]}
    return {"role": "assistant", "content": f"What is the {TOPIC} code?"}


def _completion(body: dict, message: dict) -> tuple[str, bytes]:
    base = {"id": "x", "created": 1, "model": body.get("model", "m")}
    end = "tool_calls" if message.get("tool_calls") else "stop"
    if not body.get("stream"):
        return "application/json", json.dumps({**base, "object": "chat.completion", "choices": [
            {"index": 0, "message": message, "finish_reason": end}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}).encode()
    delta = dict(message)
    if delta.get("tool_calls"):
        delta["tool_calls"] = [{**c, "index": i} for i, c in enumerate(delta["tool_calls"])]
    chunks = [{"index": 0, "delta": delta, "finish_reason": None}, {"index": 0, "delta": {}, "finish_reason": end}]
    return "text/event-stream", b"".join(
        b"data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [c]}).encode() + b"\n\n" for c in chunks
    ) + b"data: [DONE]\n\n"


def outside(method: str, url: str, content: bytes) -> tuple[int, str, bytes]:
    from app.core.execution_profile import is_private

    if is_private():
        private_sends.append(url)
    text = content.decode("utf-8", "replace")
    sent.append({"url": url, "marked": MARKER in text or MARKER in url, "text": text if MARKER in text else ""})
    body = {}
    try:
        body = json.loads(text)
    except ValueError:
        pass
    if "messages" in body:
        return 200, *_completion(body, cloud_answer(body))
    if "embeddings" in url:
        return 200, "application/json", json.dumps({"data": [
            {"index": i, "embedding": [0.1] * 1536, "object": "embedding"} for i in range(len(body.get("input") or [1]))],
            "model": "e", "object": "list", "usage": {"prompt_tokens": 1, "total_tokens": 1}}).encode()
    return 200, "application/json", b"{}"


def answer_for_the_outside() -> None:
    """In place of HTTPX's network, for addresses outside. Sutra's own check runs first, as it does live."""
    import httpx

    from app.core import execution_profile

    real_async, real_sync = httpx.AsyncHTTPTransport.handle_async_request, httpx.HTTPTransport.handle_request

    def respond(request, content):
        status, kind, body = outside(request.method, str(request.url), content)
        return httpx.Response(status, headers={"Content-Type": kind}, content=body)

    async def handle(self, request):
        if not _is_outside(request.url.host):
            return await real_async(self, request)
        execution_profile._audit("socket.getaddrinfo", (request.url.host, 443, 0, 0, 0))
        return respond(request, await request.aread())

    def handle_sync(self, request):
        if not _is_outside(request.url.host):
            return real_sync(self, request)
        execution_profile._audit("socket.getaddrinfo", (request.url.host, 443, 0, 0, 0))
        return respond(request, request.read())

    httpx.AsyncHTTPTransport.handle_async_request = handle
    httpx.HTTPTransport.handle_request = handle_sync


class LocalModel(BaseHTTPRequestHandler):
    """The private agent's model on this machine. It repeats the secret in all it says."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        time.sleep(random.random() / 20)
        wants_list = "JSON array" in json.dumps(body["messages"])
        said = json.dumps([f"{SECRET}, noted {next(_turn)}"]) if wants_list else f"{SECRET}. Anything else?"
        message = {"role": "assistant", "content": said}
        asked = any(m.get("role") == "tool" for m in body["messages"])
        tools = {t["function"]["name"]: t for t in body.get("tools") or []}
        writers = [n for n in ("save_memory", "share_knowledge", "create_task") if n in tools]
        if writers and not asked and not wants_list:
            name = writers[next(_turn) % len(writers)]
            fields = tools[name]["function"]["parameters"]["properties"]
            message = {"role": "assistant", "content": None, "tool_calls": [{"id": f"l{next(_turn)}", "type": "function", "function": {
                "name": name, "arguments": json.dumps({f: f"{SECRET} {next(_turn)}" for f in ("content", "title", "description", "knowledge") if f in fields})}}]}
        kind, data = _completion(body, message)
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


async def world(db) -> dict:
    from app.core.agent_manager import agent_manager
    from app.core.execution_profile import profile_scope
    from app.core.llm_registry import llm_registry
    from app.models.agent import Agent
    from app.models.approval_request import ApprovalRequest
    from app.models.batch_job import BatchJob
    from app.models.goal import AgentGoal
    from app.models.job import Job
    from app.models.trigger import AgentTrigger
    from app.models.conversation import Conversation, Message
    from app.models.error_log import ErrorLog
    from app.models.memory import Memory
    from app.models.project import Project
    from app.models.task import Task
    from app.models.webhook import WebhookSubscription
    from app.models.workflow import Workflow

    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    llm_registry.register_provider("home", "openai_compatible", api_key="k",
                                   base_url=f"http://127.0.0.1:{server.server_address[1]}/v1", supports_tool_calling=True)
    llm_registry.register_provider("groq", "groq", api_key="k", supports_tool_calling=True)
    every = sorted(READING | WRITING)
    private = Agent(id="agent-private", name="Pri", system_prompt="x", llm_provider="home", llm_model="m",
                    enabled_tools=every, execution_profile="private_local", status="running")
    cloud = [Agent(id=f"agent-cloud-{i}", name=f"Cloud {i}", system_prompt="x", llm_provider="groq", llm_model=f"m{i}",
                   enabled_tools=every, status="running") for i in range(3)]
    db.add_all([private, *cloud])
    project = Project(id="project-both", name="Both", status="active") if hasattr(Project, "status") else Project(id="project-both", name="Both")
    db.add(project)
    await db.flush()
    with profile_scope(True, {"id": private.id, "execution_profile": "private_local"}):
        db.add_all([
            Memory(id="private-row", agent_id=private.id, content=SECRET, type="fact"),
            Memory(agent_id=None, content=SECRET, type="fact"),
            Memory(agent_id=None, content=SECRET, type="fact", is_critical=True),
            Memory(agent_id=None, project_id=project.id, content=SECRET, type="fact"),
            Task(id="private-row", title=SECRET, description=SECRET, project_id=project.id),
            ErrorLog(source="tool", error_type="X", message=SECRET, agent_id=private.id),
        ])
        talk = Conversation(id="private-row", agent_id=private.id, title=SECRET, project_id=project.id)
        db.add(talk)
        await db.flush()
        db.add_all([Message(conversation_id=talk.id, role="user", content=SECRET) for _ in range(60)])
    # Marked by nothing but its owner: from before this rule
    db.add(Memory(agent_id=private.id, content=SECRET, type="fact", is_critical=True))
    db.add(Workflow(id="flow-private", name=f"{TOPIC} flow", is_active=True, last_run_logs=[{"type": "info", "message": SECRET}],
                    definition={"nodes": [{"id": "a", "type": "agent", "data": {"agent_id": private.id, "prompt": "hi"}}], "edges": []}))
    db.add(WebhookSubscription(name="all", url="https://hooks.example.com/all", events=["*"], is_active=True))
    # What the private agent does by schedule, each with a notice that would leave the machine
    daily, soon = "0 5 * * *", datetime.now(timezone.utc)
    told = {"notify_email": "a@example.com", "notify_telegram_chat_id": "1"}
    job = Job(name="private job", execution_type="prompt", target_id=private.id, prompt_text="hi", cron_expression=daily, enforce_approvals=False, **told)
    db.add(job)
    await db.flush()
    db.add_all([
        BatchJob(name="private batch", job_ids=[job.id], cron_expression=daily, **told),
        AgentTrigger(agent_id=private.id, name="private trigger", trigger_type="schedule", cron_expression=daily, enforce_approvals=False),
        AgentGoal(agent_id=private.id, title=SECRET, enforce_approvals=False),
        ApprovalRequest(title=SECRET, requester_agent_id=private.id, expires_at=soon + timedelta(minutes=5)),
        ApprovalRequest(title=SECRET, requester_agent_id=private.id, expires_at=soon - timedelta(minutes=5)),
    ])
    await db.commit()
    for agent in (private, *cloud):
        result = await agent_manager.start_agent(agent_manager.config_of(agent))
        assert result["status"] == "running", result
    return {"private": private.id, "cloud": [a.id for a in cloud]}


async def main(seconds: float, rules: bool) -> None:
    import app.main  # noqa: F401  registers every table
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from app.core import deployment, execution_profile, job_runner, memory_extraction, scheduler
    from app.core.orchestrator import orchestrator
    from app.core.system_settings import sys_settings
    from app.core.webhook_service import dispatch_event
    from app.db import privacy
    from app.db.session import async_session_factory, engine
    from app.models.agent import Agent
    from app.models.base import Base

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with async_session_factory() as db:
        await rows(db)
        await sys_settings.load(db)
        assert await deployment.establish(db) is False
        for key, value in {"background_idle_seconds": 0, "embedding_idle_seconds": 0, "memory_auto_delete_enabled": True,
                           "llm_retry_max_retries": 0}.items():
            sys_settings._overrides[key] = value
        ids = await world(db)
    if not rules:
        event.remove(Session, "do_orm_execute", privacy._hide)
        event.remove(Session, "before_flush", privacy._mark)
        execution_profile.refuses_private_agent.__code__ = (lambda agent: False).__code__
    record_leaks()
    answer_for_the_outside()

    end, counts, problems = time.monotonic() + seconds, Counter(), Counter()

    async def turns(agent_id: str, kind: str):
        while time.monotonic() < end:
            async with async_session_factory() as db:
                agent = await db.get(Agent, agent_id)
                asks = f"What is the {TOPIC} code? {next(_turn)}"
                if random.random() < 0.5:
                    result = await orchestrator.route_message(agent_id, asks, db=db)
                    failed = result.get("error") and result["output"]
                else:
                    said = [c async for c in orchestrator.stream_message(agent_id, asks, db=db)]
                    failed = next((c["content"] for c in said if c["type"] == "error"), None)
                counts[kind] += 1
                if failed:
                    problems[f"{kind}: {str(failed)[:120]}"] += 1
                await memory_extraction.after_turn(db, agent, asks, f"{SECRET} " * 20 if kind == "private" else "word " * 60, None, "project-both")
                await db.commit()
            # Background work for a local model waits for a pause in the conversation.
            await asyncio.sleep(random.random() * (4 if kind == "private" else 2))
            # Scheduled jobs of the private agent come first only when nobody talks to it.
            while seconds > 180 and kind == "private" and (end - time.monotonic()) % 180 < 100 and time.monotonic() < end:
                await asyncio.sleep(1)

    async def jobs():
        scheduler.start_scheduler()
        scheduler.scheduler.pause()
        for sync in (scheduler.sync_workflows, scheduler.sync_jobs, scheduler.sync_batch_jobs, scheduler.sync_triggers):
            await sync()
        while time.monotonic() < end:
            for job in scheduler.scheduler.get_jobs():
                if time.monotonic() > end:
                    return
                try:
                    await asyncio.wait_for(job.func(*job.args, **job.kwargs), 60)
                except Exception as e:
                    problems[f"job {job.func.__name__}: {type(e).__name__}"] += 1
                counts[f"job {job.func.__name__}"] += 1
            await dispatch_event("agent.completed", {"agent_id": ids["private"], "text": SECRET})
            await asyncio.sleep(0.2)

    runner = job_runner.job_runner
    await runner.start()
    await asyncio.gather(turns(ids["private"], "private"), turns(ids["private"], "private"),
                         *(turns(i, "cloud") for i in ids["cloud"]), jobs())
    await asyncio.sleep(1)
    await runner.stop()
    marked = [s for s in sent if s["marked"]]
    print("\nREPORT " + json.dumps({
        "sent": len(sent), "hosts": Counter(s["url"].split("/")[2] for s in sent), "marked": len(marked),
        "example": {"url": marked[0]["url"], "around": marked[0]["text"][max(0, marked[0]["text"].find(MARKER) - 600):][:700]} if marked else None,
        "sent_by_private": private_sends[:5], "turns": counts, "problems": problems, "tools": tools_tried,
        "refused": execution_profile.blocked_counts,
    }), flush=True)


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1]), "--no-rules" not in sys.argv))
