#!/usr/bin/env python3
"""Runs a commit's tests in a sealed copy, for Sutra's repository reviews (S4).

It runs on the Mac, outside Docker, and asks Sutra for work over loopback:

    REVIEW_WORKER_TOKEN=... python3 scripts/review_worker/worker.py repos.json

``repos.json`` is the only place that says what can be reviewed and how. Sutra sends a name from it
and a commit, never a path or a command:

    {"powerdial": {"path": "/Users/me/powerdial", "test": ["npm", "test"]},
     "sutra-os":  {"path": "/Users/me/sutra-os", "folder": "backend", "services": ["postgres"],
                   "test": ["/Users/me/sutra-os/backend/.venv/bin/python", "-m", "pytest", "-q"],
                   "read": ["/Users/me/sutra-os/backend/.venv"], "env": {"PYTHONPATH": "."}}}

The repository itself is only read: it is cloned, and compared before and after. A commit's tests can
do anything, so they run without keys and with limits on time, memory, processes, disk and output, in
one of two ways:

- with an ``image``: in a container without a network or any folder of this Mac. Tests that start
  servers need this: the container has a loopback of its own that nothing else can reach.
- otherwise: on the Mac in review.sb, which allows sockets in the copy's folder and no TCP or UDP at
  all. macOS can't tell this Mac's loopback from its other addresses, so there is nothing in between.

    worker.py --stop    ends every review on this Mac at once, also when Sutra doesn't answer

Only the standard library, so that nothing has to be installed for it.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path.home() / "Library" / "Caches" / "sutra-review"
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
SERVICES = {"postgres": "postgres:16-alpine", "redis": "redis:7-alpine"}  # the images, for tests in a container
LABEL = "sutra-review"
DOCKER = os.environ.get("REVIEW_DOCKER_HOST", f"unix://{Path.home()}/.docker/run/docker.sock")
SHA = re.compile(r"[0-9a-f]{40}")


@dataclass
class Limits:
    seconds: float = 600
    memory_mb: int = 4096
    processes: int = 400
    disk_mb: int = 4096
    output_kb: int = 5000


@dataclass
class Repo:
    name: str
    path: Path
    test: list[str]
    folder: str = "."
    read: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    services: list[str] = field(default_factory=list)
    image: str = ""  # run in a container of this image, which must be on this Mac already
    hide: list[str] = field(default_factory=list)  # folders of the image that the tests may not see
    limits: Limits = field(default_factory=Limits)


class CouldNotRun(Exception):
    """The tests said nothing about the commit."""


class Stopped(Exception):
    """Sutra cancelled the review, or gave it to another worker."""


def repositories(file: Path) -> dict[str, Repo]:
    out = {}
    for name, entry in json.loads(file.read_text()).items():
        entry = {**entry, "path": Path(entry["path"]).expanduser().resolve(), "limits": Limits(**entry.get("limits", {}))}
        if not entry["test"] or not isinstance(entry["test"], list) or not all(isinstance(x, str) for x in entry["test"]):
            raise ValueError(f"{name}: 'test' must be a list of words")
        if unknown := set(entry.get("services", [])) - set(SERVICES):
            raise ValueError(f"{name}: unknown service {', '.join(sorted(unknown))}")
        if entry.get("image") and entry.get("read"):
            raise ValueError(f"{name}: a container sees no folder of this Mac, so 'read' can't be used with 'image'")
        if entry.get("hide") and not entry.get("image"):
            raise ValueError(f"{name}: 'hide' is for an 'image'")
        out[name] = Repo(name=name, **entry)
    return out


# ── git ──────────────────────────────────────────────────────────────────────


def git(*args: str, cwd: Path, check: bool = True) -> bytes:
    """No hooks, filters, monitors or prompts, and nobody's settings. Takes no locks in the repository."""
    done = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "gc.auto=0",
         "-c", "maintenance.auto=false", "-c", "submodule.recurse=false", "-c", "core.symlinks=true", *args],
        cwd=cwd, capture_output=True, timeout=300, stdin=subprocess.DEVNULL, env={
            "PATH": PATH, "HOME": "/var/empty", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1", "LC_ALL": "C",
            "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ATTR_NOSYSTEM": "1", "GIT_NO_LAZY_FETCH": "1"})
    if check and done.returncode:
        raise CouldNotRun(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()[-300:]}")
    return done.stdout


