"""A private deployment doesn't start unprotected, and no scheduled job gets out of it.

Needs Postgres and Redis on this machine. Uses databases of its own next to the test one:
    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_deployment_db.py
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

BASE = os.environ.get("SUTRA_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not BASE, reason="SUTRA_TEST_DATABASE_URL not set")
BACKEND = Path(__file__).parent.parent
# Another address in a review of this repository, which has services of its own (scripts/review_worker).
REDIS = os.environ["REDIS_URL"] if os.environ.get("REDIS_URL", "").startswith("unix://") else "redis://localhost:6379/13"
BROKER = REDIS.replace("unix://", "redis+socket://")


def _database(name):
    """The same server, with any settings behind the name."""
    server, _, last = BASE.rpartition("/")
    return f"{server}/{name}" + last[len(last.partition("?")[0]):]


async def _admin(sql):
    import asyncpg

    conn = await asyncpg.connect(_database("postgres").replace("+asyncpg", ""))
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest.fixture
def env(tmp_path):
    name = f"sutra_deploy_test_{uuid.uuid4().hex[:8]}"
    asyncio.run(_admin(f"CREATE DATABASE {name}"))
    yield {
        "PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "USER": os.environ.get("USER", ""),
        "PYTHONPATH": str(BACKEND), "PYTHONDONTWRITEBYTECODE": "1",
        "DATABASE_URL": _database(name), "REDIS_URL": REDIS,
        "CELERY_BROKER_URL": BROKER, "CELERY_RESULT_BACKEND": BROKER,
        "SECRET_KEY": "x" * 48, "ENCRYPTION_KEY": Fernet.generate_key().decode(), "DEBUG": "false", "MLFLOW_ENABLED": "false",
        "OLLAMA_BASE_URL": "http://127.0.0.1:1", "GROQ_API_KEY": "dummy", "YOUTUBE_API_KEY": "dummy", "GOOGLE_API_KEY": "dummy",
        "CUSTOM_SKILLS_DIR": str(tmp_path), "FLEET_REPOS": "x/y", "FLEET_WORKER_TOKEN": "dummy",
        "TELEGRAM_BOT_TOKEN": "1:dummy", "TELEGRAM_DEFAULT_CHAT_ID": "1", "SMTP_HOST": "smtp.example.com",
        "SMTP_USER": "u", "SMTP_PASS": "p", "cwd": str(tmp_path),
    }
    asyncio.run(_admin(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))


def _run(env, args, timeout=180, **extra):
    env = {**env, **extra}
    return subprocess.run([sys.executable, *args], cwd=env.pop("cwd"), env=env, capture_output=True, text=True, timeout=timeout)


def _jobs(env, **extra):
    done = _run(env, ["-m", "tests.deployment_support"], **extra)
    line = next((x for x in done.stdout.splitlines() if x.startswith("REPORT ")), None)
    assert line, done.stdout[-3000:] + done.stderr[-3000:]
    return json.loads(line[7:])


OUTSIDE = {"execute_job_search", "run_h1b_quarterly_refresh", "run_evolve_competitor_monitor", "run_fleet_triage",
           "run_fleet_watchdog", "run_forge_queue", "refresh_social_pulse"}
INSIDE = {"execute_workflow", "execute_job", "execute_batch_job", "execute_trigger", "expire_pending_approvals",
          "run_scheduled_checkins", "run_memory_maintenance", "run_evolve_daily_analysis", "run_alert_evaluation",
          "run_project_compaction", "forget", "forget_desktop"}


def test_no_scheduled_job_leaves_a_private_deployment(env):
    report = _jobs(env, DEPLOYMENT_PROFILE="private_local")
    assert report["private"] is True
    assert set(report["jobs"]) == OUTSIDE | INSIDE, "a job was added or removed: classify it and test it here"
    assert set(report["skipped"]) == OUTSIDE
    assert report["leaked"] == []
    # Not merely refused: nothing but a cloud model was even asked for.
    assert set(report["refused"]) <= {"model"}


def test_the_same_jobs_do_go_out_when_connected(env):
    """The control: this test would notice a leak."""
    report = _jobs(env, DEPLOYMENT_PROFILE="connected")
    assert report["private"] is False and report["skipped"] == {}
    pulse = " ".join(report["jobs"]["refresh_social_pulse"]["leaks"])
    for host in ("reddit.com", "hacker-news", "trends.google.com", "googleapis.com"):
        assert host in pulse
    for job in ("execute_job", "execute_batch_job", "run_h1b_quarterly_refresh", "expire_pending_approvals"):
        assert report["jobs"][job]["leaks"], job


# ── Starting the server ──────────────────────────────────────────────────────


def _port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(env, loop, **extra):
    """(started, output). Stops the server again."""
    env, port = {**env, **extra}, _port()
    log = open(Path(env["cwd"]) / "server.log", "w+")  # a pipe would fill up and stop the server
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--loop", loop],
        cwd=env.pop("cwd"), env=env, stdout=log, stderr=subprocess.STDOUT)
    started, end = False, time.time() + 90
    while time.time() < end and process.poll() is None and not started:
        try:
            started = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1).status == 200
        except OSError:
            time.sleep(0.3)
    if process.poll() is None:
        process.terminate()
    process.wait(timeout=60)
    log.seek(0)
    return started, log.read()


def test_private_server_starts_protected(env):
    started, output = _serve(env, "asyncio", DEPLOYMENT_PROFILE="private_local")
    assert started, output[-3000:]
    assert "network protection verified" in output
    assert "Telegram are not started" in output


def test_private_server_refuses_uvloop(env):
    """The regression: uvloop went round the protection, and nothing said so."""
    started, output = _serve(env, "uvloop", DEPLOYMENT_PROFILE="private_local")
    assert not started
    assert "uvloop" in output and "protection doesn't hold" in output


def test_private_server_refuses_a_remote_database(env):
    started, output = _serve(env, "asyncio", DEPLOYMENT_PROFILE="private_local", REDIS_URL="redis://redis.example.com:6379/0")
    assert not started and "another machine" in output


def _make_private_agent(env):
    started, output = _serve(env, "asyncio", DEPLOYMENT_PROFILE="connected")
    assert started, output[-3000:]
    _sql(env, "UPDATE agents SET execution_profile = 'private_local' WHERE name = 'Ink'")


def _sql(env, sql):
    import asyncpg

    async def run():
        conn = await asyncpg.connect(env["DATABASE_URL"].replace("+asyncpg", ""))
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(run())


def test_a_forgotten_setting_counts_as_private(env):
    """What went wrong in the voice trial: a private agent, and no word about the rest."""
    _make_private_agent(env)
    started, output = _serve(env, "asyncio")
    assert started and "DEPLOYMENT_PROFILE is not set" in output and "verified" in output
    started, output = _serve(env, "uvloop")
    assert not started and "protection doesn't hold" in output


def test_worker_refuses_to_start_unprotected(env):
    code = WORKER
    soon = "import app.worker\napp.worker._WAIT_FOR_MIGRATION_SECONDS = 1\n"
    good = _run(env, ["-c", soon + code], DEPLOYMENT_PROFILE="")  # still no tables, so no settings
    assert good.returncode != 0 and "GOING ON" not in good.stdout and "Refusing to start" in good.stderr
    started, _ = _serve(env, "asyncio", DEPLOYMENT_PROFILE="private_local")
    assert started
    ok = _run(env, ["-c", code + "\nfrom app.core import execution_profile as ep\nassert ep.deployment_locked()"],
              DEPLOYMENT_PROFILE="private_local")
    assert "GOING ON" in ok.stdout and ok.returncode == 0, ok.stderr[-2000:]
    bad = _run(env, ["-c", code], DEPLOYMENT_PROFILE="private_local", CELERY_BROKER_URL="redis://8.8.8.8/0")
    assert bad.returncode != 0 and "GOING ON" not in bad.stdout


WORKER = "from app.worker import celery_app\nfrom celery.signals import worker_init\nworker_init.send(sender=None)\nprint('GOING ON')"
MIGRATE = """
import asyncio
from app import models
from app.db.session import engine
from app.models.base import Base
async def main():
    async with engine.begin() as c: await c.run_sync(Base.metadata.create_all)
