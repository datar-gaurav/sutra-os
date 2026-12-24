#!/usr/bin/env python3
"""Read-only host bridge to Cadence, for Sutra's spoken assistant.

Sutra runs in Docker and cannot start Cadence's own program. This bridge runs on the Mac, answers a few GET
requests on 127.0.0.1 and nothing else, and passes each one to `cadence-mcp --read-only`, which can only read.
It holds no copy of Cadence's data: every answer comes from Cadence at the moment of asking.

    GET /health
    GET /cadence/brief | tasks | goals | agenda | review      (Authorization: Bearer <token>)

Environment: CADENCE_BRIDGE_TOKEN (required), CADENCE_BRIDGE_PORT (default 7478), CADENCE_MCP (path to cadence-mcp).
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

TOKEN = os.environ.get("CADENCE_BRIDGE_TOKEN", "")
PORT = int(os.environ.get("CADENCE_BRIDGE_PORT", "7478"))
MCP = os.environ.get("CADENCE_MCP") or str(Path.home() / "Coding/git/cadence/.build/release/cadence-mcp")
TOOLS = {"brief": "read_brief", "tasks": "read_tasks", "goals": "read_goals", "agenda": "read_agenda", "review": "read_review"}


def call(tool: str, timeout: float = 15.0) -> dict:
    """One read-only MCP call. Returns Cadence's own JSON, or {"error": ...}."""
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "sutra-bridge", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": {}}},
    ]
    proc = subprocess.Popen([MCP, "--read-only"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        assert proc.stdin and proc.stdout
        for line in lines:
            proc.stdin.write(json.dumps(line) + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = proc.stdout.readline()
            if not raw:
                break
            msg = json.loads(raw)
            if msg.get("id") == 2:
                text = (msg.get("result", {}).get("content") or [{}])[0].get("text", "")
                return json.loads(text) if text else {"error": "empty answer"}
        return {"error": "Cadence did not answer in time"}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        proc.kill()
        proc.wait()


# Today's and tomorrow's events straight from the Calendar app, read-only, for when Cadence has no calendar access of its
# own yet (its agenda says available: false). Nothing is copied or stored. Calendars that are not appointments are skipped.
_CALENDAR_JXA = """
var Cal = Application("Calendar");
var skip = {"Cadence":1,"Holidays in United States":1,"US Holidays":1,"Birthdays":1,"Siri Suggestions":1,"Scheduled Reminders":1};
var d0 = new Date(); d0.setHours(0,0,0,0);
var d1 = new Date(d0.getTime() + 2*86400000);
var out = [];
Cal.calendars().forEach(function(c){
  if (skip[c.name()]) return;
  c.events.whose({_and:[{startDate:{_lessThan:d1}},{endDate:{_greaterThan:d0}}]})().forEach(function(e){
    out.push({title:e.summary(), start:e.startDate().toISOString(), end:e.endDate().toISOString(), allDay:e.alldayEvent(), calendar:c.name()});
  });
});
JSON.stringify(out);
"""


def calendar_agenda() -> dict:
    try:
        run = subprocess.run(["osascript", "-l", "JavaScript", "-e", _CALENDAR_JXA], capture_output=True, text=True, timeout=45)
    except subprocess.TimeoutExpired:
        return {"available": False, "meetings": [], "error": "The Calendar app did not answer in time"}
    if run.returncode != 0:
        return {"available": False, "meetings": [], "error": "The Calendar app could not be read (Automation permission?)"}
    now = datetime.now().astimezone()
    today = now.date()
    meetings = []
    for e in json.loads(run.stdout or "[]"):
        start = datetime.fromisoformat(e["start"].replace("Z", "+00:00")).astimezone()
        end = datetime.fromisoformat(e["end"].replace("Z", "+00:00")).astimezone()
        day = "today" if start.date() <= today else "tomorrow"
        meetings.append({"day": day, "title": e["title"], "start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"),
                         "allDay": e["allDay"], "calendar": e["calendar"], "_sort": start.isoformat()})
    meetings.sort(key=lambda m: m["_sort"])
    for m in meetings:
        m.pop("_sort")
    return {"available": True, "source": "Calendar app (Cadence has no calendar access yet)", "now": now.strftime("%A %H:%M"),
            "timezone": str(now.tzinfo), "meetings": meetings}


def _local_agenda(cadence: dict) -> dict:
    """Cadence's agenda with local times, so a model never has to convert from UTC."""
    now = datetime.now().astimezone()
    meetings = []
    for m in cadence.get("meetings", []):
        start = datetime.fromisoformat(m["start"].replace("Z", "+00:00")).astimezone()
        end = datetime.fromisoformat(m["end"].replace("Z", "+00:00")).astimezone()
        if end <= now.replace(hour=0, minute=0, second=0, microsecond=0):
            continue
        meetings.append({"day": "today" if start.date() <= now.date() else "tomorrow", "title": m["title"],
                         "start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"), "allDay": m.get("allDay", False),
                         "availability": m.get("availability"), "_sort": start.isoformat()})
    meetings.sort(key=lambda m: m["_sort"])
    for m in meetings:
        m.pop("_sort")
    return {"available": True, "source": "Cadence", "now": now.strftime("%A %H:%M"), "timezone": str(now.tzinfo), "meetings": meetings}


def agenda() -> dict:
    cadence = call("read_agenda")
    return _local_agenda(cadence) if cadence.get("available") else calendar_agenda()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: N802
        print(f"[cadence-bridge] {fmt % args}", flush=True)

    def _send(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.headers.get("Authorization", "") != f"Bearer {TOKEN}":
            return self._send({"detail": "Unauthorized"}, 401)
        route = self.path.split("?")[0].rstrip("/")
        if route == "/health":
            return self._send({"ok": True, "mcp": Path(MCP).exists()})
        name = route.removeprefix("/cadence/")
        if route == "/cadence/agenda":
            return self._send(agenda())
        if route.startswith("/cadence/") and name in TOOLS:
            return self._send(call(TOOLS[name]))
        self._send({"detail": "Not found"}, 404)

    def do_POST(self):  # noqa: N802
        self._send({"detail": "This bridge only reads"}, 405)


def main() -> None:
    if not TOKEN:
        sys.exit("CADENCE_BRIDGE_TOKEN is not set; refusing to start without one.")
    if not Path(MCP).exists():
        sys.exit(f"cadence-mcp not found at {MCP}")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"[cadence-bridge] listening on 127.0.0.1:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