def head(repo: Repo) -> dict:
    out = git("log", "-1", "--format=%H%n%s", cwd=repo.path).decode(errors="replace").split("\n")
    branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=repo.path).decode().strip()
    return {"sha": out[0], "subject": out[1][:200], "branch": branch[:200]}


def checkout_state(repo: Repo) -> str:
    """A fingerprint of the checkout: commit, branches, index, and the size and time of every changed file."""
    digest = hashlib.sha256()
    digest.update(git("rev-parse", "HEAD", cwd=repo.path))
    digest.update(git("symbolic-ref", "-q", "HEAD", cwd=repo.path, check=False))
    digest.update(git("for-each-ref", "--format=%(refname) %(objectname)", cwd=repo.path))
    changed = git("status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", cwd=repo.path)
    digest.update(changed)
    for entry in changed.split(b"\0"):
        path = repo.path / os.fsdecode(entry[3:])
        if entry and path.is_symlink() | path.is_file():
            info = path.lstat()
            digest.update(f"{info.st_size} {info.st_mtime_ns} {info.st_mode}".encode())
    index = Path(os.fsdecode(git("rev-parse", "--git-path", "index", cwd=repo.path).strip()))
    index = index if index.is_absolute() else repo.path / index
    digest.update(index.read_bytes() if index.exists() else b"")
    return digest.hexdigest()


def copy(repo: Repo, sha: str, to: Path) -> None:
    """A clone, not a worktree: that would write into the repository. No hardlinks, so files aren't shared."""
    git("clone", "--no-local", "--no-checkout", "--template=", "--quiet", "--", str(repo.path), str(to), cwd=to.parent)
    if git("cat-file", "-t", sha, cwd=to, check=False).strip() != b"commit":
        raise CouldNotRun("That commit isn't on any branch of the repository.")
    git("remote", "remove", "origin", cwd=to)
    git("checkout", "--quiet", "--detach", sha, "--", cwd=to)


# ── The sandbox ──────────────────────────────────────────────────────────────


def quoted(path: str | Path) -> str:
    text = str(path)
    if re.search(r'["\\\n]', text):
        raise CouldNotRun("A path with quotes can't be put into the sandbox profile.")
    return text


def profile(work: Path, read: list[str]) -> str:
    paths = "\n".join(f'(allow file-read* (subpath "{quoted(Path(p).expanduser().resolve())}"))' for p in read)
    return ((HERE / "review.sb").read_text().replace("@READ@", paths)
            .replace("@MARK@", quoted(beside(work, ".mark"))).replace("@WORK@", quoted(work)))


_system = ctypes.CDLL("/usr/lib/libSystem.dylib")
_system.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
_system.mach_task_self.restype = ctypes.c_uint32
_system.task_set_special_port.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
_system.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
_system.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]


def inside(pid: int, work: Path) -> bool:
    """Whether this process runs in the sandbox of ``work``: that one may read its mark, but not its rules.

    Any other sandbox allows neither or both. Parent, group and name say nothing, because a test can change
    them all. It can't leave the sandbox, nor touch these two files. (The kernel refuses paths that don't exist.)
    """
    def may_read(path: Path) -> bool:
        return _system.sandbox_check(pid, b"file-read-data", 1, ctypes.c_char_p(os.fsencode(path))) == 0

    return _system.sandbox_check(pid, None, 0) == 1 and may_read(beside(work, ".mark")) and not may_read(beside(work, ".sb"))


def beside(work: Path, suffix: str) -> Path:
    return work.parent / (work.name + suffix)


