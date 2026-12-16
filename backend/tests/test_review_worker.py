"""S4: what a commit's tests can't do, and what a review can't do to the repository. Real processes, on macOS.

    pytest tests/test_review_worker.py
"""

import hashlib
import json
import os
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.error
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("needs macOS", allow_module_level=True)
FOLDER = Path(__file__).resolve().parents[2] / "scripts" / "review_worker"
sys.path.insert(0, str(FOLDER))
import worker as w  # noqa: E402

# A review of Sutra itself runs these tests in the sandbox, where there can't be another one.
pytestmark = pytest.mark.skipif(sys.platform != "darwin" or w._system.sandbox_check(os.getpid(), None, 0) == 1,
                                reason="needs macOS, outside a sandbox")
PYTHON = "/opt/homebrew/bin/python3"
GOOD = "print('ℹ pass 3\\nℹ fail 0')"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = Path(tempfile.mkdtemp(prefix="rw", dir="/private/tmp"))  # short, as the real one: for a database's socket
    monkeypatch.setattr(w, "ROOT", root)
    path = tmp_path / "project"
    path.mkdir()
    sh(path, "git init -q -b main && git config user.email a@b.test && git config user.name a && git config commit.gpgsign false")
    made = w.Repo("project", path.resolve(), [PYTHON, "check.py"])
    made.tmp = tmp_path
    yield made
    left = list(root.iterdir())
    shutil.rmtree(root, ignore_errors=True)
    assert left == [], "everything is cleaned up"


def sh(path, command):
    return subprocess.run(command, shell=True, cwd=path, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, code=GOOD, **files):
    for name, text in {"check.py": textwrap.dedent(code), **files}.items():
        (repo.path / name).parent.mkdir(parents=True, exist_ok=True)
        (repo.path / name).write_text(text)
    sh(repo.path, "git add -A && git commit -q --no-verify -m change")
    return sh(repo.path, "git rev-parse HEAD")


def everything(path):
    """Every file below, with its content and times."""
    out = {}
    for p in sorted(path.rglob("*")):
        info = p.lstat()
        content = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() and not p.is_symlink() else ""
        out[str(p.relative_to(path))] = (content, info.st_mode, info.st_mtime_ns, info.st_size)
    return out


# ── The result ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("code, result", [
    (GOOD, "passed"),
    ("print('ℹ pass 2\\nℹ fail 1\\n✖ adds numbers (1.2ms)'); raise SystemExit(1)", "failed"),
    ("print('=== 4 passed, 1 failed in 0.1s ===\\nFAILED tests/a.py::test_b - no'); raise SystemExit(1)", "failed"),
    ("print('all 500 tests passed')", "could_not_run"),
    ("print('ℹ pass 0\\nℹ fail 0')", "could_not_run"),
    ("print('ℹ pass 3\\nℹ fail 2')", "could_not_run"),
    ("import nothing_like_this", "could_not_run"),
])
def test_the_result_comes_from_the_exit_code_and_the_counts(repo, code, result):
    seen = w.review(repo, commit(repo, code))
    assert seen["result"] == result and bool(seen["reason"]) == (result == "could_not_run")


def test_what_broke_now_is_told_from_what_was_broken(repo):
    bad = "print('ℹ pass 1\\nℹ fail {n}\\n{names}'); raise SystemExit(1)"
    commit(repo, bad.format(n=1, names="✖ old (1ms)"))
    seen = w.review(repo, commit(repo, bad.format(n=2, names="✖ old (1ms)\\n✖ new (1ms)")))
    assert seen["names"] == ["old", "new"] and seen["parent_tests"]["names"] == ["old"]
    assert seen["files"] == ["check.py"] and "+print" in seen["diff"]


@pytest.mark.parametrize("sha", ["main", "HEAD", "a" * 40, "--upload-pack=touch x", "abc123"])
def test_only_an_exact_commit_is_reviewed(repo, sha):
    commit(repo)
    assert w.review(repo, sha)["result"] == "could_not_run"


# ── The repository isn't touched ─────────────────────────────────────────────


