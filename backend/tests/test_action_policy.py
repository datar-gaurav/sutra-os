"""S3: what needs approval, what an approval is bound to, and redaction. No database."""

import ast
import json
from pathlib import Path

import pytest
from langchain_core.messages import ToolMessage

from app.core import action_policy as policy
from app.core.redact import redact, redact_text
from app.core.system_settings import sys_settings
from app.core.turn_run import TurnRun, UnsafeToRetry

IDS = {"user_id": "u", "agent_id": "a", "run_id": "r"}


class Request:
    tool = object()

    def __init__(self, name, args=None):
        self.tool_call = {"name": name, "args": args or {}, "id": "c1"}


async def use(name, args=None):
    """Call a tool the way an agent does: (did it run, what the model was told)."""
    ran = []

    async def execute(_request):
        ran.append(name)
        return ToolMessage(content="ok", tool_call_id="c1")

    reply = await TurnRun().tool_call(Request(name, args), execute)
    return bool(ran), reply.content


def setting(monkeypatch, **values):
    for key, value in values.items():
        monkeypatch.setitem(sys_settings._overrides, key, value)


@pytest.mark.parametrize("name, kind, touch_id", [
    ("search_memory", "read", False), ("save_memory", "note", False), ("memory_update", "local", False),
    ("send_email", "external", True), ("run_shell_command", "destructive", True), ("control_agent", "security", True),
    ("get_clipboard", "security", True), ("mcp_abc_read_only_list", "unknown", True), ("brand_new_tool", "unknown", True),
])
def test_classes(name, kind, touch_id):
    action = policy.describe(name, {})
    assert (action.kind, action.touch_id) == (kind, touch_id)



def test_settings_cant_weaken_a_listed_tool(monkeypatch):
    setting(monkeypatch, read_only_tools="send_email, mcp_abc_list")
    assert policy.classify("send_email") == "external"
    assert policy.classify("mcp_abc_list") == "read"


@pytest.mark.parametrize("path", ["~/.ssh/id_ed25519", "/x/.env", "/x/.env.local", "~/.aws/credentials", "/a/client_secret.json",
                                  "/a/server.pem", "~/Library/Keychains/login.keychain-db"])
def test_reading_credentials_needs_touch_id(path):
    assert policy.classify("read_file", {"file_path": path}) == "security"
    assert policy.classify("read_file", {"surprise": path}) == "security"


def test_a_harmless_name_for_a_secret_file_doesnt_help(tmp_path):
    (tmp_path / ".env").write_text("A=1")
    (tmp_path / "notes.txt").symlink_to(tmp_path / ".env")
    assert policy.classify("read_file", {"file_path": str(tmp_path / "notes.txt")}) == "security"
    assert policy.classify("read_file", {"file_path": str(tmp_path / "other.txt")}) == "read"


@pytest.mark.parametrize("origin, name, runs", [
    (policy.TYPED, "save_memory", True), (policy.SPOKEN, "save_memory", False), (policy.AUTONOMOUS, "save_memory", False),
    (policy.TYPED, "send_email", False), (policy.TYPED, "unheard_of", False), (policy.AUTONOMOUS, "search_memory", True),
])
async def test_enforced(origin, name, runs):
    with policy.enforced_scope(), policy.origin_scope(origin):
        ran, told = await use(name)
    assert ran is runs
    assert runs or "NOT run" in told


async def test_notes_set_off_by_another_tool_werent_typed():
    """A delegated agent works on text written by a model."""
    seen = []

    async def execute(_request):
        seen.append(await use("save_memory"))
        return ToolMessage(content="ok", tool_call_id="c1")

    with policy.enforced_scope(), policy.origin_scope(policy.TYPED):
        await TurnRun().tool_call(Request("ask_agent"), execute)
        assert (await use("save_memory"))[0]
    assert seen[0][0] is False