asyncio.run(main())
"""


def test_worker_waits_for_the_backend_to_update_the_database(env):
    """Compose starts both at once. The worker isn't restarted, so it mustn't give up."""
    cwd = env.pop("cwd")
    worker = subprocess.Popen([sys.executable, "-c", WORKER], env=env, cwd=cwd, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        assert any("Waiting" in line for line in iter(worker.stdout.readline, ""))
        subprocess.run([sys.executable, "-c", MIGRATE], env=env, cwd=cwd, check=True, timeout=60)
        assert "GOING ON" in worker.communicate(timeout=60)[0] and worker.returncode == 0
    finally:
        worker.kill()


def test_worker_waits_for_nothing_else(env):
    cwd = env.pop("cwd")
    env["DATABASE_URL"] = "postgresql+asyncpg://nobody@127.0.0.1:1/x"
    done = subprocess.run([sys.executable, "-c", WORKER], env=env, cwd=cwd, text=True, capture_output=True, timeout=60)
    assert done.returncode != 0 and "Refusing to start" in done.stderr and "Waiting" not in done.stdout


# ── Private beside cloud ─────────────────────────────────────────────────────


def _mixed(env, *args):
    done = _run(env, ["-m", "tests.mixed_support", *args], timeout=400, DEPLOYMENT_PROFILE="connected", OPENAI_API_KEY="dummy")
    line = next((x for x in done.stdout.splitlines() if x.startswith("REPORT ")), None)
    assert line, done.stdout[-3000:] + done.stderr[-3000:]
    return json.loads(line[7:])


def test_nothing_private_leaves_while_cloud_agents_work(env):
    """Private turns, cloud turns that try every reading tool, and background work, all at once."""
    report = _mixed(env, "20")
    assert report["sent"] > 100 and report["turns"]["private"] > 5 and report["turns"]["cloud"] > 20
    assert len(report["tools"]) > 12
    assert report["marked"] == 0, report["example"]
    assert report["sent_by_private"] == []


def test_the_mixed_test_would_notice(env):
    report = _mixed(env, "8", "--no-rules")
    assert report["marked"] > 0
