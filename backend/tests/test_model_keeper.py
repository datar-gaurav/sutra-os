"""The model keeper starts servers on demand, one large one at a time, and stops them when idle."""

import http.client
import importlib.util
import json
import os
import signal
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "model_keeper.py"
spec = importlib.util.spec_from_file_location("model_keeper", SCRIPT)
mk = importlib.util.module_from_spec(spec)
sys.modules["model_keeper"] = mk
spec.loader.exec_module(mk)

FAKE = '''
import json, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
port, starts, slow = int(sys.argv[1]), sys.argv[2], float(sys.argv[3])
open(starts, "a").write("x")
time.sleep(slow)
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(200); self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
        try:
            for i in range(body["n"]):
                p = f"data: {i}\\n\\n".encode()
                self.wfile.write(b"%x\\r\\n%s\\r\\n" % (len(p), p)); self.wfile.flush(); time.sleep(body.get("pause", 0))
            self.wfile.write(b"0\\r\\n\\r\\n")
        except OSError:
            open(starts + ".gone", "a").write("x")
ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''


def _port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def world(tmp_path):
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE)
    (tmp_path / "key").write_text("secret\n")

    class World:
        free = 100.0
        pressure = 1
        dir = tmp_path

        def model(self, name, slow=0.2, **kw):
            port = _port()
            return {"url": f"http://127.0.0.1:{port}", "start": [sys.executable, str(fake), str(port), str(tmp_path / name), str(slow)],
                    "ready": "/health", "memory_gb": 5, **kw}

        def open(self, **config):
            self.server, self.keeper = mk.serve({"listen": f"127.0.0.1:{_port()}", **config}, tmp_path / "state", free_gb=lambda: self.free, pressure=lambda: self.pressure)
            threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
            return self

        def call(self, path, body=None, method=None, **headers):
            c = http.client.HTTPConnection(*self.server.server_address, timeout=20)
            c.request(method or ("POST" if body is not None else "GET"), path, json.dumps(body) if body is not None else None, headers)
            r = c.getresponse()
            return r.status, r.read()

        def starts(self, name):
            p = tmp_path / name
            return len(p.read_text()) if p.exists() else 0

        def state(self, name):
            return json.loads(self.call("/status")[1])["models"][name]

    w = World()
    yield w
    w.server.shutdown()
    w.keeper.close()


def _until(check, seconds=8):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end
        time.sleep(0.05)


def test_starts_once_streams_and_unloads(world):
    world.open(models={"a": world.model("a", idle_minutes=0.02)})
    assert world.state("a")["state"] == "stopped"
    assert world.call("/a/v1/models")[0] == 503 and world.starts("a") == 0  # looking doesn't load it
    with ThreadPoolExecutor(5) as pool:
        answers = list(pool.map(lambda _: world.call("/a/v1/chat", {"n": 3}), range(5)))
    assert answers == [(200, b"data: 0\n\ndata: 1\n\ndata: 2\n\n")] * 5 and world.starts("a") == 1
    _until(lambda: world.state("a")["state"] == "stopped")
    assert world.call("/a/v1/chat", {"n": 1})[0] == 200 and world.starts("a") == 2


def test_long_answer_is_not_cut_off_by_the_idle_time(world):
    world.open(models={"a": world.model("a", idle_minutes=0.005)})
    assert world.call("/a/x", {"n": 10, "pause": 0.15})[1].count(b"data") == 10


def test_short_memory_unloads_an_unused_large_model_sooner(world):
    world.open(models={"a": world.model("a", pressure_idle_minutes=0.01), "small": world.model("small", heavy=False)}, idle_minutes=0.3)
    for name in ("a", "small"):
        assert world.call(f"/{name}/x", {"n": 1})[0] == 200
    time.sleep(1.5)
    world.keeper.unload_idle()
    assert world.state("a")["state"] == "ready"  # enough memory: the usual time
    world.pressure = 2
    assert json.loads(world.call("/status")[1])["memory_pressure"] == 2 and world.state("a")["unloads_in_seconds"] == 0
    world.keeper.unload_idle()
    assert world.state("a")["state"] == "stopped" and world.state("small")["state"] == "ready"


def test_critical_memory_never_cuts_off_an_answer(world, monkeypatch):
    monkeypatch.setattr(mk, "CRITICAL_IDLE_SECONDS", 0.1)
    world.open(models={"a": world.model("a")})
    world.pressure = 4
    with ThreadPoolExecutor(1) as pool:
        answer = pool.submit(world.call, "/a/x", {"n": 8, "pause": 0.2})
        while not answer.done():
            world.keeper.unload_idle()
            time.sleep(0.05)
        assert answer.result()[1].count(b"data") == 8
    _until(lambda: world.keeper.unload_idle() or world.state("a")["state"] == "stopped")


def test_two_large_models_never_run_together(world):
    world.open(models={"a": world.model("a"), "b": world.model("b")})
    together = []

    def watch():
        while not done.is_set():
            both = [m.answers() for m in world.keeper.models.values()]
            together.append(all(both))
            time.sleep(0.01)

    done = threading.Event()
    threading.Thread(target=watch, daemon=True).start()
    with ThreadPoolExecutor(6) as pool:
        answers = list(pool.map(lambda i: world.call(f"/{'ab'[i % 2]}/x", {"n": 4, "pause": 0.05}), range(6)))
    done.set()
    assert [s for s, _ in answers] == [200] * 6 and all(b.count(b"data") == 4 for _, b in answers)
    assert together and not any(together)


def test_a_conversation_isnt_cut_between_two_sentences(world):
    world.open(models={"talk": world.model("talk", keep_seconds=1.5), "job": world.model("job")})
    world.call("/talk/x", {"n": 1})
    begun = time.monotonic()
    with ThreadPoolExecutor() as pool:
        job = pool.submit(world.call, "/job/x", {"n": 1})
        time.sleep(0.8)
        assert world.call("/talk/x", {"n": 1})[0] == 200  # the next sentence, without loading it again
        assert job.result()[0] == 200
    assert time.monotonic() - begun > 2.2 and world.starts("talk") == world.starts("job") == 1


def test_small_requests_run_beside_a_large_model(world):
    world.open(models={"a": world.model("a"), "b": world.model("b", light_paths=["/embed"])})
    assert world.call("/a/x", {"n": 1})[0] == 200
    assert world.call("/b/embed", {"n": 1})[0] == 200
    assert world.state("a")["state"] == world.state("b")["state"] == "ready"


def test_refuses_without_memory_and_says_why(world):
    world.open(models={"a": world.model("a")})
    world.free = 2.0
    status, body = world.call("/a/x", {"n": 1})
    assert status == 503 and b"enough free memory" in body and world.starts("a") == 0
    world.free = 50.0
    assert world.call("/a/x", {"n": 1})[0] == 200


def test_key_and_web_pages(world):
    world.open(models={"a": world.model("a", key_file=str(world.dir / "key"))})
    assert world.call("/a/x", {"n": 1})[0] == 401
    assert world.call("/a/x", {"n": 1}, Authorization="Bearer wrong")[0] == 401
    assert world.call("/a/x", {"n": 1}, Authorization="Bearer secret", Origin="https://example.com")[0] == 403
    assert world.call("/a/x", {"n": 1}, Authorization="Bearer secret", Host="example.com")[0] == 403
    assert world.starts("a") == 0
    assert world.call("/a/x", {"n": 1}, Authorization="Bearer secret")[0] == 200
    assert world.call("/a/prewarm", {}, Authorization="Bearer no")[0] == 401


def test_a_server_that_cannot_start_is_reported_to_all_who_wait(world):
    broken = {**world.model("a"), "start": [sys.executable, "-c", "import time; time.sleep(.5); raise SystemExit(1)"]}
    world.open(models={"a": broken, "b": world.model("b")})
    with ThreadPoolExecutor(3) as pool:
        answers = list(pool.map(lambda _: world.call("/a/x", {"n": 1}), range(3)))
    assert all(s == 503 and b"ended while starting" in b for s, b in answers)
    assert world.call("/b/x", {"n": 1})[0] == 200  # it doesn't keep the place


def test_client_that_leaves_stops_the_answer(world):
    world.open(models={"a": world.model("a")})
    world.call("/a/x", {"n": 1})
    c = http.client.HTTPConnection(*world.server.server_address, timeout=5)
    c.request("POST", "/a/x", json.dumps({"n": 1000, "pause": 0.02}))
    r = c.getresponse()
    r.read1(10)
    r.close()
    c.close()
    _until(lambda: (world.dir / "a.gone").exists() and world.state("a")["requests"] == 0)


def test_keeper_that_was_killed_finds_its_server_again_and_leaves_others_alone(world):
    mine, other = world.model("a"), world.model("b")
    import subprocess

    foreign = subprocess.Popen(other["start"])
    try:
        world.open(models={"a": mine, "b": other})
        world.call("/a/x", {"n": 1})
        pid = world.keeper.models["a"].process
        world.server.shutdown()
        world.keeper.closing = True  # as if killed: nothing is stopped
        world.open(models={"a": {**mine, "idle_minutes": 0.01}, "b": {**other, "idle_minutes": 0.01}})
        assert world.keeper.models["a"].process == pid
        _until(lambda: world.state("a")["state"] == "stopped")
        assert world.call("/b/x", {"n": 1})[0] == 200 and world.starts("b") == 1
        time.sleep(1.5)
        assert foreign.poll() is None
    finally:
        os.kill(foreign.pid, signal.SIGTERM)
        foreign.wait()


def test_only_this_machine(world):
    world.open(models={})
    for bad in ({"listen": "0.0.0.0:1", "models": {}}, {"models": {"a": {"url": "http://10.0.0.1:1", "start": []}}}):
        with pytest.raises(ValueError):
            mk.serve(bad, world.dir / "other")


def test_the_model_file_is_read_ahead_and_a_missing_one_does_not_matter(world, tmp_path):
    file = tmp_path / "model.gguf"
    file.write_bytes(os.urandom(1_000_003))
    read = []
    real = mk.read_ahead

    def watch(path, wanted):
        read.append(path.name)
        return real(path, wanted)

    mk.read_ahead = watch
    try:
        world.open(models={"a": {**world.model("a"), "read_ahead": [str(file), str(tmp_path / "gone.gguf")]}})
        assert world.call("/a/x", {"n": 1})[0] == 200 and world.call("/a/x", {"n": 1})[0] == 200
    finally:
        mk.read_ahead = real
    assert read == ["model.gguf", "gone.gguf"]  # once, at the start
    threads = real(file, lambda: True)
    [t.join(5) for t in threads]
    assert len(threads) == 4 and not any(t.is_alive() for t in threads)
