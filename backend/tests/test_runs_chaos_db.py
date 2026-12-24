"""Durable runs under random kills, freezes, cancels and competing executors.

RUNS_CHAOS_ROUNDS and RUNS_CHAOS_SEED make it longer or repeat one sequence.
"""

import asyncio
import json
import os
import random
import signal
import subprocess
import sys
from collections import Counter

import pytest
from aiohttp import web

from app.config import settings
from app.core.agent_manager import agent_manager
from app.core.runs import store
from app.core.system_settings import sys_settings
from tests import runs_support as rs
from tests.test_runs_db import effects, env, events, new, replay  # noqa: F401  (env is a fixture)

pytestmark = pytest.mark.skipif(not rs.URL, reason="needs SUTRA_TEST_DATABASE_URL")
ENDED = {"succeeded", "cancelled", "failed", "outcome_unknown"}


async def _model():
    """Asks for two notes, one after the other, then finishes. Slow enough to be interrupted."""

    async def handle(request):
        messages = (await request.json())["messages"]
        question = max(i for i, m in enumerate(messages) if m["role"] == "user")
        name, step = messages[question]["content"].split()[-1], len(messages) - question
        sent = sum(m["role"] == "tool" for m in messages[question:])
        words = [f"[{sent}", f"-{name}", "] "]
        resp = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await resp.prepare(request)

        async def send(delta, finish=None):
            await resp.write(b"data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
                             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}).encode() + b"\n\n")

        for word in words:
            await send({"role": "assistant", "content": word})
            await asyncio.sleep(random.uniform(0, 0.08))
        if sent < 2:
            await send({"tool_calls": [{"index": 0, "id": f"c{step}", "type": "function", "function": {
                "name": "send_note", "arguments": json.dumps({"text": f"{name}.{sent}"})}}]})
        await send({}, "tool_calls" if sent < 2 else "stop")
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1", runner


async def test_random_crashes_freezes_and_cancels(env):  # noqa: F811
    seed = int(os.environ.get("RUNS_CHAOS_SEED") or random.randrange(10**6))
    rnd = random.Random(seed)
    print("seed", seed)
    url, web_runner = await _model()
    await rs.start_agent(url)
    overrides = {**sys_settings._overrides, "runs_lease_seconds": 1.5, "runs_cancel_grace_seconds": 1, "runs_max_concurrent": 3}

    def spawn():
        return subprocess.Popen([sys.executable, "-m", "tests.runs_support", "slow", url, str(env.log)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env={**os.environ, "RUN_SETTINGS": json.dumps(overrides),
                                     "ENCRYPTION_KEY": settings.encryption_key})

    children, frozen = [spawn() for _ in range(3)], []
    try:
        for round_ in range(int(os.environ.get("RUNS_CHAOS_ROUNDS", 1))):
            runs = {f"r{round_}x{i}": await new(f"please do r{round_}x{i}") for i in range(12)}
            cancelled = set()

            async def states():
                return {n: (await store.get(r.id, r.user_id)) for n, r in runs.items()}

            loop = asyncio.get_running_loop()
            end = loop.time() + 90
            trouble_until = loop.time() + 20
            while True:
                now = await states()
                if all(r.status in ENDED for r in now.values()):
                    break
                assert loop.time() < end, f"seed {seed}: {Counter(r.status for r in now.values())}"
                if loop.time() < trouble_until:
                    roll, i = rnd.random(), rnd.randrange(len(children))
                    if roll < 0.15:
                        children[i].kill()
                        children[i].wait()
                        children[i] = spawn()
                    elif roll < 0.3 and children[i].poll() is None:
                        children[i].send_signal(signal.SIGSTOP)
                        frozen.append((loop.time() + rnd.uniform(0.5, 4), children[i]))
                    elif roll < 0.4:
                        name = rnd.choice(list(runs))
                        try:
                            await store.request_stop(runs[name].id, rs.USER, "cancel")
                            cancelled.add(name)
                        except store.RunConflict:
                            pass
                for item in [f for f in frozen if f[0] < loop.time()]:
                    frozen.remove(item)
                    if item[1].poll() is None:
                        item[1].send_signal(signal.SIGCONT)
                await asyncio.sleep(0.15)
            for _, child in frozen:  # a sleeper that wakes after it is all over must change nothing
                if child.poll() is None:
                    child.send_signal(signal.SIGCONT)
            frozen.clear()
            before = {n: r.last_seq for n, r in now.items()}
            await asyncio.sleep(2.5)

            lines = Counter(env.log.read_text().splitlines())
            assert all(n == 1 for n in lines.values()), f"seed {seed}: repeated {[k for k, n in lines.items() if n > 1]}"
            for name, row in (await states()).items():
                where = f"seed {seed} {name} {row.status}"
                evts, acts = await events(row), await effects(env, row)
                assert row.last_seq == before[name], where
                assert [e.seq for e in evts] == list(range(1, row.last_seq + 1)), where
                assert evts[-1].type == row.status, where
                sent = [f"send_note:{name}.{i}" in lines for i in (0, 1)]
                assert sent != [False, True], where
                if row.status == "succeeded":
                    assert sent == [True, True] and [a.status for a in acts] == ["returned"] * 2, where
                    assert row.result == replay(evts) == f"[0-{name}] [1-{name}] [2-{name}] ", where
                elif row.status == "cancelled":
                    assert name in cancelled and all(a.status in ("returned", "failed") for a in acts), where
                    assert sum(sent) == sum(a.status == "returned" for a in acts), where
                elif row.status == "outcome_unknown":
                    assert "unknown" in [a.status for a in acts], where
                else:
                    assert row.error_code == "too_many_crashes", where
            print(round_, Counter(r.status for r in now.values()), "crashes", sum(r.crashes for r in now.values()))
    finally:
        for child in children:
            child.kill()
            child.wait()
        await web_runner.cleanup()
        await agent_manager.stop_agent(rs.AGENT)