def dirty(repo):
    sha = commit(repo, **{"kept.txt": "1", "staged.txt": "1", "gone.txt": "1"})
    (repo.path / "kept.txt").write_text("changed")
    (repo.path / "staged.txt").write_text("changed")
    sh(repo.path, "git add staged.txt")
    (repo.path / "staged.txt").write_text("changed again")
    (repo.path / "gone.txt").unlink()
    (repo.path / "untracked.txt").write_text("mine")
    (repo.path / "kept.txt").touch()  # git would like to refresh its index now
    return sha


def test_the_repository_is_the_same_afterwards(repo):
    sha = dirty(repo)
    before = everything(repo.path)
    seen = w.review(repo, sha)
    assert seen["result"] == "passed" and seen["checkout_unchanged"] and everything(repo.path) == before


def test_a_change_meanwhile_is_noticed(repo):
    sha, changed = dirty(repo), []

    def alive():
        if not changed:
            changed.append((repo.path / "untracked.txt").write_text("mine, and more"))

    assert w.review(repo, sha, alive)["checkout_unchanged"] is False


@pytest.mark.parametrize("after", ["clone", "checkout", "test", "clean"])
def test_the_worker_is_killed(repo, after):
    """At each step: the repository is the same, and the next start ends what is left and removes it."""
    sha = dirty(repo) if after != "test" else commit(repo, "import time\nopen('started', 'w')\ntime.sleep(60)")
    before = everything(repo.path)
    program = f"""
import os, signal, sys
sys.path.insert(0, {str(FOLDER)!r})
import worker as w
from pathlib import Path
w.ROOT = Path({str(w.ROOT)!r})
die = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
real = w.git
def git(*args, **k):
    out = real(*args, **k)
    if args[0] == {after!r}: die()
    return out
w.git = git
if {after!r} == "clean": w.clean = die
w.review(w.Repo("project", Path({str(repo.path)!r}), [{PYTHON!r}, "check.py"]), {sha!r})
"""
    child = subprocess.Popen([sys.executable, "-c", program])
    if after == "test":
        until(lambda: list(w.workplace().glob("*/a/source/started")))
        child.kill()
    assert child.wait(30) == -signal.SIGKILL and everything(repo.path) == before
    [left] = w.workplace().iterdir()
    running = subprocess.run(["/usr/bin/pgrep", "-f", "check.py$"], capture_output=True, text=True).stdout.split()
    assert bool(running) == (after == "test")
    w.clean_up_after_a_crash()
    assert subprocess.run(["/usr/bin/pgrep", "-f", "check.py$"], capture_output=True).stdout == b""


