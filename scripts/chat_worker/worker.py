#!/usr/bin/env python3
"""Lets Sutra ask Claude and Codex, signed in with your subscriptions, and nothing more than ask.

Sutra runs in Docker and can't start the `claude` and `codex` programs on this Mac, so this does it:

    GET  /health               what is installed
    GET  /models/codex         models your Codex sign-in offers
    POST /chat/claude, /chat/codex    {"prompt", "system_prompt", "model"}  ->  the CLI's events, line by line

They may think and answer: reasoning, explaining, recommending, judging code that is in the question. They can't
change files, run commands, use git or connectors, or look anything up. Three layers see to it, none is a prompt:

  1. The CLI is started without any tool. A request can't change that: what it says about tools is not read.
  2. macOS's sandbox (chat.sb): no other program, no writing, none of your files, nothing on this Mac's network.
  3. Every event is checked before it is passed on. A tool in the list or a tool call ends the run.

This file has no code for repositories, unlike scripts/fleet_worker.py, and gets no GitHub token. What is asked goes to
Anthropic or OpenAI. Nothing of it is logged. Each question runs in an empty folder that is deleted afterwards.

    worker.py ~/.config/sutra-chat-worker/config.json    {"token_file": "...", "port": 7479}
"""

from __future__ import annotations

import hmac
import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

VERSION = "1.0"
HOME = str(Path.home())
LOCAL_NAMES = {"127.0.0.1", "localhost", "host.docker.internal"}
MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,79}$")
MOST_TEXT = 200_000  # characters
SECONDS = 300
TOGETHER = 1  # questions per CLI at a time


