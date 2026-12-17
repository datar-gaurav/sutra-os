#!/usr/bin/env python3
"""Starts local model servers when they are needed and stops them when they aren't.

Clients talk to the keeper instead of the model server:

    http://127.0.0.1:8090/<name>/...   ->   <url>/...

The first request that asks for something (not a GET) starts the server and waits for it. After ``idle_minutes`` without a
request it is stopped. Models marked ``heavy`` never run side by side: the next one waits
until the other has finished its answers, then takes its place. If there isn't enough
memory, the request is refused with the reason instead of slowing the Mac down. While macOS
reports memory pressure, a large model that nobody uses is stopped sooner: after
``pressure_idle_minutes`` at a warning, almost at once when it is critical. An answer is never cut off.

A server that someone else started is used, but never stopped. The keeper knows nothing
about a provider: a model is a command, an address and a check (model_keeper.example.json).
It listens on this machine only, needs only Python, and logs neither requests nor answers.

    model_keeper.py ~/.config/sutra-models/keeper.json
    GET  /status            what runs, for how long
    POST /<name>/prewarm    start it now, without waiting
"""

from __future__ import annotations

import hmac
import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

LOCAL_NAMES = {"127.0.0.1", "localhost", "::1", "host.docker.internal"}
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authorization",
       "proxy-authenticate", "host", "content-length"}