def all_processes() -> list[int]:
    """Of this user, from the kernel: under a flood of processes ``ps`` fails, and that looks like none."""
    for _ in range(20):
        pids = (ctypes.c_int * 65536)()
        size = _system.proc_listpids(4, os.getuid(), pids, ctypes.sizeof(pids))  # 4: PROC_UID_ONLY
        found = [p for p in pids[:max(size, 0) // 4] if p]
        if os.getpid() in found:
            return found
        time.sleep(0.05)
    raise RuntimeError("the processes of this Mac can't be listed")


def processes(work: Path) -> dict[int, int]:
    """{process: memory in KB} of everything in the sandbox of ``work``."""
    if not (beside(work, ".mark").exists() and beside(work, ".sb").exists()):
        raise RuntimeError("the processes of a review can't be recognized")
    out = {}
    for pid in all_processes():
        if inside(pid, work):
            info = (ctypes.c_uint64 * 12)()  # struct proc_taskinfo; the second number is the resident size
            size = _system.proc_pidinfo(pid, 4, ctypes.c_uint64(0), info, ctypes.sizeof(info))
            out[pid] = info[1] // 1024 if size > 0 else 0
    return out


def end_all(work: Path) -> int:
    """End everything in the sandbox. All of it is stopped first: what runs could start more meanwhile."""
    def send(pids, sig):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass

    count, stopped, end = 0, set(), time.monotonic() + 30
    while time.monotonic() < end:
        found = set(processes(work))
        count = max(count, len(found))
        if not found:
            return count
        if found <= stopped:
            send(found, signal.SIGKILL)
            time.sleep(0.05)
        else:
            send(found - stopped, signal.SIGSTOP)
            stopped |= found
    raise RuntimeError("processes of a review couldn't be ended")


def disk_kb(work: Path) -> int:
    out = subprocess.run(["/usr/bin/du", "-sk", str(work)], capture_output=True, text=True).stdout
    return int(out.split()[0]) if out else 0


@dataclass
class Outcome:
    code: int | None
    output: str
    seconds: float
    stopped_by: str | None = None  # a limit
    left: int = 0  # processes that were still running at the end


class Tail:
    """Reads a process's output as it comes, and keeps the end."""

    def __init__(self, stream):
        self.size, self._kept, self._stream = 0, bytearray(), stream
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        while chunk := self._stream.read1(65536):
            self.size += len(chunk)
            self._kept.extend(chunk)
            del self._kept[:-200_000]

    def text(self) -> str:
        self._reader.join(5)
        return self._kept.decode(errors="replace")


def sealed(
    command: list[str], *, work: Path, cwd: Path, repo: Repo, env: dict[str, str], alive, launchd: bool = False,
) -> Outcome:
    """Run in the sandbox. ``alive`` raises Stopped when the review is no longer wanted.

    ``launchd``: only for a command that runs nothing of the commit.
    """
    limits = repo.limits
    rules = beside(work, ".sb")  # outside, so that it can't be changed from inside
    beside(work, ".mark").touch()
    rules.write_text(profile(work, repo.read))
    count = len(all_processes())

    def limit():
        # Without this port nothing in the sandbox can talk to launchd, which tells everyone the settings of the
        # user's services, with the keys in them. The profile can't refuse that. Children inherit it.
        if not launchd and _system.task_set_special_port(_system.mach_task_self(), 4, 0):  # 4: TASK_BOOTSTRAP_PORT
            os._exit(126)
        os.nice(10)  # whoever uses this Mac goes first
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_FSIZE, (limits.disk_mb * 2**20,) * 2)
        resource.setrlimit(resource.RLIMIT_NOFILE, (4096, 4096))
        # Counts all of the user's processes, so on top of those there are. It only binds this one and its children.
        most = min(count + limits.processes, resource.getrlimit(resource.RLIMIT_NPROC)[1])
        resource.setrlimit(resource.RLIMIT_NPROC, (most, most))

    started = time.monotonic()
    child = subprocess.Popen(
        ["/usr/bin/sandbox-exec", "-f", str(rules), *command], cwd=cwd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True, preexec_fn=limit, close_fds=True,
        env={"PATH": PATH, "HOME": str(work / "home"), "TMPDIR": str(work / "tmp"), "LANG": "en_US.UTF-8",
             "CI": "1", "NO_COLOR": "1", "PYTHONDONTWRITEBYTECODE": "1", **repo.env, **env})
    output = Tail(child.stdout)
    stopped = None
    checked_disk = 0.0
    try:
        while child.poll() is None and not stopped:
            time.sleep(0.2)
            alive()
            found = processes(work)
            now = time.monotonic()
            if now - started > limits.seconds:
                stopped = f"the time limit of {limits.seconds:g} seconds"
            elif sum(found.values()) > limits.memory_mb * 1024:
                stopped = f"the memory limit of {limits.memory_mb} MB"
            elif len(found) > limits.processes:
                stopped = f"the limit of {limits.processes} processes"
            elif output.size > limits.output_kb * 1024:
                stopped = f"the output limit of {limits.output_kb} KB"
            elif now - checked_disk > 1:
                checked_disk = now
                if disk_kb(work) > limits.disk_mb * 1024:
                    stopped = f"the disk limit of {limits.disk_mb} MB"
    finally:
        left = end_all(work)
    code = child.wait()
    return Outcome(None if stopped else code, output.text(), time.monotonic() - started, stopped, left)


# ── Containers ───────────────────────────────────────────────────────────────


def docker(*args: str, check: bool = True, timeout: float = 60) -> str:
    """Without the user's Docker settings, which can hold proxies and passwords that Docker passes on."""
    try:
        done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              env=docker_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CouldNotRun("Docker doesn't answer. Tests in a container need it.") from e
    if check and done.returncode:
        raise CouldNotRun(f"Docker: {done.stderr.strip()[-300:]}")
    return done.stdout.strip()


def docker_env() -> dict[str, str]:
    return {"PATH": PATH, "HOME": "/var/empty", "DOCKER_HOST": DOCKER, "DOCKER_CONFIG": "/var/empty"}


def closed(name: str, *, memory_mb: int, processes: int, network: str) -> list[str]:
    """What every container of a review gets: no network, no rights, nothing of this Mac, and limits."""
    return ["--name", name, "--label", f"{LABEL}={name}", "--pull", "never", "--network", network, "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", str(processes),
            "--memory", f"{memory_mb}m", "--memory-swap", f"{memory_mb}m", "--cpu-shares", "256",
            "--ulimit", "core=0", "--log-opt", "max-size=1m",
            # It ends itself if this worker is gone. The worker is the first to act otherwise.
            "--entrypoint", "timeout"]


def start_services(name: str, repo: Repo, seconds: float) -> tuple[str, dict[str, str]]:
    """Databases that share one network of nothing but a loopback. Returns that network and the addresses."""
    network, env = "none", {}
    for service in sorted(repo.services):
        its = f"{name}-{service}"
        options = closed(its, memory_mb=768, processes=200, network=network)
        if service == "postgres":
            options += ["--user", "70:70", "--tmpfs", f"/var/lib/postgresql/data:size={repo.limits.disk_mb}m,uid=70,gid=70,mode=700",
                        "--tmpfs", "/var/run/postgresql:uid=70,gid=70", "--tmpfs", "/tmp:size=16m", "--env", "POSTGRES_USER=review",
                        "--env", "POSTGRES_DB=review_test", "--env", "POSTGRES_HOST_AUTH_METHOD=trust"]
            command = ["docker-entrypoint.sh", "postgres", "-c", "listen_addresses=127.0.0.1", "-c", "fsync=off"]
            address = "postgresql+asyncpg://review@127.0.0.1:5432/review_test"
            env |= {"SUTRA_TEST_DATABASE_URL": address, "DATABASE_URL": address}
            # Over TCP: while it sets itself up it only answers on its socket.
            ready = ["pg_isready", "-q", "-h", "127.0.0.1", "-U", "review", "-d", "review_test"]
        else:
            options += ["--user", "999:999", "--tmpfs", "/data:size=64m,mode=1777"]
            command = ["redis-server", "--bind", "127.0.0.1", "--save", ""]
            env |= {"REDIS_URL": "redis://127.0.0.1:6379/0"}
            ready = ["redis-cli", "ping"]
        docker("run", "--detach", *options, SERVICES[service], "-s", "KILL", str(int(seconds)), *command)
        network = f"container:{its}" if network == "none" else network
        for _ in range(100):
            if docker("exec", its, "sh", "-c", f"{' '.join(ready)} >/dev/null 2>&1 && echo ready", check=False) == "ready":
                break
            time.sleep(0.2)
        else:
            raise CouldNotRun(f"The {service} for the tests didn't start: {docker('logs', '--tail', '3', its, check=False)[-200:]}")
    return network, env


def contained(repo: Repo, source: Path, name: str, alive) -> Outcome:
    """Run the tests in a container. The copy goes in through a pipe, so no folder of this Mac is shared."""
    limits = repo.limits
    folder = Path(repo.folder)
    if folder.is_absolute() or ".." in folder.parts:
        raise CouldNotRun("'folder' must be inside the repository.")
    if not docker("image", "ls", "--quiet", repo.image):
        raise CouldNotRun(f"The image {repo.image} isn't on this Mac. A review downloads nothing.")
    child = archive = None
    try:
        alive()
        network, env = start_services(name, repo, limits.seconds + 120)
        options = closed(name, memory_mb=limits.memory_mb, processes=limits.processes, network=network)
        for path in repo.hide:
            options += ["--tmpfs", f"{path}:size=1m"]
        for key, value in {"HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8", "USER": "review", "CI": "1", "NO_COLOR": "1",
                           "PYTHONDONTWRITEBYTECODE": "1", **env, **repo.env}.items():
            options += ["--env", f"{key}={value}"]
        archive = subprocess.Popen(
            ["/usr/bin/tar", "-c", "--no-xattrs", "--no-mac-metadata", "-f", "-", "."], cwd=source, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env={"PATH": PATH, "COPYFILE_DISABLE": "1"})
        unpack = 'mkdir /work/source && cd /work/source && tar -xf - && cd -- "$0" && exec "$@" </dev/null'
        started = time.monotonic()
        child = subprocess.Popen(
            ["docker", "run", "--interactive", "--init", *options, "--user", "65534:65534", "--workdir", "/tmp",
             "--tmpfs", f"/work:exec,size={limits.disk_mb}m,mode=1777", "--tmpfs", f"/tmp:exec,size={limits.disk_mb}m,mode=1777",
             repo.image, "-s", "KILL", str(int(limits.seconds + 60)), "sh", "-c", unpack, str(folder), *repo.test],
            stdin=archive.stdout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=docker_env(), start_new_session=True)
        archive.stdout.close()
        output = Tail(child.stdout)
        stopped = None
        while child.poll() is None and not stopped:
            time.sleep(0.2)
            alive()
            if time.monotonic() - started > limits.seconds:
                stopped = f"the time limit of {limits.seconds:g} seconds"
            elif output.size > limits.output_kb * 1024:
                stopped = f"the output limit of {limits.output_kb} KB"
        seconds = time.monotonic() - started
        if not stopped and docker("inspect", "--format", "{{.State.OOMKilled}}", name, check=False) == "true":
            stopped = f"the memory limit of {limits.memory_mb} MB"
    finally:
        end_containers(name)
        for process in (archive, child):
            if process and process.poll() is None:
                process.kill()
    code = child.wait()
    if code == 125:  # docker's own: the tests never began
        raise CouldNotRun(f"Docker: {output.text()[-300:]}")
    return Outcome(None if stopped else code, output.text(), seconds, stopped)


def end_containers(name: str = "") -> None:
    """The containers of one run, or of all. Raises if one is left, because then something may still run."""
    for _ in range(3):
        found = docker("ps", "--all", "--no-trunc", "--filter", f"label={LABEL}", "--format", "{{.Names}}").split()
        found = [n for n in found if not name or n == name or n.startswith(name + "-")]
        if not found:
            return
        docker("rm", "--force", "--volumes", *found, check=False)
    raise RuntimeError("containers of a review couldn't be ended")


# ── Reading the tests' output ────────────────────────────────────────────────


_MOST_NAMES = 100


def counted(output: str) -> dict:
    """What the tests said: {passed, failed, names}. Knows node --test and pytest."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", output)
    out = {"passed": None, "failed": None, "names": []}
    node = {k: int(n) for k, n in re.findall(r"^(?:ℹ|#) (pass|fail|cancelled) (\d+)\s*$", text, re.M)}
    if "pass" in node:
        out["passed"], out["failed"] = node["pass"], node.get("fail", 0) + node.get("cancelled", 0)
        found = re.findall(r"^\s*(?:✖|not ok \d+ -) (.+?)(?: \([\d.]+ms\))?(?: # .*)?\s*$", text, re.M)
        out["names"] = [n for n in found if n != "failing tests:"]
    elif lines := re.findall(r"^(?:=+ )?((?:\d+ [a-z]+(?:, )?)+) in [\d.]+s", text, re.M):
        seen = {k: int(n) for n, k in re.findall(r"(\d+) ([a-z]+)", lines[-1])}
        out["passed"] = seen.get("passed", 0)
        out["failed"] = seen.get("failed", 0) + seen.get("error", 0) + seen.get("errors", 0)
        out["names"] = re.findall(r"^(?:FAILED|ERROR) (\S+)", text, re.M)
    out["names"] = list(dict.fromkeys(n[:300] for n in out["names"]))[:_MOST_NAMES]
    return out


# What a program says when it hits a limit of the sandbox. The commit may be fine.
_LIMITS = re.compile(r"No space left on device|ENOSPC|Resource temporarily unavailable|EAGAIN|can't start new thread|"
                     r"Cannot allocate memory|ENOMEM|JavaScript heap out of memory|MemoryError")


def judged(run: Outcome) -> dict:
    """Only from the exit code and the counts.

    passed, failed    the tests say so
    inconclusive      they ran, but that doesn't settle it
    could_not_run     nothing was tested
    """
    seen = counted(run.output)
    reason, result = None, "inconclusive"
    if run.stopped_by:
        reason = f"Stopped at {run.stopped_by}."
    elif run.code == 0 and seen["passed"] and not seen["failed"]:
        result = "passed"
    elif run.code and seen["failed"]:
        if limit := _LIMITS.search(run.output):
            reason = f"Tests failed, but a limit of the review may be the cause: \"{limit.group()}\"."
        else:
            result = "failed"
    elif run.code == 0 and seen["failed"]:
        reason = "The tests ended without an error but reported failures."
    elif seen["passed"]:
        reason = f"The test command ended with code {run.code}, but no failed test was counted."
    else:
        result = "could_not_run"
        reason = "No test was counted." if run.code == 0 else f"The test command ended with code {run.code} before any test was counted."
    return {"result": result, "reason": reason, "exit_code": run.code, "seconds": round(run.seconds, 1),
            "left_running": run.left, **seen, "output": "\n".join(run.output.splitlines()[-200:])[-30_000:]}


def repeated(first: dict, again: dict) -> dict:
    """A failure counts only if it happens twice. What is new in the evidence after the second run."""
    out = {"repeat": {k: again.get(k) for k in ("result", "reason", "passed", "failed", "names")}}
    if again["result"] == "passed":
        return out | {"result": "flaky", "flaky": first["names"], "names": []}
    if again["result"] != "failed":
        return out | {"result": "inconclusive", "reason": f"Tests failed, but repeating them didn't settle it. {again['reason']}"}
    one, two = first["names"], again["names"]
    if not one or not two or max(len(one), len(two)) >= _MOST_NAMES:  # no names, or not all of them
        return out
    both = [n for n in one if n in two]
    flaky = [n for n in dict.fromkeys(one + two) if n not in both]
    return out | {"names": both, "flaky": flaky} | ({} if both else {"result": "flaky"})


# ── One review ───────────────────────────────────────────────────────────────


def prepare_services(work: Path, repo: Repo, alive) -> dict[str, str]:
    """Write the script that runs the tests with services of their own, in the same sandbox. Returns their addresses."""
    sockets = Path(tempfile.mkdtemp(prefix="s", dir=work))
    if len(str(sockets)) > 85:
        raise CouldNotRun("The folder's path is too long for a socket.")
    start, stop, env = "", "", {}
    if "postgres" in repo.services:
        prepare_postgres(work, repo, alive)
        start += f"""pg_ctl -D '{work}/pg' -l '{work}/pg.log' -w -o "-c listen_addresses='' -k '{sockets}' -c fsync=off" start >/dev/null
createdb -h '{sockets}' -U review review_test
"""
        stop += f"pg_ctl -D '{work}/pg' -m immediate stop >/dev/null || true\n"
        # Encoded, so that the name of the database is the last part, which tests check before they empty it.
        address = f"postgresql+asyncpg://review@/review_test?host={urllib.parse.quote(str(sockets), safe='')}"
        env |= {"SUTRA_TEST_DATABASE_URL": address, "DATABASE_URL": address}
    if "redis" in repo.services:
        start += f"""redis-server --port 0 --unixsocket '{sockets}/redis' --save '' --dir '{sockets}' --daemonize yes >/dev/null
for _ in 1 2 3 4 5 6 7 8 9 10; do redis-cli -s '{sockets}/redis' ping >/dev/null 2>&1 && break; sleep 0.2; done
redis-cli -s '{sockets}/redis' ping >/dev/null
"""
        stop += f"redis-cli -s '{sockets}/redis' shutdown nosave >/dev/null 2>&1 || true\n"
        env |= {"REDIS_URL": f"unix://{sockets}/redis"}
    (work / "with-services.sh").write_text(f"""set -e
{start}code=0; "$@" || code=$?
{stop}exit $code
""")
    return env


def prepare_postgres(work: Path, repo: Repo, alive) -> None:
    data = work / "pg"
    # Looks up the user, for which it needs launchd. The server doesn't, and tests can run programs through it.
    made = sealed(["/opt/homebrew/bin/initdb", "-D", str(data), "-U", "review", "-A", "trust", "-E", "UTF8", "--locale=C"],
                  work=work, cwd=work, repo=repo, env={}, alive=alive, launchd=True)
    if made.code:
        raise CouldNotRun(f"The database for the tests couldn't be made: {made.output[-200:]}")


def container_name(work: Path) -> str:
    return f"{LABEL}-{work.parent.name}-{work.name}".lower()


def test(repo: Repo, sha: str, work: Path, alive) -> dict:
    work.mkdir(parents=True)
    source = work / "source"
    copy(repo, sha, source)
    if repo.image:
        return judged(contained(repo, source, container_name(work), alive))
    for name in ("home", "tmp"):
        (work / name).mkdir()
    cwd = (source / repo.folder).resolve()
    if not cwd.is_relative_to(source) or not cwd.is_dir():  # the commit could make it a link
        raise CouldNotRun(f"This commit has no folder '{repo.folder}'.")
    command, env = repo.test, {}
    if repo.services:
        env = prepare_services(work, repo, alive)
        command = ["/bin/sh", str(work / "with-services.sh"), *command]
    alive()
    return judged(sealed(command, work=work, cwd=cwd, repo=repo, env=env, alive=alive))


def review(repo: Repo, sha: str, alive=lambda: None, job: str = "") -> dict:
    """The evidence for one commit. Never raises for what a commit does, only Stopped."""
    folder = Path(tempfile.mkdtemp(prefix=f"{job[:8]}-", dir=workplace())).resolve()
    evidence = {"repo": repo.name, "sha": sha, "command": repo.test, "result": "could_not_run", "reason": None}
    before = None
    try:
        if not SHA.fullmatch(sha):
            raise CouldNotRun("A review needs a full commit number.")
        before = checkout_state(repo)
        evidence |= {"tools": versions(repo), **test(repo, sha, folder / "a", alive)}
        if evidence["result"] == "failed":
            try:
                again = test(repo, sha, folder / "again", alive)
            except CouldNotRun as e:
                again = {"result": "could_not_run", "reason": str(e), "names": []}
            evidence |= repeated(evidence, again)
        source = folder / "a" / "source"
        evidence |= {"subject": git("log", "-1", "--format=%s", sha, cwd=source).decode(errors="replace").strip()[:200]}
        parent = git("rev-parse", "--verify", "--quiet", f"{sha}^1", cwd=source, check=False).decode().strip()
        if parent:
            options = ("--no-ext-diff", "--no-textconv", "--no-color")
            evidence["parent"] = parent
            evidence["files"] = [os.fsdecode(f) for f in git(
                "diff", *options, "--name-only", "-z", parent, sha, cwd=source).split(b"\0") if f][:200]
            evidence["diff"] = git("diff", *options, "--stat=100", "--patch", parent, sha, cwd=source
                                   ).decode(errors="replace")[:30_000]
            if evidence["result"] == "failed":
                try:
                    old = test(repo, parent, folder / "b", alive)
                except CouldNotRun as e:
                    old = {"result": "could_not_run", "reason": str(e), "names": []}
                evidence["parent_tests"] = {k: old.get(k) for k in ("result", "reason", "passed", "failed", "names")}
    except CouldNotRun as e:
        evidence |= {"result": "could_not_run", "reason": str(e)}
    except (OSError, subprocess.SubprocessError, UnicodeError) as e:
        evidence |= {"result": "could_not_run", "reason": f"{type(e).__name__}: {e}"[:300]}
    finally:
        clean(folder)
        evidence["checkout_unchanged"] = before is not None and checkout_state(repo) == before
    return evidence


def versions(repo: Repo) -> dict:
    """Of the tools, asked outside the copy, so the commit can't answer."""
    if repo.image:
        return {repo.image: docker("image", "inspect", "--format", "{{.Id}}", repo.image, check=False)[7:19] or "missing"}
    out = {"macos": os.uname().release}
    for tool in {"node" if Path(repo.test[0]).name in ("npm", "node", "npx") else repo.test[0]}:
        path = shutil.which(tool, path=PATH)
        if path:
            done = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20, cwd="/", env={"PATH": PATH})
            out[Path(tool).name] = (done.stdout or done.stderr).strip()[:80]
    return out