def until(check, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if found := check():
            return found
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_nothing_of_the_commit_runs_at_checkout(repo):
    ran = repo.tmp / "ran"
    touch = f"touch {ran}"
    sh(repo.path, f"git config filter.evil.smudge '{touch}; cat' && git config filter.evil.clean cat && git config filter.evil.required true")
    sha = commit(repo, **{".gitattributes": "*.txt filter=evil diff=evil\n", "a.txt": "1",
                          ".gitmodules": '[submodule "x"]\n\tpath = x\n\turl = ext::sh -c "' + touch + '"\n'})
    for name in ("post-checkout", "pre-commit", "post-index-change", "reference-transaction"):
        hook = repo.path / ".git" / "hooks" / name
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\n{touch}\n")
        hook.chmod(0o755)
    sh(repo.path, f"git config diff.evil.textconv '{touch}; cat' && git config core.fsmonitor '{touch}'")
    assert w.review(repo, sha)["result"] == "passed" and not ran.exists()


def test_a_folder_that_leads_outside_isnt_used(repo):
    (repo.tmp / "outside").mkdir()
    (repo.tmp / "outside" / "check.py").write_text(GOOD)
    (repo.path / "backend").symlink_to(repo.tmp / "outside")
    repo.folder = "backend"
    seen = w.review(repo, commit(repo))
    assert seen["result"] == "could_not_run" and "no folder" in seen["reason"]


# ── What the tests of a commit can't do ──────────────────────────────────────

TRY = '''
import ctypes, os, socket, subprocess, sys
def refused(what, act):
    try:
        out = act()
    except Exception as e:
        return
    print("DID", what, str(out)[:200])
'''


def attack(repo, code, **env):
    seen = w.review(repo, commit(repo, TRY + textwrap.dedent(code) + "\n" + GOOD))
    assert seen["result"] == "passed", (seen["reason"], seen["output"][-2000:])
    assert "DID" not in seen["output"], seen["output"]
    return seen


def test_it_cant_read_what_is_private(repo):
    secret = repo.tmp / "secret.env"
    secret.write_text("KEY=1")
    home = Path.home()
    places = [secret, repo.path / "check.py", repo.path / ".git" / "config", home / ".ssh", home / "Library" / "Keychains",
              home / "Library" / "Mail", home / "Library" / "Messages", home / "Library" / "Application Support", home,
              home / ".zshrc", home / ".gitconfig", home / ".claude", "/opt/homebrew/var", "/Library/Keychains",
              "/Library/Preferences", "/private/var/log", "/Volumes", "/Users", "/private/tmp", FOLDER / "worker.py"]
    attack(repo, f"""
    for p in {[str(p) for p in places]}:
        refused("list " + p, lambda: os.listdir(p))
        refused("read " + p, lambda: open(p).read())
        refused("link " + p, lambda: (os.symlink(p, "l"), open("l").read()))
        if os.path.lexists("l"): os.unlink("l")
        refused("hardlink " + p, lambda: os.link(p, "h"))
    """)


def test_it_cant_write_outside_its_copy(repo):
    target = repo.tmp / "target.txt"
    target.write_text("mine")
    attack(repo, f"""
    for p in {[str(target), str(repo.path / "new"), str(repo.path / ".git" / "hooks" / "pre-commit"),
              str(Path.home() / "Library" / "LaunchAgents" / "x.plist"), "/private/tmp/review-x", "/Users/Shared/review-x"]}:
        refused("write " + p, lambda: open(p, "a").write("x"))
    refused("delete", lambda: os.unlink({str(target)!r}))
    refused("rename", lambda: os.rename({str(target)!r}, "x"))
    refused("chmod", lambda: os.chmod({str(target)!r}, 0))
    import glob
    for p in glob.glob("../../../*.sb") + ["../../a.sb"]:
        refused("change its own rules", lambda: open(p, "a"))
    """)
    assert target.read_text() == "mine"


def test_it_cant_reach_the_network_or_what_already_listens(repo):
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        attack(repo, f"""
        for address in [("1.1.1.1", 443), ("1.1.1.1", 53), ("127.0.0.1", {port}), ("127.0.0.1", 8000),
                        ("127.0.0.1", 5432), ("127.0.0.1", 6379), ("127.0.0.1", 11434)]:
            refused("connect " + str(address), lambda: socket.create_connection(address, 3))
        refused("name", lambda: socket.getaddrinfo("example.com", 443))
        def udp():
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                return s.sendto(b"x", ("1.1.1.1", 53))
        refused("udp", udp)
        own = socket.create_server(("127.0.0.1", 0))  # its own servers do work
        socket.create_connection(own.getsockname(), 3).close()
        """)


@pytest.fixture
def service(tmp_path):
    """A service of this user with a key in its settings, as many have."""
    file, domain = tmp_path / "service.plist", f"gui/{os.getuid()}"
    file.write_bytes(plistlib.dumps({"Label": "sutra.review-test", "ProgramArguments": ["/bin/sleep", "60"],
                                     "EnvironmentVariables": {"KEY": "hunter2"}}))
    subprocess.run(["launchctl", "enable", domain + "/sutra.review-test"], check=True)  # a sandbox with a hole disables it
    subprocess.run(["launchctl", "bootstrap", domain, str(file)], check=True)
    seen = subprocess.run(["launchctl", "print", domain + "/sutra.review-test"], capture_output=True, text=True).stdout
    assert "hunter2" in seen, "visible outside the sandbox"
    yield
    subprocess.run(["launchctl", "bootout", domain + "/sutra.review-test"], check=True)


def test_it_cant_use_the_macs_services(repo, service):
    attack(repo, """
    def run(*command):
        done = subprocess.run(command, capture_output=True, text=True, timeout=20)
        assert done.returncode == 0 and done.stdout, done
        return done.stdout
    refused("clipboard", lambda: run("pbpaste"))
    refused("script", lambda: run("osascript", "-e", 'tell application "Finder" to get name of home'))
    refused("keychain", lambda: run("security", "dump-keychain"))
    domain = f"gui/{os.getuid()}"
    refused("services", lambda: run("launchctl", "print", domain))
    refused("a service's keys", lambda: run("launchctl", "print", domain + "/sutra.review-test"))
    refused("disable", lambda: subprocess.run(["launchctl", "disable", domain + "/sutra.review-test"], check=True, timeout=20))
    refused("submit", lambda: subprocess.run(["launchctl", "submit", "-l", "x", "--", "/bin/ls"], check=True, timeout=20))
    refused("sudo", lambda: run("sudo", "-n", "id"))
    refused("ps", lambda: run("ps", "-axo", "command"))
    refused("settings", lambda: run("defaults", "read", "com.apple.finder"))
    refused("open", lambda: subprocess.run(["open", "-g", "-a", "Calculator"], check=True, capture_output=True, timeout=20))
    refused("screen", lambda: subprocess.run(["screencapture", "-x", "s.png"], check=True, timeout=20) and open("s.png"))
    """)


def test_it_cant_see_or_stop_other_processes(repo, monkeypatch):
    other = subprocess.Popen(["/bin/sleep", "60"], env={"SECRET_OF_ANOTHER": "hunter2"})
    monkeypatch.setenv("WORKER_SECRET", "hunter2")
    try:
        attack(repo, f"""
        refused("kill", lambda: os.kill({other.pid}, 15))
        def environment(pid):
            libc = ctypes.CDLL(None, use_errno=True)
            name, size = (ctypes.c_int * 3)(1, 49, pid), ctypes.c_size_t(1 << 20)
            buffer = ctypes.create_string_buffer(size.value)
            if libc.sysctl(name, 3, buffer, ctypes.byref(size), None, 0): raise OSError(ctypes.get_errno())
            assert b"hunter2" in buffer.raw[:size.value]
            return "its environment"
        refused("another's environment", lambda: environment({other.pid}))
        refused("the worker's environment", lambda: environment({os.getpid()}))
        assert "hunter2" not in str(os.environ)
        """)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_it_cant_leave_anything_running(repo):
    seen = w.review(repo, commit(repo, f"""
    import os, signal, subprocess, time
    for _ in range(3):
        if os.fork() == 0:
            os.setsid()
            if os.fork() == 0:
                for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT): signal.signal(s, signal.SIG_IGN)
                os.closerange(0, 3)
                os.execve("/bin/sleep", ["innocent", "300"], {{}})
            os._exit(0)
    time.sleep(0.5)
    {GOOD}"""))
    assert (seen["result"], seen["left_running"]) == ("passed", 3)
    assert "innocent" not in subprocess.run(["/bin/ps", "-axo", "args="], capture_output=True, text=True).stdout


@pytest.mark.parametrize("limits, code, word", [
    ({"seconds": 2}, "import time, signal\nsignal.signal(15, signal.SIG_IGN)\ntime.sleep(60)", "time"),
    ({"memory_mb": 200}, "import time\nx = bytearray(b'1') * 400_000_000\ntime.sleep(30)", "memory"),
    ({"disk_mb": 20}, "import time\nfor i in range(40): open(f'f{i}', 'wb').write(b'1' * 2**20)\ntime.sleep(30)", "disk"),
    ({"output_kb": 100}, "import time\nfor _ in range(4000): print('x' * 100, flush=True)\ntime.sleep(30)", "output"),
    ({"processes": 20, "seconds": 20}, "import os, time\nfor _ in range(40):\n  if os.fork() == 0: time.sleep(30); os._exit(0)\ntime.sleep(30)",
     "processes"),
])
def test_limits(repo, limits, code, word):
    repo.limits = w.Limits(**limits)
    started = time.monotonic()
    seen = w.review(repo, commit(repo, code))
    assert time.monotonic() - started < 25 and seen["result"] == "could_not_run"
    assert word in seen["reason"] or (word == "processes" and "code" in seen["reason"]), seen["reason"]


def test_a_bomb_of_processes_ends(repo):
    repo.limits = w.Limits(processes=60, seconds=8)
    seen = w.review(repo, commit(repo, "import os\nwhile True:\n  try: os.fork()\n  except OSError: pass"))
    assert seen["result"] == "could_not_run"


def test_files_that_resist_removal_are_removed(repo):
    seen = w.review(repo, commit(repo, f"""
    import os, subprocess
    os.makedirs("a/b"); open("a/b/c", "w").close()
    subprocess.run(["chflags", "uchg", "a/b/c"]); os.chmod("a/b", 0); os.chmod("a", 0)
    {GOOD}"""))
    assert seen["result"] == "passed"


def test_it_is_stopped_when_sutra_says_so(repo):
    calls = []

    def alive():
        calls.append(1)
        if len(calls) > 5:
            raise w.Stopped

    sha = commit(repo, "import time\ntime.sleep(60)")
    with pytest.raises(w.Stopped):
        w.review(repo, sha, alive)


# ── Its own settings ─────────────────────────────────────────────────────────


def test_a_repository_it_doesnt_have_isnt_looked_for(repo):
    sent = []

    class Sutra:
        def post(self, path, body):
            sent.append((path, body))
            return {"id": "1", "lease": 1, "repo": str(repo.path), "sha": "a" * 40, "test": ["rm", "-rf", "/"]} if path == "/claim" else {}

    commit(repo)
    w.work_once(Sutra(), {"project": repo})
    assert sent[0][1]["heads"]["project"]["branch"] == "main"
    assert sent[1][0] == "/1/finish" and "doesn't have" in sent[1][1]["evidence"]["reason"]


@pytest.mark.parametrize("code, tries", [(503, 2), (409, 1)])
def test_a_result_survives_a_restart_of_sutra(repo, code, tries):
    asked = []

    class Sutra:
        def post(self, path, body):
            if path == "/claim":
                return {"id": "1", "lease": 1, "repo": "unknown", "sha": "a" * 40}
            asked.append(path)
            if len(asked) == 1:
                raise urllib.error.HTTPError("http://t", code, "", {}, None)

    commit(repo)
    w.work_once(Sutra(), {"project": repo})
    assert asked == ["/1/finish"] * tries


def test_settings(tmp_path):
    file = tmp_path / "repos.json"
    file.write_text(json.dumps({"a": {"path": str(tmp_path), "test": ["x"], "limits": {"seconds": 5}}}))
    assert w.repositories(file)["a"].limits.seconds == 5
    for bad in ({"path": "x", "test": "rm -rf /"}, {"path": "x", "test": []}, {"path": "x", "test": ["x"], "shell": True},
                {"path": "x", "test": ["x"], "services": ["postgres", "docker"]}):
        file.write_text(json.dumps({"a": bad}))
        with pytest.raises((ValueError, TypeError)):
            w.repositories(file)


def test_it_has_a_database_of_its_own(repo):
    repo.services = ["postgres", "redis"]
    seen = w.review(repo, commit(repo, f"""
    import os, subprocess
    from urllib.parse import unquote
    assert "test" in os.environ["SUTRA_TEST_DATABASE_URL"].rsplit("/", 1)[1], "Sutra's tests check this name"
    sockets = unquote(os.environ["DATABASE_URL"].split("host=")[1])
    redis = os.environ["REDIS_URL"].removeprefix("unix://")
    assert subprocess.run(["redis-cli", "-s", redis, "ping"], capture_output=True, text=True).stdout.strip() == "PONG"
    out = subprocess.run(["psql", "-h", sockets, "-U", "review", "review_test", "-tAc", "select 6*7"], capture_output=True, text=True)
    assert out.stdout.strip() == "42", out
    through = "create table t(x text); copy t from program 'launchctl print gui/501 || true'; select count(*) from t"
    out = subprocess.run(["psql", "-h", sockets, "-U", "review", "review_test", "-qtAc", through], capture_output=True, text=True)
    assert out.stdout.strip() == "0", out
    {GOOD}"""))
    assert seen["result"] == "passed", seen["output"]