class Refused(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Acted(Exception):
    """The CLI has a tool or tried to use one."""


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


class Cli:
    name = ""
    state: tuple[str, ...] = ()   # below the home folder: read and written
    read: tuple[str, ...] = ()    # below the home folder: read
    never: tuple[str, ...] = ()   # not even read, although inside the above
    helpers: tuple[str, ...] = ()  # other programs it needs

    def __init__(self, program: str | None = None):
        self.program = program or shutil.which(self.name) or f"{HOME}/.local/bin/{self.name}"
        self.slots = threading.BoundedSemaphore(TOGETHER)

    def ready(self) -> bool:
        return os.access(self.program, os.X_OK)

    def command(self, system: str, model: str) -> list[str]:
        raise NotImplementedError

    def stdin(self, system: str, prompt: str) -> str:
        return prompt

    def env(self) -> dict[str, str]:
        return {}

    def check(self, event: dict) -> None:
        """Raises Acted unless the event is harmless."""
        raise NotImplementedError


class Claude(Cli):
    name = "claude"
    state = (".claude.json", ".claude")
    read = ("Library/Keychains", "Library/Preferences")
    never = (".claude/projects", ".claude/history.jsonl", ".claude/CLAUDE.md", ".claude/file-history", ".claude/plans", ".claude/todos")
    helpers = ("/usr/bin/security",)  # reads its sign-in from the keychain

    def env(self) -> dict[str, str]:
        return {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}

    def command(self, system: str, model: str) -> list[str]:
        return [self.program, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                "--tools", "", "--restricted", "--safe-mode", "--setting-sources", "", "--strict-mcp-config",
                "--disable-slash-commands", "--no-chrome", "--no-session-persistence",
                "--permission-mode", "dontAsk", "--permission-prompts", "none",
                "--model", model or "haiku", "--system-prompt", system or "You answer questions."]

    def check(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init" and (event.get("tools") != [] or event.get("mcp_servers") != []):
            raise Acted("it has tools")
        if kind == "user":  # only results of tools come this way
            raise Acted("a tool gave a result")
        blocks = [event.get("event", {}).get("content_block")] if kind == "stream_event" else (event.get("message") or {}).get("content") or []
        for block in blocks if kind in ("stream_event", "assistant") else []:
            if block and block.get("type") not in ("text", "thinking", "redacted_thinking"):
                raise Acted(f"it used {block.get('name') or block.get('type')}")


class Codex(Cli):
    name = "codex"
    state = (".codex",)
    never = (".codex/history.jsonl", ".codex/sessions", ".codex/archived_sessions", ".codex/memories", ".codex/AGENTS.md", ".codex/attachments", ".codex/rules")
    OFF = ("shell_tool", "unified_exec", "code_mode_host", "apps", "browser_use", "browser_use_external", "browser_use_full_cdp_access",
           "computer_use", "image_generation", "in_app_browser", "in_app_chat", "in_app_local_automation", "multi_agent", "hooks", "plugins",
           "plugin_sharing", "remote_plugin", "skill_search", "skill_mcp_dependency_install", "tool_suggest", "view_image", "goals",
           "sleep_tool", "worktrees", "memories", "shell_snapshot", "workspace_dependencies")

    def command(self, system: str, model: str) -> list[str]:
        return [self.program, "exec", "--json", "--color", "never", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                "-s", "read-only", "-c", 'web_search="disabled"', "-c", "project_doc_max_bytes=0", "-c", "mcp_servers={}",
                *(a for f in self.OFF for a in ("--disable", f)), *(["-m", model] if model and model != "default" else []), "-"]

    def stdin(self, system: str, prompt: str) -> str:
        return f"<agent_instructions>\n{system}\nYou have no tools. Answer directly.\n</agent_instructions>\n\n{prompt}"

    def check(self, event: dict) -> None:
        kind = (event.get("item") or {}).get("type")
        if str(event.get("type", "")).startswith("item.") and kind not in ("agent_message", "reasoning", "error", "todo_list"):
            raise Acted(f"it used {kind}")

    def models(self) -> list[dict]:
        try:
            known = json.loads(Path(HOME, ".codex/models_cache.json").read_text()).get("models") or []
        except (OSError, ValueError):
            return []
        return [{"id": m["slug"], "name": m.get("display_name") or m["slug"]} for m in known
                if isinstance(m, dict) and m.get("slug") and m.get("visibility", "list") == "list"]


def sandbox(cli: Cli, work: str) -> str:
    """The sandbox's rules for one run."""
    def paths(names, kind="subpath") -> str:
        return " ".join(f'({kind} "{n}")' for n in names)

    program = os.path.realpath(cli.program)
    state = [f"{HOME}/{n}" for n in cli.state]
    # The file beside it is how the CLIs replace their settings: written new, then renamed.
    beside = " ".join(f'(regex #"^{re.escape(n)}[.]")' for n in state if n.endswith(".json"))
    rules = (Path(__file__).parent / "chat.sb").read_text()
    for name, value in {
        "PROGRAMS": paths([program, *cli.helpers], "literal"), "WORK": work, "HOME": HOME, "STATE": f"{paths(state)} {beside}".strip(),
        "READ": paths(f"{HOME}/{n}" for n in cli.read), "NEVER": paths(f"{HOME}/{n}" for n in cli.never) or '(literal "/nothing")',
    }.items():
        rules = rules.replace(f"@{name}@", value)
    return rules


def read_question(body: bytes) -> tuple[str, str, str]:
    try:
        asked = json.loads(body)
        prompt, system, model = (str(asked.get(k) or "").strip() for k in ("prompt", "system_prompt", "model"))
    except (ValueError, AttributeError) as e:
        raise Refused("That isn't a question") from e
    if not prompt:
        raise Refused("prompt is required")
    if len(prompt) + len(system) > MOST_TEXT:
        raise Refused(f"At most {MOST_TEXT} characters", 413)
    if model and not MODEL.match(model):
        raise Refused("invalid model")
    return prompt, system, model


def stop(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def answer(cli: Cli, prompt: str, system: str, model: str, say, seconds: float = SECONDS) -> None:
    """Run one question; ``say`` gets each event that passed the check, then how it ended."""
    work = os.path.realpath(tempfile.mkdtemp(prefix="sutra-chat-"))
    try:
        rules = Path(work, "rules.sb")
        rules.write_text(sandbox(cli, work))
        folder = Path(work, "empty")
        folder.mkdir()
        env = {"PATH": "/usr/bin:/bin", "HOME": HOME, "USER": os.environ.get("USER", ""), "LANG": "en_US.UTF-8", "TMPDIR": work, **cli.env()}
        process = subprocess.Popen(
            ["/usr/bin/sandbox-exec", "-f", str(rules), *cli.command(system, model)], cwd=folder, env=env, start_new_session=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        late, errors, acted = threading.Event(), [], ""
        timer = threading.Timer(seconds, lambda: (late.set(), stop(process)))
        timer.start()
        reader = threading.Thread(target=lambda: errors.extend(process.stderr.read()[-2000:].splitlines()[-10:]), daemon=True)
        reader.start()
        try:
            try:
                process.stdin.write(cli.stdin(system, prompt))
                process.stdin.close()
            except BrokenPipeError:
                pass  # it ended at once; why is in its output
            say({"type": "sutra_start", "runner": cli.name})
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    cli.check(event)
                    say(event)
        except Acted as e:
            acted = str(e)
            log(f"{cli.name}: stopped, {acted}")
        finally:
            timer.cancel()
            stop(process)
            code = process.wait()
            reader.join(2)
        if acted:
            say({"type": "error" if cli.name == "codex" else "result", "subtype": "error_not_allowed", "is_error": True,
                 "message": f"Stopped: {acted}, but it may only answer.", "result": f"Stopped: {acted}, but it may only answer."})
        say({"type": "sutra_end", "runner": cli.name, "exit_code": code, "timed_out": late.is_set(), "timeout_sec": seconds,
             "files": [], "stderr_tail": "\n".join(errors)})
    finally:
        shutil.rmtree(work, ignore_errors=True)


class Handler(http.server.BaseHTTPRequestHandler):
    token = ""
    clis: dict[str, Cli] = {}

    def log_message(self, *args) -> None:
        pass

    def _say(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _may(self) -> None:
        if (self.headers.get("Host") or "").rsplit(":", 1)[0] not in LOCAL_NAMES or self.headers.get("Origin"):
            raise Refused("Only programs on this Mac may use this", 403)
        given = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if self.path != "/health" and not hmac.compare_digest(given.encode(), self.token.encode()):
            raise Refused("Wrong token", 403)

    def do_GET(self) -> None:
        try:
            self._may()
            if self.path == "/health":
                return self._say(200, {"ok": True, "version": VERSION, "chat_only": True, "ready": {n: c.ready() for n, c in self.clis.items()}})
            if self.path == "/models/codex":
                return self._say(200, {"models": self.clis["codex"].models()})
            raise Refused("Not found", 404)
        except Refused as e:
            self._say(e.status, {"error": str(e)})

    def do_POST(self) -> None:
        try:
            self._may()
            cli = self.clis.get(self.path.removeprefix("/chat/")) if self.path.startswith("/chat/") else None
            if cli is None:
                raise Refused("Not found", 404)
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 5 * MOST_TEXT:
                raise Refused("Too long or empty", 413)
            prompt, system, model = read_question(self.rfile.read(length))
            if not cli.ready():
                raise Refused(f"{cli.name} isn't installed", 503)
            if not cli.slots.acquire(blocking=False):
                raise Refused(f"{cli.name} is answering another question", 429)
        except Refused as e:
            return self._say(e.status, {"error": str(e)})
        begun = time.monotonic()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()

            def say(event: dict) -> None:
                self.wfile.write(json.dumps(event).encode() + b"\n")
                self.wfile.flush()

            answer(cli, prompt, system, model, say)
            log(f"{cli.name}: answered in {time.monotonic() - begun:.1f} s")
        except (BrokenPipeError, ConnectionResetError):
            log(f"{cli.name}: the asker has gone")
        finally:
            cli.slots.release()


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        log(f"request failed: {sys.exc_info()[0].__name__}")  # the rest could quote the question


def serve(token: str, port: int, clis: dict[str, Cli] | None = None) -> Server:
    if len(token) < 32:
        raise ValueError("the token must have at least 32 characters")
    handler = type("H", (Handler,), {"token": token, "clis": clis or {"claude": Claude(), "codex": Codex()}})
    return Server(("127.0.0.1", port), handler)


def main() -> None:
    config = json.loads(Path(sys.argv[1]).expanduser().read_text())
    server = serve(Path(config["token_file"]).expanduser().read_text().strip(), int(config.get("port", 7479)))
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    log(f"listening on 127.0.0.1:{server.server_address[1]}, chat only")
    server.serve_forever()


if __name__ == "__main__":
    main()