def workplace() -> Path:
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    return ROOT


def clean(folder: Path) -> None:
    if any((folder / run).is_dir() and not beside(folder / run, ".sb").exists() for run in ("a", "again", "b")):
        try:
            end_containers(f"{LABEL}-{folder.name}".lower())
        except CouldNotRun:
            pass  # without Docker there are no containers
    for work in folder.iterdir():
        if work.is_dir() and beside(work, ".sb").exists():  # written right before the tests start
            end_all(work)

    folders = [folder]
    while folders:  # a test can lock its files, and folders within folders
        at = folders.pop()
        os.chflags(at, 0)
        os.chmod(at, stat.S_IRWXU)
        for entry in os.scandir(at):
            if entry.is_dir(follow_symlinks=False):
                folders.append(entry.path)
            elif entry.stat(follow_symlinks=False).st_flags:
                os.chflags(entry.path, 0, follow_symlinks=False)
    shutil.rmtree(folder)


def clean_up_after_a_crash() -> None:
    """End and remove every review on this Mac."""
    try:
        end_containers()
    except CouldNotRun:
        pass  # without Docker there are no containers
    for folder in workplace().iterdir():
        if folder.is_dir() and not folder.is_symlink():
            clean(folder.resolve())


# ── Talking to Sutra ─────────────────────────────────────────────────────────