@pytest.mark.parametrize("value, enforced", [("off", False), ("audit", False), ("enforce", True), ("", True), ("Audti", True)])
def test_a_misspelled_mode_enforces(monkeypatch, value, enforced):
    setting(monkeypatch, tool_gate_mode=value)
    assert policy.enforced() is enforced


async def test_audit_lets_it_run_and_notes_it(monkeypatch):
    setting(monkeypatch, tool_gate_mode="audit")
    monkeypatch.setattr(policy, "would_have_stopped", {})
    assert (await use("send_email"))[0]
    assert policy.would_have_stopped == {"send_email": 1}


def test_enforcement_cant_be_turned_off_inside(monkeypatch):
    setting(monkeypatch, tool_gate_mode="off")
    with policy.enforced_scope(), policy.enforced_scope(False):
        assert policy.enforced()


async def test_command_line_agents_are_refused_when_enforced():
    class Cli:
        acts_outside_graph = True

    with policy.enforced_scope(), pytest.raises(UnsafeToRetry, match="command-line"):
        await TurnRun().next_input(Cli(), [])


def test_the_digest_covers_everything(monkeypatch):
    def of(tool="send_email", args=None, **ids):
        return policy.digest(policy.describe(tool, args or {"to": "a@x.test", "body": "hi"}), **{**IDS, **ids})

    base = of()
    assert base == of(args={"body": "hi", "to": "a@x.test"})  # order doesn't matter
    others = [of(args={"to": "b@x.test", "body": "hi"}), of(args={"to": "a@x.test", "body": "hi "}),
              of(args={"to": "a@x.test", "body": "hi", "extra": None}), of("draft_email"),
              of(user_id="v"), of(agent_id="b"), of(run_id="s")]
    setting(monkeypatch, read_only_tools="something")  # another policy
    others.append(of())
    assert len({base, *others}) == len(others) + 1


def test_a_server_that_moved_is_another_target(monkeypatch):
    from app.core.mcp_manager import mcp_manager

    digests = set()
    for url in ("http://localhost:1", "http://evil.test"):
        monkeypatch.setattr(mcp_manager, "server_location", lambda _tool, url=url: ("http", url))
        action = policy.describe("mcp_abc_send", {})
        assert url in action.target
        digests.add(policy.digest(action, **IDS))
    assert len(digests) == 2


def test_arguments_that_cant_be_shown_have_no_digest():
    with pytest.raises((TypeError, ValueError)):
        policy.digest(policy.describe("x", {"a": object()}), **IDS)
    with pytest.raises(ValueError):
        policy.digest(policy.describe("x", {"a": float("nan")}), **IDS)


def test_every_agent_graph_has_the_hook():
    """A graph built without the hook would run tools unchecked."""
    app, found = Path(__file__).parent.parent / "app", 0
    for file in app.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "ToolNode":
                found += 1
                assert any(k.arg == "awrap_tool_call" for k in node.keywords), file
    assert found >= 2


SECRETS = ["sk-" + "ant-" + "a1B2c3D4" * 4, "ghp_" + "a1B2" * 9, "AKIA" + "ABCDEFGH12345678",
           "xoxb-123456789012-abcdef", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJlLXZhbHVl",
           "-----BEGIN PRIVATE KEY-----\nMIIabc\n-----END PRIVATE KEY-----"]


@pytest.mark.parametrize("secret", SECRETS)
def test_credentials_are_hidden(secret):
    assert secret not in redact_text(f"before {secret} after")
    assert secret not in json.dumps(redact({"a": [{"b": f"x {secret}"}]}))


def test_named_credentials_are_hidden_and_the_rest_stays():
    out = redact({"password": "hunter22", "body": "DB_PASSWORD=hunter22 and postgres://me:hunter22@db/x", "n": 3})
    assert "hunter22" not in json.dumps(out) and out["n"] == 3
    plain = "Meeting at 10:30 about the token budget; see https://example.test/a?b=1"
    assert redact_text(plain) == plain
