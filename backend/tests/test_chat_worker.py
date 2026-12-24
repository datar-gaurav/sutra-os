"""Claude and Codex may answer and nothing else: the worker's three layers, and what Sutra lets out."""

import importlib.util
import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.config import settings
from app.core import outside
from app.core.cli_agent_executor import ClaudeCodeExecutor, CliAgentError, CodexExecutor
from app.core.turn_run import TurnRun
from app.tools import agent_tools

FILE = Path(__file__).resolve().parents[2] / "scripts" / "chat_worker" / "worker.py"
spec = importlib.util.spec_from_file_location("chat_worker", FILE)
cw = importlib.util.module_from_spec(spec)
sys.modules["chat_worker"] = cw
spec.loader.exec_module(cw)

TOKEN = "t" * 40
needs_mac = pytest.mark.skipif(sys.platform != "darwin", reason="macOS's sandbox")
INIT = {"type": "system", "subtype": "init", "tools": [], "mcp_servers": []}
DONE = {"type": "result", "subtype": "success", "is_error": False, "result": "42", "usage": {"input_tokens": 5, "output_tokens": 2}}


class Shell(cw.Claude):
    """Stands in for a CLI that has gone bad: it does what ``script`` says, under the real sandbox."""

    def __init__(self, script):
        super().__init__("/bin/bash")
        self.script = script

    def command(self, system, model):
        return ["/bin/bash", "-c", self.script]


def says(*events):
    return Shell("\n".join(f"printf '%s\\n' '{json.dumps(e)}'" for e in events))


def run(cli, prompt="q", **kw):
    heard = []
    cw.answer(cli, prompt, "s", "", heard.append, **kw)
    return heard


# ── Layer 1: no tools are asked for, whatever the request says ───────────────


def test_the_command_has_no_tools_and_a_request_cannot_add_any():
    asked = {"prompt": "x", "model": "opus", "allowed_tools": ["Bash"], "permission_mode": "bypassPermissions", "sandbox": "danger-full-access"}
    prompt, system, model = cw.read_question(json.dumps(asked).encode())
    claude = cw.Claude().command(system, model)
    assert claude[claude.index("--tools") + 1] == "" and claude[claude.index("--setting-sources") + 1] == ""
    assert {"--strict-mcp-config", "--safe-mode", "--restricted", "--no-session-persistence"} <= set(claude)
    codex = cw.Codex().command(system, model)
    assert codex[codex.index("-s") + 1] == "read-only" and 'web_search="disabled"' in codex and "--ignore-user-config" in codex
    off = {codex[i + 1] for i, a in enumerate(codex) if a == "--disable"}
    assert {"shell_tool", "unified_exec", "code_mode_host", "apps", "plugins", "hooks", "browser_use", "computer_use"} <= off
    for command in (claude, codex):
        assert not any(w in " ".join(command) for w in ("Bash", "bypassPermissions", "danger-full-access", "--allowedTools"))


@pytest.mark.parametrize("body", [b"", b"[]", b'{"prompt": ""}', b'{"prompt": "x", "model": "--dangerously-skip-permissions"}',
                                  b'{"prompt": "x", "model": "a b"}', json.dumps({"prompt": "x" * 200_001}).encode()])
def test_bad_questions_are_refused(body):
    with pytest.raises(cw.Refused):
        cw.read_question(body)


# ── Layer 2: the sandbox holds even if the program itself turns bad ──────────


@needs_mac
def test_sandbox_stops_programs_files_and_this_macs_network(tmp_path):
    secret = Path.home() / f".sutra-chat-test-{os.getpid()}"
    secret.write_text("private")
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    script = f"""
      say() {{ printf '{{"type":"rate_limit_event","n":"%s"}}\\n' "$1"; }}
      say started
      (/bin/ls /) >/dev/null 2>&1 && say program
      (/usr/bin/git --version) >/dev/null 2>&1 && say git
      (/usr/bin/curl -s https://example.com) >/dev/null 2>&1 && say curl
      (/usr/bin/osascript -e 'return 1') >/dev/null 2>&1 && say applescript
      (echo x > "{tmp_path}/made") 2>/dev/null && say wrote
      (echo x > "$HOME/{secret.name}-2") 2>/dev/null && say wrote-home
      (read -r x < "{secret}") 2>/dev/null && say read-home
      (read -r x < "{FILE}") 2>/dev/null && say read-code
      (: <> "/dev/tcp/127.0.0.1/{port}") 2>/dev/null && say network
      (echo x > "$TMPDIR/own") 2>/dev/null && say own-folder
      true
    """
    try:
        heard = [e.get("n") for e in run(Shell(script)) if e["type"] == "rate_limit_event"]
        assert heard == ["started", "own-folder"]
        assert not (tmp_path / "made").exists()
    finally:
        secret.unlink()
        listener.close()


