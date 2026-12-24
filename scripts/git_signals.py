#!/usr/bin/env python3
"""Tells Sutra which repositories on this Mac have commits that no remote has (S6, shadow mode).

    SIGNAL_KEY_GIT=<as in Sutra's .env> scripts/git_signals.py repos.json

repos.json is the list of the review worker, or any {"name": {"path": "~/..."}}. Only reads: it
never fetches, runs no hooks and takes no locks, so "no remote has" is as of your last fetch or
push. It sends names of repositories and figures, to this Mac only. No commit text and no code.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

EVERY = 600


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "gc.auto=0", *args],
        cwd=repo, capture_output=True, timeout=60, stdin=subprocess.DEVNULL, check=True, env={
            "PATH": "/usr/bin:/bin", "HOME": "/var/empty", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C"})
    return done.stdout.decode(errors="replace")


def unpushed(name: str, path: Path) -> dict | None:
    if not git(path, "remote").strip():
        return None  # it was never meant to be pushed
    times = git(path, "log", "--branches", "--not", "--remotes", "--format=%ct").split()
    if not times:
        return None
    heads = git(path, "for-each-ref", "--format=%(objectname)", "refs/heads").split()
    branches = sum(bool(git(path, "rev-list", "-1", head, "--not", "--remotes").strip()) for head in heads)
    oldest = datetime.fromtimestamp(min(map(int, times)), timezone.utc)
    return {"kind": "unpushed", "repo": name, "branches": branches, "commits": len(times), "oldest_at": oldest.isoformat()}


def look(repos: dict[str, Path]) -> dict:
    """A repository that can't be read stops the whole report: leaving it out would say that it has nothing."""
    return {"version": 1, "items": [found for name, path in sorted(repos.items()) if (found := unpushed(name, path))]}


def send(url: str, key: str, report: dict) -> None:
    request = urllib.request.Request(url.rstrip("/") + "/api/signals/git", json.dumps(report).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Signal-Key": key})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=20):
        pass


def main() -> None:
    key, url = os.environ.pop("SIGNAL_KEY_GIT", ""), os.environ.get("SUTRA_URL", "http://127.0.0.1:8000")
    if len(sys.argv) != 2 or len(key) < 32:
        sys.exit("Usage: SIGNAL_KEY_GIT=<at least 32 characters, as in Sutra's .env> git_signals.py repos.json")
    if not re.match(r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?/?$", url):
        sys.exit("SUTRA_URL must be on this Mac.")
    repos = {name: Path(entry["path"]).expanduser() for name, entry in json.loads(Path(sys.argv[1]).read_text()).items()}
    said = ""
    while True:
        try:
            send(url, key, look(repos))
            now = "Sent"
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            now = f"Not sent: {e}"
        if now != said:
            print(now, flush=True)
            said = now
        time.sleep(EVERY)


if __name__ == "__main__":
    main()
