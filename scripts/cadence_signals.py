#!/usr/bin/env python3
"""Tells Sutra how much is overdue, due soon and open in Cadence, and how fresh its brief is (S6, shadow mode).

    CADENCE_MCP=/path/to/cadence-mcp SIGNAL_KEY_CADENCE=<as in Sutra's .env> scripts/cadence_signals.py

It starts Cadence's read-only program (``cadence-mcp --read-only``), asks for the tasks and the brief, and
sends six numbers to this Mac's Sutra. The report has no field for a title, a message, a name or a date of a
meeting, so none can be sent. Cadence itself is not changed and does not know.
"""

import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

EVERY = 600
SOON = timedelta(days=2)


def ask(command: str) -> dict:
    """The tasks and the brief, from a read-only Cadence. Anything else is refused."""
    child = subprocess.Popen([command, "--read-only"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env={"HOME": os.environ.get("HOME", ""), "PATH": "/usr/bin:/bin"}, text=True)
    try:
        def call(n: int, method: str, params: dict) -> dict:
            child.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}) + "\n")
            child.stdin.flush()
            return json.loads(child.stdout.readline())

        hello = call(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "sutra-signals", "version": "1"}})
        if hello.get("result", {}).get("serverInfo", {}).get("name") != "cadence-read-only":
            raise ValueError("this Cadence can't be opened for reading only")
        out = {}
        for n, name in enumerate(("read_tasks", "read_brief"), 2):
            result = call(n, "tools/call", {"name": name, "arguments": {}}).get("result") or {}
            if result.get("isError"):
                raise ValueError("Cadence's data couldn't be read")
            out[name] = json.loads(result["content"][0]["text"])
            if out[name].get("version") != 1:
                raise ValueError("a Cadence answer this script doesn't know")
        return out
    finally:
        child.kill()


def counts(answers: dict, now: datetime) -> dict:
    """Only numbers. Titles are never read into the report."""
    tasks = answers["read_tasks"]["tasks"]
    when = lambda t: datetime.fromisoformat(t["deadline"].replace("Z", "+00:00")) if t.get("deadline") else None  # noqa: E731
    deadlines = [d for d in map(when, tasks) if d]
    late = [d for d in deadlines if d < now]
    written = answers["read_brief"].get("generatedAt")
    age = (now - datetime.fromisoformat(written.replace("Z", "+00:00"))).total_seconds() / 3600 if written else None
    return {
        "version": 1,
        "open_tasks": len(tasks),
        "overdue_tasks": len(late),
        "oldest_overdue_days": math.floor((now - min(late)) / timedelta(days=1)) if late else 0,
        "due_soon_tasks": sum(now <= d < now + SOON for d in deadlines),
        "inbox_tasks": sum(bool(t.get("inInbox")) for t in tasks),
        "brief_age_hours": None if age is None else max(round(age, 1), 0),
    }


def send(url: str, key: str, report: dict) -> None:
    request = urllib.request.Request(url.rstrip("/") + "/api/signals/cadence", json.dumps(report).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Signal-Key": key})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=20):
        pass


def main() -> None:
    key, url = os.environ.pop("SIGNAL_KEY_CADENCE", ""), os.environ.get("SUTRA_URL", "http://127.0.0.1:8000")
    command = os.environ.get("CADENCE_MCP", "")
    if len(sys.argv) != 1 or len(key) < 32 or not command:
        sys.exit("Usage: CADENCE_MCP=<cadence-mcp> SIGNAL_KEY_CADENCE=<at least 32 characters, as in Sutra's .env> cadence_signals.py")
    if not re.match(r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?/?$", url):
        sys.exit("SUTRA_URL must be on this Mac.")
    said = ""
    while True:
        try:
            send(url, key, counts(ask(command), datetime.now(timezone.utc)))
            now = "Sent"
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
            now = f"Not sent: {e}"
        if now != said:
            print(now, flush=True)
            said = now
        time.sleep(EVERY)


if __name__ == "__main__":
    main()