class Sutra:
    def __init__(self, url: str, token: str):
        self.url, self.token, self.prefix = url.rstrip("/"), token, "/api/reviews/worker"

    def post(self, path: str, body: dict) -> dict | None:
        request = urllib.request.Request(
            self.url + self.prefix + path, json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", "X-Review-Worker": self.token})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=20) as answer:
            return json.loads(answer.read() or b"null")


def refused(error: OSError) -> bool:
    """Whether Sutra said no. Otherwise it may only be restarting."""
    return isinstance(error, urllib.error.HTTPError) and error.code < 500


def work_once(sutra: Sutra, repos: dict[str, Repo]) -> bool:
    heads = {}
    for repo in repos.values():
        try:
            heads[repo.name] = head(repo)
        except (CouldNotRun, OSError, subprocess.SubprocessError) as e:
            heads[repo.name] = {"problem": str(e)[:200]}
    job = sutra.post("/claim", {"heads": heads})
    if not job:
        return False
    asked = time.monotonic()
    stop = threading.Event()
    done = threading.Event()

    def renew():
        nonlocal asked
        while not done.wait(5):
            try:
                sutra.post(f"/{job['id']}/renew", {"lease": job["lease"]})
                asked = time.monotonic()
            except OSError as e:
                if refused(e):
                    stop.set()  # cancelled, or no longer ours
                if time.monotonic() - asked > 60:
                    stop.set()

    def alive():
        if stop.is_set():
            raise Stopped

    renewer = threading.Thread(target=renew, daemon=True)
    renewer.start()
    try:
        repo = repos.get(job["repo"])
        evidence = review(repo, job["sha"], alive, job["id"]) if repo else {
            "repo": job["repo"], "sha": job["sha"], "result": "could_not_run", "reason": "This worker doesn't have that repository."}
        for wait in (0, 2, 10, 30):  # Sutra may be restarting. It takes the same answer twice.
            time.sleep(wait)
            try:
                sutra.post(f"/{job['id']}/finish", {"lease": job["lease"], "evidence": evidence})
                break
            except OSError as e:
                if refused(e):
                    print(f"Sutra didn't take the result ({e})", flush=True)
                    break
    except Stopped:
        print("stopped", job["id"], flush=True)
    finally:
        done.set()
        renewer.join(1)
    return True


def main() -> None:
    if sys.platform != "darwin":
        sys.exit("The review worker needs macOS: its sandbox is sandbox-exec.")
    if sys.argv[1:] == ["--stop"]:
        clean_up_after_a_crash()
        return print("Every review on this Mac was ended. The worker goes on; end it too if it should take no more.")
    token = os.environ.pop("REVIEW_WORKER_TOKEN", "")
    if len(token) < 32 or len(sys.argv) != 2:
        sys.exit("Usage: REVIEW_WORKER_TOKEN=<at least 32 characters, as in Sutra's .env> worker.py repos.json")
    url = os.environ.get("SUTRA_URL", "http://127.0.0.1:8000")
    if not re.match(r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?/?$", url):
        sys.exit("SUTRA_URL must be on this Mac.")
    repos = repositories(Path(sys.argv[1]))
    sutra = Sutra(url, token)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # runs the clean-up of a review in progress
    clean_up_after_a_crash()
    print("Reviews", ", ".join(repos), flush=True)
    while True:
        try:
            if work_once(sutra, repos):
                continue
        except (OSError, ValueError) as e:
            print(f"Sutra isn't available: {e}", flush=True)
        time.sleep(5)


if __name__ == "__main__":
    main()