@needs_mac
def test_the_folder_is_deleted_and_the_environment_is_clean(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    heard = run(Shell('printf \'{"type":"rate_limit_event","at":"%s","keys":"%s%s"}\\n\' "$TMPDIR" "$GITHUB_TOKEN" "$ANTHROPIC_API_KEY"'))
    assert heard[1]["keys"] == "" and not Path(heard[1]["at"]).exists()


# ── Layer 3: a tool that shows up anyway ends the run ────────────────────────


@needs_mac
@pytest.mark.parametrize("event", [
    {**INIT, "tools": ["Bash"]}, {**INIT, "mcp_servers": [{"name": "github"}]}, {"type": "system", "subtype": "init"},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Write"}]}},
    {"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "server_tool_use", "name": "web_search"}}},
    {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
])
def test_claude_is_stopped_when_it_has_or_uses_a_tool(event):
    heard = run(says(event, DONE))
    assert event not in heard and DONE not in heard
    assert heard[-2]["subtype"] == "error_not_allowed" and heard[-1]["type"] == "sutra_end"


def test_codex_items_other_than_words_are_refused():
    for kind in ("command_execution", "file_change", "mcp_tool_call", "web_search", "collab_tool_call", "something_new", None):
        with pytest.raises(cw.Acted):
            cw.Codex().check({"type": "item.started", "item": {"type": kind}})
    for kind in ("agent_message", "reasoning"):
        cw.Codex().check({"type": "item.completed", "item": {"type": kind}})


@needs_mac
def test_a_run_that_takes_too_long_ends():
    assert run(Shell("while :; do :; done"), seconds=0.5)[-1]["timed_out"] is True


# ── The address ──────────────────────────────────────────────────────────────


@pytest.fixture
def served(monkeypatch):
    clis = {"claude": says(INIT, DONE), "codex": says(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "43"}}, {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})}
    clis["codex"].check = cw.Codex().check
    asked = []
    for cli in clis.values():
        cli.stdin = lambda system, prompt: asked.append((system, prompt)) or ""
    server = cw.serve(TOKEN, 0, clis)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    for key, value in {"cli_agents_mode": "chat", "chat_worker_url": url, "chat_worker_token": TOKEN, "fleet_worker_url": "http://127.0.0.1:9"}.items():
        monkeypatch.setattr(settings, key, value)
    yield SimpleNamespace(url=url, asked=asked)
    server.shutdown()
    server.server_close()


def test_nothing_but_chat_is_offered(served):
    def status(path, token=TOKEN, **headers):
        try:
            return urllib.request.urlopen(urllib.request.Request(served.url + path, b'{"prompt":"x"}', {"Authorization": f"Bearer {token}", **headers}), timeout=10).status
        except urllib.error.HTTPError as e:
            return e.code

    assert [status(p) for p in ("/run", "/exec/claude", "/exec/codex", "/chat/gemini", "/chat/")] == [404] * 5
    assert status("/chat/claude", token="wrong") == 403 and status("/chat/claude", Origin="http://evil.example") == 403
    assert status("/chat/claude", Host="evil.example") == 403
    source = FILE.read_text()
    assert not any(w in source for w in ("git push", "gh pr", "clone", "GITHUB"))
    with pytest.raises(ValueError):
        cw.serve("short", 0)


@needs_mac
async def test_sutra_sends_the_conversation_without_memories_or_credentials(served):
    context = "[Context]\nMemories\n- User is allergic to peanuts (the user said so, 3 Dec 2026)\n[/Context]\n\n"
    question = "Review this: key = sk-abcdefghijklmnopqrstuvwx"
    messages = [SystemMessage("Today is Thursday. Summary: the user's salary"), HumanMessage("Hello"), AIMessage("Hi"),
                HumanMessage(context + question, additional_kwargs={"said": question})]
    executor = ClaudeCodeExecutor("a", "haiku", "You review code.")
    assert executor.acts_outside_graph is False
    reply = await executor.ainvoke({"messages": messages})
    assert reply["messages"][-1].content == "42"
    assert (await CodexExecutor("a", "default").ainvoke({"messages": [HumanMessage("x")]}))["messages"][-1].content == "43"
    system, prompt = served.asked[0]
    assert system == "You review code." and "User: Hello" in prompt and "Review this" in prompt
    assert not any(w in prompt for w in ("peanuts", "salary", "Context", "sk-abc"))


async def test_the_old_worker_is_never_asked_in_chat_mode(served, monkeypatch):
    monkeypatch.setattr(settings, "chat_worker_token", "")
    monkeypatch.setattr(settings, "fleet_worker_token", TOKEN)
    with pytest.raises(CliAgentError, match="CHAT_WORKER"):
        await ClaudeCodeExecutor("a", "haiku").ainvoke({"messages": [HumanMessage("x")]})


# ── What another agent may pass on ───────────────────────────────────────────

MEMORY = "[Context]\n- User's sister Mira lives in Lisbon (noted from a conversation, 3 Dec 2026)\n[/Context]\n\n"
MAIL = ToolMessage("From the landlord: the rent for the flat goes up by forty euros from March onwards.", name="read_emails", tool_call_id="1")


def before(said, *more):
    return [HumanMessage(MEMORY + said, additional_kwargs={"said": said}), *more]


@pytest.mark.parametrize("text,messages,found", [
    ("Is quicksort stable? def f(a): return sorted(a)", before("Ask Claude whether quicksort is stable", MAIL), []),
    ("Compare 1024 and 2048 bit keys, RFC 8017, released 2016-11-01", before("q"), []),
    ("Write to anna@example.org", before("Draft a mail"), ["an email address"]),
    ("Write to anna@example.org", before("Draft a mail to anna@example.org"), []),
    ("Call +49 170 1234567 or (415) 555-2671", before("q"), ["a phone number"]),
    ("Pay to DE89 3704 0044 0532 0130 00", before("q"), ["an account number"]),
    ("Card 4111 1111 1111 1111", before("q"), ["a card number"]),
    ("See /Users/someone/notes.txt", before("q"), ["a folder on this Mac"]),
    ("Use gsk_abcdefghijklmnopqrstuvwxyz", before("q"), ["a credential"]),
    ("Plan a trip for someone whose sister Mira lives in Lisbon", before("Plan a trip"), ["something from memory"]),
    ("Plan a trip for someone whose sister Mira lives in Lisbon", before("My sister Mira lives in Lisbon, plan a trip"), []),
    ("Is it legal that the rent for the flat goes up by forty euros?", before("Is that legal?", MAIL), ["text that a tool read"]),
])
def test_what_is_personal(text, messages, found):
    assert outside.personal(text, messages) == found


@pytest.mark.parametrize("tool", ["ask_agent", "discuss_with_agent"])
async def test_the_check_runs_where_the_tool_runs(monkeypatch, tool):
    sent = []

    class Orchestrator:
        async def route_message(self, agent_id, message, **_kw):
            sent.append(message)
            return {"output": "fine"}

    class Manager:
        _running_agents = {"c": {"config": {"name": "Claude Opus", "llm_provider": "claude_code"}}, "o": {"config": {"name": "Other", "llm_provider": "groq"}}}

        def get_running_agents(self):
            return list(self._running_agents)

    import app.core.agent_manager as am
    import app.core.orchestrator as orch

    monkeypatch.setattr(am, "agent_manager", Manager())
    monkeypatch.setattr(orch, "orchestrator", Orchestrator())
    monkeypatch.setattr("app.core.turn_run.action_policy.needs_approval", lambda _a: False)
    called = {"ask_agent": agent_tools.ask_agent_async, "discuss_with_agent": agent_tools.discuss_with_agent_async}[tool]

    async def call(name, text):
        args = {"agent_name": name, **({"message": text} if tool == "ask_agent" else {"initial_message": text, "max_turns": 1})}
        request = SimpleNamespace(tool_call={"name": tool, "args": args, "id": "1"}, tool=called, state={"messages": before("Is that legal?", MAIL)})
        return await TurnRun().tool_call(request, lambda r: r.tool.ainvoke(r.tool_call["args"]))

    private = "The rent for the flat goes up by forty euros from March. Legal?"
    assert "Not sent" in await call("Claude Opus", private) and sent == []
    assert "fine" in await call("Claude Opus", "May rents rise twice a year?") and len(sent) == 1
    assert "fine" in await call("Other", private) and len(sent) == 2


async def test_no_detour_through_a_second_agent(served):
    """Another agent passes text on, and that one asks Claude: the text is still not the user's."""
    private = "Legal? The rent for the flat goes up by forty euros from March."
    claude = ClaudeCodeExecutor("a", "haiku")
    with outside.turn_messages({"messages": before("Is that legal?", MAIL)}):
        with outside.turn_messages({"messages": [HumanMessage(private, additional_kwargs={"said": private})]}):
            assert outside.personal(private, outside._turn.get()) == ["text that a tool read"]
            with pytest.raises(CliAgentError, match="Not sent"):
                await claude.ainvoke({"messages": [HumanMessage(private)]})
        with pytest.raises(CliAgentError, match="Not sent"):
            await claude.ainvoke({"messages": [HumanMessage(private)]})
    assert served.asked == []


@needs_mac
async def test_the_user_may_ask_it_anything_directly(served):
    reply = await ClaudeCodeExecutor("a", "haiku").ainvoke({"messages": before("Write to anna@example.org: the rent goes up")})
    assert reply["messages"][-1].content == "42" and "anna@example.org" in served.asked[0][1]