class Refused(Exception):
    """Why a request can't be served now."""

    def __init__(self, message: str, status: int = 503, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


def free_memory_gb() -> float | None:
    """What macOS could give to a new program; None if it doesn't say."""
    try:
        total = int(subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout)
        told = subprocess.run(["/usr/bin/memory_pressure", "-Q"], capture_output=True, text=True, timeout=5).stdout
        return total / 2**30 * int(told.rsplit(":", 1)[1].strip().rstrip("%")) / 100
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


NORMAL, WARNING, CRITICAL = 1, 2, 4
CRITICAL_IDLE_SECONDS = 15


def memory_pressure() -> int:
    """As macOS reports it: 1 normal, 2 warning, 4 critical; 1 if it doesn't say."""
    try:
        told = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"], capture_output=True, text=True, timeout=5)
        return int(told.stdout) or NORMAL
    except (OSError, ValueError, subprocess.SubprocessError):
        return NORMAL


def read_ahead(path: Path, wanted, readers: int = 4) -> list[threading.Thread]:
    """Bring a file into the system's file cache, in parallel. Takes no memory from programs, and it doesn't matter if it fails."""
    try:
        part = path.stat().st_size // readers + 1
    except OSError as e:
        log(f"can't read {path.name} ahead: {type(e).__name__}")
        return []

    def read(start: int) -> None:
        try:
            with open(path, "rb", buffering=0) as f:
                f.seek(start)
                left = part
                while left > 0 and wanted() and (piece := f.read(min(16 << 20, left))):
                    left -= len(piece)
        except OSError:
            pass

    threads = [threading.Thread(target=read, args=(i * part,), daemon=True) for i in range(readers)]
    for t in threads:
        t.start()
    return threads


def started_at(pid: int) -> str:
    return subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()


@dataclass
class Model:
    name: str
    url: str
    start: list[str]
    ready: str = "/health"
    key_file: str | None = None
    heavy: bool = True
    light_paths: list[str] = field(default_factory=list)
    idle_minutes: float = 10
    pressure_idle_minutes: float = 3
    keep_seconds: float = 0  # after its last answer another large model waits this long, so a conversation isn't cut by a job
    start_seconds: float = 180
    memory_gb: float = 0
    env: dict[str, str] = field(default_factory=dict)
    read_ahead: list[str] = field(default_factory=list)  # model files; the server itself reads them piece by piece, which takes twice as long

    process: int | None = None  # its pid, if the keeper started it
    starting: bool = False
    busy: int = 0
    busy_heavy: int = 0
    last_used: float = 0.0
    last_error: str = ""

    def address(self) -> tuple[str, int]:
        parts = urlsplit(self.url)
        if parts.scheme != "http" or parts.hostname not in LOCAL_NAMES - {"host.docker.internal"}:
            raise ValueError(f"{self.name}: url must be http on this machine")
        return parts.hostname, parts.port or 80

    def answers(self) -> bool:
        connection = http.client.HTTPConnection(*self.address(), timeout=2)
        try:
            connection.request("GET", self.ready, headers=self.key_header())
            return connection.getresponse().status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            connection.close()

    def key(self) -> str | None:
        return Path(self.key_file).expanduser().read_text().strip() if self.key_file else None

    def key_header(self) -> dict[str, str]:
        key = self.key()
        return {"Authorization": f"Bearer {key}"} if key else {}


class Keeper:
    def __init__(self, config: dict, state_dir: Path, free_gb=free_memory_gb, pressure=memory_pressure):
        default = config.get("idle_minutes", 10)
        self.models = {n: Model(name=n, **{"idle_minutes": default, **m}) for n, m in config["models"].items()}
        self.wait_seconds = config.get("wait_seconds", 300)
        self.state_dir, self.free_gb, self.pressure = state_dir, free_gb, pressure
        self.changed = threading.Condition()  # guards everything below and the models' fields
        self.heavy: Model | None = None  # who may use the memory for a large model
        self.closing = False
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for model in self.models.values():
            model.address()
            self._adopt(model)

    # ── Processes ────────────────────────────────────────────────────────────

    def _note(self, model: Model) -> Path:
        return self.state_dir / f"{model.name}.json"

    def _adopt(self, model: Model) -> None:
        """A server this keeper started before it was itself restarted is still its own."""
        try:
            note = json.loads(self._note(model).read_text())
        except (OSError, ValueError):
            return
        if note.get("pid") and started_at(note["pid"]) == note.get("started") != "":
            model.process, model.last_used = note["pid"], time.monotonic()
            if model.heavy:
                self.heavy = model
            log(f"{model.name}: still running from before")
        else:
            self._note(model).unlink(missing_ok=True)

    def _alive(self, model: Model) -> bool:
        if model.process is None:
            return False
        try:
            done, _ = os.waitpid(model.process, os.WNOHANG)
            return done == 0
        except ChildProcessError:  # adopted: not our child
            try:
                os.kill(model.process, 0)
                return True
            except ProcessLookupError:
                return False

    def _stop(self, model: Model) -> None:
        """Stop a server that the keeper started. Called with the lock held."""
        pid = model.process
        if pid is None:
            return
        log(f"{model.name}: stopping")
        for sign, patience in ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0)):
            try:
                os.killpg(pid, sign)
            except (ProcessLookupError, PermissionError):
                break
            until = time.monotonic() + patience
            while self._alive(model) and time.monotonic() < until:
                time.sleep(0.05)
            if not self._alive(model):
                break
        model.process = None
        self._note(model).unlink(missing_ok=True)
        self.changed.notify_all()

    def _start(self, model: Model) -> None:
        """Start it and wait until it answers. Called without the lock, by one thread at a time."""
        free = self.free_gb()
        if model.memory_gb and free is not None and free < model.memory_gb:
            raise Refused(f"There isn't enough free memory for the local model {model.name}: it needs about "
                          f"{model.memory_gb:g} GB and {free:.0f} GB are free. Close something and try again.", retry_after=60)
        log(f"{model.name}: starting")
        begun = time.monotonic()
        for path in model.read_ahead:
            read_ahead(Path(path).expanduser(), lambda: model.starting and not self.closing)
        with open(self.state_dir / f"{model.name}.log", "wb") as out:
            child = subprocess.Popen(
                [os.path.expanduser(a) for a in model.start], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                env={**os.environ, **model.env}, start_new_session=True)
        with self.changed:
            model.process = child.pid
            self._note(model).write_text(json.dumps({"pid": child.pid, "started": started_at(child.pid)}))
        while not model.answers():
            problem = None
            if not self._alive(model):
                problem = "ended while starting"
            elif time.monotonic() - begun > model.start_seconds:
                problem = f"didn't answer within {model.start_seconds:g} seconds"
            elif self.closing:
                problem = "isn't started any more"
            if problem:
                with self.changed:
                    self._stop(model)
                    model.process = None
                raise Refused(f"The local model {model.name} {problem}. See {self.state_dir / (model.name + '.log')}.")
            time.sleep(0.1)
        log(f"{model.name}: ready after {time.monotonic() - begun:.1f} s")

    # ── Use ──────────────────────────────────────────────────────────────────

    def enter(self, model: Model, heavy: bool) -> None:
        """Wait until the model runs, and count this request. Every ``enter`` needs a ``leave``."""
        until = time.monotonic() + self.wait_seconds
        with self.changed:
            while True:
                if self.closing:
                    raise Refused("The model keeper is stopping.")
                if heavy and self.heavy is not model and (other := self.heavy):
                    if other.busy_heavy or other.starting:
                        if not self.changed.wait(max(0.0, until - time.monotonic())) and time.monotonic() >= until:
                            raise Refused(f"The local model {other.name} is still busy.", retry_after=30)
                        continue
                    left = other.last_used + other.keep_seconds - time.monotonic()
                    if left > 0 and self._alive(other):
                        if time.monotonic() >= until:
                            raise Refused(f"The local model {other.name} was used a moment ago.", retry_after=30)
                        self.changed.wait(min(left, max(0.0, until - time.monotonic())))
                        continue
                    self._stop(other)
                if heavy:
                    self.heavy = model
                if model.starting:
                    before = model.last_error
                    self.changed.wait(1)
                    if not model.starting and model.last_error and model.last_error != before:
                        raise Refused(model.last_error)
                    continue
                if self._alive(model) or model.answers():
                    model.busy += 1
                    model.busy_heavy += heavy
                    model.last_used = time.monotonic()
                    return
                model.process, model.starting, model.last_error = None, True, ""
                break
        try:
            self._start(model)
        except BaseException as e:
            with self.changed:
                model.last_error = str(e)
                if self.heavy is model:
                    self.heavy = None
            raise e if isinstance(e, Refused) else Refused(f"The local model {model.name} couldn't be started: {e}") from e
        else:
            with self.changed:
                model.busy += 1
                model.busy_heavy += heavy
                model.last_used = time.monotonic()
        finally:
            with self.changed:
                model.starting = False
                self.changed.notify_all()

    def running(self, model: Model) -> bool:
        """Looking at a list of models or a health check doesn't load one."""
        with self.changed:
            return not model.starting and (self._alive(model) or model.answers())

    def leave(self, model: Model, heavy: bool) -> None:
        with self.changed:
            model.busy -= 1
            model.busy_heavy -= heavy
            model.last_used = time.monotonic()
            self.changed.notify_all()

    def _may_idle(self, model: Model, pressure: int) -> float:
        """Seconds it may stay loaded without being used."""
        usual = model.idle_minutes * 60
        if not model.heavy or pressure < WARNING:
            return usual
        return min(usual, CRITICAL_IDLE_SECONDS if pressure >= CRITICAL else model.pressure_idle_minutes * 60)

    def unload_idle(self) -> None:
        pressure = self.pressure()
        with self.changed:
            for model in self.models.values():
                if model.process is None or model.starting or model.busy:
                    continue
                if not self._alive(model):
                    log(f"{model.name}: ended by itself")
                    model.process = None
                elif time.monotonic() - model.last_used >= self._may_idle(model, pressure):
                    if pressure >= WARNING and model.heavy:
                        log(f"{model.name}: memory is {'critical' if pressure >= CRITICAL else 'short'}")
                    self._stop(model)
                else:
                    continue
                if self.heavy is model:
                    self.heavy = None

    def status(self) -> dict:
        pressure = self.pressure()
        with self.changed:
            said = {}
            for m in self.models.values():
                ours = self._alive(m)
                state = "starting" if m.starting else "ready" if ours or m.answers() else "stopped"
                said[m.name] = {
                    "state": state, "started_by_keeper": ours, "requests": m.busy,
                    "unloads_in_seconds": max(0, round(self._may_idle(m, pressure) - (time.monotonic() - m.last_used)))
                    if ours and not m.busy and not m.starting else None,
                    "problem": m.last_error or None}
        return {"version": 1, "models": said, "memory_pressure": pressure}

    def close(self) -> None:
        self.closing = True
        with self.changed:
            self.changed.notify_all()
            for model in self.models.values():
                self._stop(model)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    keeper: Keeper

    def log_message(self, *args) -> None:
        pass

    def _say(self, status: int, body: dict, retry_after: int | None = None) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if retry_after:
            self.send_header("Retry-After", str(retry_after))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def _serve(self) -> None:
        try:
            # Keeps web pages out, also those whose name was pointed at this machine.
            if (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]") not in LOCAL_NAMES or self.headers.get("Origin"):
                raise Refused("Only programs on this machine may use this.", 403)
            if self.command == "GET" and self.path == "/status":
                return self._say(200, self.keeper.status())
            name, _, rest = self.path.lstrip("/").partition("/")
            model = self.keeper.models.get(name)
            if model is None:
                raise Refused("Not found", 404)
            key = model.key()
            given = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            if key and not hmac.compare_digest(key.encode(), given.encode()):  # before anything is started
                raise Refused("Wrong key", 401)
            if self.headers.get("Transfer-Encoding"):
                raise Refused("Send a Content-Length", 411)
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            heavy = model.heavy and not any(("/" + rest).startswith(p) for p in model.light_paths)
            if self.command == "POST" and rest == "prewarm":
                threading.Thread(target=self._prewarm, args=(model, heavy), daemon=True).start()
                return self._say(202, {"starting": name})
            if self.command in ("GET", "HEAD") and not self.keeper.running(model):
                raise Refused(f"The local model {name} isn't loaded now. The next question loads it.", 503)
            self.keeper.enter(model, heavy)
            try:
                self._pass_on(model, "/" + rest, body)
            finally:
                self.keeper.leave(model, heavy)
        except Refused as e:
            self._say(e.status, {"error": {"message": str(e), "type": "model_keeper", "code": e.status}}, e.retry_after)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    do_GET = do_POST = do_DELETE = do_HEAD = do_PUT = _serve

    def _prewarm(self, model: Model, heavy: bool) -> None:
        try:
            self.keeper.enter(model, heavy)
            self.keeper.leave(model, heavy)
        except Refused as e:
            log(f"{model.name}: {e}")

    def _pass_on(self, model: Model, path: str, body: bytes) -> None:
        upstream = http.client.HTTPConnection(*model.address(), timeout=1800)
        try:
            try:
                upstream.request(self.command, path, body=body or None,
                                 headers={k: v for k, v in self.headers.items() if k.lower() not in HOP})
                answer = upstream.getresponse()
            except (OSError, http.client.HTTPException) as e:
                raise Refused(f"The local model {model.name} stopped answering ({type(e).__name__}).", 502) from e
            self.send_response(answer.status)
            for k, v in answer.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            length = answer.getheader("Content-Length")
            if length is not None:
                self.send_header("Content-Length", length)
            else:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                while piece := answer.read1(65536):
                    self.wfile.write(piece if length is not None else b"%x\r\n%s\r\n" % (len(piece), piece))
                    self.wfile.flush()
                    model.last_used = time.monotonic()
                if length is None:
                    self.wfile.write(b"0\r\n\r\n")
            except (http.client.HTTPException, TimeoutError):
                self.close_connection = True  # cut off, and the client must see that it is
        finally:
            upstream.close()  # if the client has gone, this stops the generation


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        log(f"request failed: {sys.exc_info()[0].__name__}")  # the rest could quote the request


def serve(config: dict, state_dir: Path, **kw) -> tuple[Server, Keeper]:
    host, _, port = config.get("listen", "127.0.0.1:8090").rpartition(":")
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("listen must be 127.0.0.1")
    keeper = Keeper(config, state_dir, **kw)
    server = Server((host, int(port)), type("H", (Handler,), {"keeper": keeper}))

    def tidy() -> None:
        while not keeper.closing:
            time.sleep(min(5.0, *(m.idle_minutes * 30 for m in keeper.models.values())) or 0.05)
            keeper.unload_idle()

    threading.Thread(target=tidy, daemon=True).start()
    return server, keeper


def main() -> None:
    config = json.loads(Path(sys.argv[1]).expanduser().read_text())
    server, keeper = serve(config, Path(config.get("state_dir", "~/.cache/sutra-models")).expanduser())

    def stop(*_args) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("listening on " + ":".join(map(str, server.server_address[:2])))
    server.serve_forever(poll_interval=0.2)
    keeper.close()


if __name__ == "__main__":
    main()
