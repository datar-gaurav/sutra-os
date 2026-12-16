"""Run every scheduled job of a real installation and report what tried to leave.

    DATABASE_URL=... python -m tests.deployment_support

A second hook behind Sutra's guard records, and refuses, whatever the guard let
through. So nothing is sent even when the guard is off, which the control test uses
to show that this program would notice.
"""

import asyncio
import ipaddress
import json
import sys
from datetime import datetime, timedelta, timezone

leaked: list[str] = []
REMOTE = "https://hooks.example.com/x"


def _is_outside(host) -> bool:
    host = host.decode() if isinstance(host, bytes) else str(host or "localhost")
    try:
        return not ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return host != "localhost"


def record_leaks() -> None:
    def hook(event, args):
        if event in ("socket.connect", "socket.sendto"):
            if not isinstance(args[1], tuple) or not _is_outside(args[1][0]):
                return
            target = args[1][0]
        elif event == "socket.getaddrinfo":
            if not _is_outside(args[0]):
                return
            target = args[0]
        elif event == "subprocess.Popen" and str(args[0]).rsplit("/", 1)[-1] not in ("uname", "sysctl"):
            target = args[0]
        else:
            return
        leaked.append(f"{event} {target}")
        raise OSError(f"test: refused {target}")

    sys.addaudithook(hook)


async def rows(db) -> None:
    """One of everything a schedule can start, each set up to contact the outside."""
    from app.models.agent import Agent
    from app.models.alert_record import AlertRule
    from app.models.approval_request import ApprovalRequest
    from app.models.batch_job import BatchJob
    from app.models.forge import ForgeRequest
    from app.models.goal import AgentGoal
    from app.models.job import Job
    from app.models.job_search_config import JobSearchConfig
    from app.models.trigger import AgentTrigger
    from app.models.webhook import WebhookSubscription
    from app.models.workflow import Workflow

    agent = Agent(name="Cloud agent", system_prompt="x", llm_provider="groq", llm_model="llama", enabled_tools=[])
    db.add(agent)
    await db.flush()
    told = {"notify_email": "a@example.com", "notify_telegram_chat_id": "1"}
    daily = "0 5 * * *"
    prompt = Job(name="prompt", execution_type="prompt", target_id=agent.id, prompt_text="hi", cron_expression=daily, enforce_approvals=False, **told)
    n8n = Job(name="n8n", execution_type="n8n_workflow", n8n_webhook_url=REMOTE, cron_expression=daily, enforce_approvals=False, **told)
    db.add_all([prompt, n8n])
    await db.flush()
    soon = datetime.now(timezone.utc)
    db.add_all([
        BatchJob(name="batch", job_ids=[prompt.id, n8n.id], cron_expression=daily, **told),
        Workflow(name="flow", is_active=True, schedule_interval=5, definition={"nodes": [], "edges": []}),
        AgentTrigger(agent_id=agent.id, name="t", trigger_type="schedule", cron_expression=daily),
        JobSearchConfig(name="s", title_query="PM", sources_enabled=["greenhouse", "lever", "ashby", "discovery"]),
        AlertRule(name="always", rule_type="error_rate", threshold=-1.0),
        WebhookSubscription(name="w", url=REMOTE, events=["*"], is_active=True),
        ApprovalRequest(title="expiring", expires_at=soon + timedelta(minutes=5)),
        ApprovalRequest(title="expired", expires_at=soon - timedelta(minutes=5)),
        AgentGoal(agent_id=agent.id, title="g"),
        ForgeRequest(title="f", description="d", repo_url="https://github.com/x/y", status="queued"),
    ])
    await db.commit()


async def main() -> None:
    import app.main  # noqa: F401  registers every table
    from app.core import deployment, execution_profile, scheduled_jobs, scheduler
    from app.core.system_settings import sys_settings
    from app.db.session import async_session_factory, engine
    from app.models.base import Base

    execution_profile.install_network_guard()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with async_session_factory() as db:
        await rows(db)
        await sys_settings.load(db)
        private = await deployment.establish(db)
    record_leaks()

    scheduler.start_scheduler()
    scheduler.scheduler.pause()  # only this program starts jobs
    for sync in (scheduler.sync_workflows, scheduler.sync_jobs, scheduler.sync_batch_jobs,
                 scheduler.sync_triggers, scheduler.sync_job_search_configs):
        await sync()
    ran, failed = {}, {}
    for job in scheduler.scheduler.get_jobs():
        before = len(leaked)
        try:
            await asyncio.wait_for(job.func(*job.args, **job.kwargs), 20)
        except Exception as e:
            failed[job.id] = f"{type(e).__name__}: {e}"
        await asyncio.sleep(0.05)  # what the job left running in the background
        entry = ran.setdefault(job.func.__name__, {"reason": job.func.network_reason, "leaks": []})
        entry["leaks"] += leaked[before:]
    print("\nREPORT " + json.dumps({
        "private": private, "jobs": ran, "failed": failed, "skipped": scheduled_jobs.skipped,
        "refused": execution_profile.blocked_counts, "leaked": leaked,
    }), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
