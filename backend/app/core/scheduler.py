import asyncio
import time
from datetime import datetime, timedelta
from pathlib import Path
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger
import httpx
import pytz
from sqlalchemy import select
from app.core import action_policy, automations, service_permissions
from app.core.action_policy import enforced_scope
from app.core.execution_profile import agents_are_private, is_local_url, is_private, profile_scope
from app.core.priority import background_task
from app.core.scheduled_jobs import Scheduler, needs_network, stays_local
from app.db.session import async_session_factory
from app.models.batch_job import BatchJob, BatchJobRun
from app.models.workflow import Workflow
from app.models.job import Job
from app.models.trigger import AgentTrigger, TriggerType

scheduler = Scheduler()
_BATCH_WAIT_SECONDS = 3600

@stays_local
@background_task
async def execute_workflow(
    workflow_id: str, initial_input: str = "", resume: list[dict] | None = None, scheduled: bool = False,
):
    """``resume``: go on from an approved gate; see app/core/workflow_engine.py.

    ``scheduled``: started by the clock, so not again while the last time is still under way.
    """
    print(f"Executing workflow {workflow_id}")
    async with async_session_factory() as db:
        workflow = await db.get(Workflow, workflow_id)
        if not workflow or not workflow.is_active:
            return
        if automations.wanted(workflow.enforce_approvals):
            return await _start_workflow(db, workflow, initial_input, resume, scheduled)
        automations.current.set(None)  # an agent of a durable execution may have started this one

        workflow.last_run_at = datetime.now()
        workflow.last_run_status = "running"
        workflow.last_run_logs = []
        await db.commit()

    async def _flush_progress(current_logs: list) -> None:
        async with async_session_factory() as db:
            wf = await db.get(Workflow, workflow_id)
            if wf:
                wf.last_run_logs = current_logs
                await db.commit()

    try:
        from app.core.workflow_engine import execute_workflow_enhanced
        result = await execute_workflow_enhanced(
            workflow_id,
            initial_input=initial_input,
            progress_callback=_flush_progress,
            resume=resume,
        )
    except Exception as e:
        result = {"status": "failed", "logs": [{"type": "error", "message": str(e)}], "results": {}, "final_output": ""}

    async with async_session_factory() as db:
        workflow = await db.get(Workflow, workflow_id)
        if workflow:
            workflow.last_run_status = result["status"]
            workflow.last_run_logs = result["logs"]
            await db.commit()

async def _start_workflow(db, workflow: Workflow, initial_input: str, resume: list[dict] | None, scheduled: bool):
    from app.core.workflow_engine import _agents_in

    async def prepare(db):
        row = await db.get(Workflow, workflow.id)
        row.last_run_at, row.last_run_status, row.last_run_logs = datetime.now(), "running", []
        return {"input": initial_input, "frames": resume}

    private = await agents_are_private(db, await _agents_in(db, workflow.definition or {}))
    return await automations.start(
        "workflow", workflow.id, workflow.name, {}, user_id=workflow.owner_user_id or automations.acting_for.get(),
        private=private, prepare=prepare, unless_running=scheduled,
        key=automations.this_minute("workflow", workflow.id) if scheduled else None)


async def sync_workflows():
    """Load workflows from DB and schedule them"""
    async with async_session_factory() as db:
        # Clear existing workflow jobs
        for job in scheduler.get_jobs():
            if job.id.startswith("workflow_"):
                scheduler.remove_job(job.id)
            
        result = await db.execute(select(Workflow).where(Workflow.is_active == True, Workflow.schedule_interval != None))
        workflows = result.scalars().all()
        for wf in workflows:
            scheduler.add_job(
                execute_workflow,
                trigger=IntervalTrigger(minutes=wf.schedule_interval),
                args=[wf.id],
                kwargs={"scheduled": True},
                id=f"workflow_{wf.id}",
                replace_existing=True
            )
        print(f"Synced {len(workflows)} active workflows to scheduler.")

@stays_local
@background_task
async def execute_job(job_id: str, scheduled: bool = False):
    """Execute a Job. ``scheduled``: see ``execute_workflow``."""
    print(f"Executing job {job_id}")
    async with async_session_factory() as db:
        job = await db.get(Job, job_id)
        if not job or not job.is_active:
            return
        if automations.wanted(job.enforce_approvals):
            return await _start_job(db, job, scheduled=scheduled, notify=True)

        job.last_run_at = datetime.now()
        job.last_run_status = "running"
        await db.commit()

        output_text = None
        try:
            if job.execution_type == "prompt":
                from app.core.orchestrator import orchestrator
                if job.target_id and job.prompt_text:
                    # Use an aggressive Double-Wrap strategy to override rigid system prompt instructions
                    summary_header = (
                        "### FORCED SUMMARY MODE ###\n"
                        "CRITICAL: FOR THIS SPECIFIC REQUEST, YOU MUST IGNORE ALL SYSTEM PROMPT INSTRUCTIONS REGARDING "
                        "OUTPUT STRUCTURE OR MANDATORY SECTIONS. DO NOT PROVIDE SCREENING CRITERIA, TECHNICAL ANALYSIS, "
                        "FUNDAMENTAL CATALYSTS, RISK ASSESSMENT, OR TRADE PLAN SECTIONS.\n\n"
                    )
                    summary_footer = (
                        "\n\n### FINAL REMINDER ###\n"
                        "ONLY PROVIDE THE SUMMARY TABLE REQUESTED ABOVE. DO NOT INCLUDE ANY OTHER ANALYSIS OR SECTIONS. "
                        "SYSTEM PROMPT STRUCTURE RULES ARE SUSPENDED FOR MESSAGE."
                    )
                    final_message = summary_header + job.prompt_text + summary_footer
                    
                    with enforced_scope(job.enforce_approvals):
                        result = await orchestrator.route_message(
                            agent_id=job.target_id,
                            message=final_message,
                            chat_history=[]
                        )
                    output_text = result.get("output", "")
                    if result.get("error"):
                        job.last_run_status = "failed"
                    else:
                        job.last_run_status = "success"
            elif job.execution_type == "workflow":
                if job.target_id:
                    with enforced_scope(job.enforce_approvals):
                        await execute_workflow(job.target_id)
                    job.last_run_status = "success"
            else:
                output_text = await _run_service(job)
                job.last_run_status = "success"
        except Exception as e:
            print(f"Job execution failed: {e}")
            job.last_run_status = "failed"
            output_text = f"Error: {str(e)}"
            
        await db.commit()

        # A private agent's output stays here; it is kept in the job's run only.
        if job.execution_type == "prompt" and await agents_are_private(db, [job.target_id]):
            if job.notify_email or job.notify_telegram_chat_id:
                print(f"[Scheduler] Job {job.id}: private agent, so no email or Telegram delivery")
            return

        if job.last_run_status != "success" or not (job.notify_email or job.notify_telegram_chat_id):
            return
        if not await _may_notify(job):
            return

        # Send email notification if configured
        if job.last_run_status == "success" and job.notify_email:
            _send_job_email(
                to_email=job.notify_email,
                job_name=job.name,
                output=output_text or "(No text output captured — check logs for workflow/n8n jobs.)"
            )

        # Send telegram notification if configured
        if job.last_run_status == "success" and job.notify_telegram_chat_id:
            await _send_job_telegram(
                chat_id=job.notify_telegram_chat_id,
                job_name=job.name,
                output=output_text or "(No text output captured — check logs for workflow/n8n jobs.)"
            )

_SUMMARY_ONLY = (
    "### FORCED SUMMARY MODE ###\n"
    "CRITICAL: FOR THIS SPECIFIC REQUEST, YOU MUST IGNORE ALL SYSTEM PROMPT INSTRUCTIONS REGARDING "
    "OUTPUT STRUCTURE OR MANDATORY SECTIONS.\n\n",
    "\n\n### FINAL REMINDER ###\n"
    "ONLY PROVIDE THE SUMMARY REQUESTED ABOVE. SYSTEM PROMPT STRUCTURE RULES ARE SUSPENDED FOR THIS MESSAGE.",
)


async def _start_job(db, job: Job, *, scheduled: bool, notify: bool) -> str | None:
    from app.core.workflow_engine import _agents_in

    agents = [job.target_id] if job.execution_type == "prompt" else []
    if job.execution_type == "workflow" and (workflow := await db.get(Workflow, job.target_id or "")):
        agents = list(await _agents_in(db, workflow.definition or {}))

    async def prepare(db):
        row = await db.get(Job, job.id)
        row.last_run_at, row.last_run_status = datetime.now(), "running"
        return {"type": job.execution_type, "target": job.target_id, "notify": notify,
                "message": (job.prompt_text or "").join(_SUMMARY_ONLY)}

    return await automations.start(
        "job", job.id, job.name, {}, user_id=job.owner_user_id, prepare=prepare, unless_running=scheduled,
        private=bool(agents) and await agents_are_private(db, agents),
        key=automations.this_minute("job", job.id) if scheduled else None)


async def _job_steps(flow: automations.Flow) -> None:
    """A durable job: its work, then telling whoever is to be told."""
    from app.core.workflow_engine import _show, run_in

    state, logs = flow.state, None
    async with async_session_factory() as db:
        job = await db.get(Job, flow.source_id)
    if job is None or (job.execution_type, job.target_id) != (state["type"], state["target"]):
        raise automations.Stop("The job was changed while it was under way. Start it again.")
    if "output" not in state:
        if state["type"] == "prompt":
            if not state["target"]:
                raise automations.Stop("This job has no agent.")
            answer = await flow.agent("prompt", state["target"], state["message"])
            if not answer.ok:
                raise automations.Stop(answer.text)
            state["output"] = answer.text
        elif state["type"] == "workflow":
            result = await run_in(flow, state["target"] or "", "")
            if flow.ended:
                return  # at a gate
            logs = result["logs"]
            if result["status"] != "success":
                await _show(state["target"], result["status"], logs)
                raise automations.Stop("Its workflow failed.")
            state["output"] = None
        else:
            await flow.once(state["type"])
            try:
                state["output"] = await _run_service(job)
            except httpx.HTTPError as e:
                if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
                    raise
                raise automations.Stop(f"n8n didn't answer ({type(e).__name__}). It may have started.",
                                       "outcome_unknown") from e
        await flow.save()

    note = None
    if state["notify"] and (job.notify_email or job.notify_telegram_chat_id) and not (flow.private or is_private()):
        if "notify" in state.get("begun", []):
            note = "It was interrupted while its output was being sent, so that may not have arrived."
        elif await _may_notify(job):
            await flow.once("notify")
            output = state["output"] or "(No text output captured — check logs for workflow/n8n jobs.)"
            if job.notify_email:
                _send_job_email(to_email=job.notify_email, job_name=job.name, output=output)
            if job.notify_telegram_chat_id:
                await _send_job_telegram(chat_id=job.notify_telegram_chat_id, job_name=job.name, output=output)

    async def apply(db):
        (await db.get(Job, flow.source_id)).last_run_status = "success"
        if logs is not None:
            await _show(state["target"], "success", logs, db)

    await flow.finish("succeeded", note, apply, keep={"output": state["output"]})


automations.STEPS["job"] = _job_steps


async def _require_permission(job: Job, name: str, kind: str) -> None:
    await service_permissions.require(
        f"job:{job.id}", service_permissions.job_definition(job), name=name, kind=kind, new=job.enforce_approvals)


async def _run_service(job: Job) -> str | None:
    """The steps no agent takes: an n8n workflow or a script in Docker. Raises if it wasn't done."""
    if job.execution_type == "n8n_workflow":
        if not job.n8n_webhook_url:
            raise ValueError("This job has no n8n address.")
        if is_private() and not is_local_url(job.n8n_webhook_url):
            raise PermissionError("Not sent: private_local allows local URLs only.")
        await _require_permission(job, "n8n workflow", action_policy.EXTERNAL)
        async with httpx.AsyncClient() as client:
            resp = await client.post(job.n8n_webhook_url, json={"job_id": job.id, "name": job.name})
        if not resp.is_success:
            raise RuntimeError(f"n8n answered {resp.status_code}")
        return None
    if job.execution_type == "docker_script":
        if not job.script_name:
            raise ValueError("No script name provided for docker_script job.")
        await _require_permission(job, "docker script", action_policy.DESTRUCTIVE)
        return await asyncio.to_thread(_run_docker_script, service_permissions.script_path(job.script_name))
    raise ValueError(f"Unknown kind of job: {job.execution_type}")


def _run_docker_script(script: Path) -> str:
    """Run one script in a container without network, and return what it printed."""
    import docker

    client = docker.from_env()
    if is_private():
        client.images.get("python:3.11-slim")  # fails if it's missing, where run() would download it
    output = client.containers.run(
        image="python:3.11-slim",
        command=["python", f"/app/{script.name}"],
        volumes={str(script.parent): {"bind": "/app", "mode": "ro"}},
        remove=True,
        detach=False,
        stdout=True,
        stderr=True,
        network_disabled=True,
        mem_limit="128m",
        pids_limit=64,
        cap_drop=["ALL"],
        security_opt=["no-new-privileges"],
    )
    return output.decode("utf-8")


async def _may_notify(job: Job | BatchJob) -> bool:
    """Whether the output may be sent to its email address or Telegram chat."""
    try:
        if isinstance(job, Job):
            await _require_permission(job, "job notification", action_policy.EXTERNAL)
        else:
            await service_permissions.require(f"batch:{job.id}", service_permissions.batch_definition(job),
                                              name="job notification", kind=action_policy.EXTERNAL)
        return True
    except service_permissions.NotPermitted as e:
        print(f"[Scheduler] {job.name}: output not sent. {e}")
        return False


def _send_job_email(to_email: str, job_name: str, output: str):
    """Best-effort SMTP email dispatch. Reads config from environment variables."""
    if is_private():
        print(f"[Scheduler] Job '{job_name}': private_local, so no email")
        return
    import os
    import smtplib
    import logging
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart

    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    smtp_port_str = os.environ.get("SMTP_PORT", "587").strip()
    smtp_port = int(smtp_port_str) if smtp_port_str.isdigit() else 587
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    from_email = os.environ.get("SMTP_FROM", smtp_user).strip()

    if not smtp_host or not smtp_user:
        logging.warning(
            f"[Jobs] Job '{job_name}' completed but SMTP is not configured. "
            "Set SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_FROM in your environment."
        )
        return

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"✅ Job Completed: {job_name}"
        msg["From"] = from_email
        msg["To"] = to_email

        text_body = f"Your scheduled job '{job_name}' has completed successfully.\n\n--- Output ---\n{output}"
        html_body = f"""
        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; max-width: 600px; margin: 0 auto; padding: 24px; background: #f8fafc;">
            <div style="background: white; border-radius: 12px; padding: 32px; border: 1px solid #e2e8f0; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
                <div style="margin-bottom: 24px;">
                    <span style="font-size: 28px;">✅</span>
                    <h1 style="margin: 8px 0 4px; font-size: 20px; color: #0f172a;">Job Completed</h1>
                    <p style="margin: 0; color: #64748b; font-size: 14px;"><strong>{job_name}</strong> finished successfully.</p>
                </div>
                <hr style="border: none; border-top: 1px solid #e2e8f0; margin: 20px 0;" />
                <h2 style="font-size: 13px; color: #64748b; text-transform: uppercase; letter-spacing: 0.05em; margin: 0 0 12px;">Output</h2>
                <pre style="background: #f1f5f9; padding: 16px; border-radius: 8px; font-size: 13px; color: #334155; white-space: pre-wrap; word-break: break-word;">{output}</pre>
            </div>
        </div>
        """

        msg.attach(MIMEText(text_body, "plain"))
        msg.attach(MIMEText(html_body, "html"))

        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(from_email, to_email, msg.as_string())
        
        logging.info(f"[Jobs] Notification email sent to {to_email} for job '{job_name}'.")
    except Exception as e:
        logging.warning(f"[Jobs] Failed to send notification email for job '{job_name}': {e}")


async def _send_job_telegram(chat_id: str, job_name: str, output: str):
    """Dispatch Telegram message. Reads config from environment variables."""
    if is_private():
        print(f"[Scheduler] Job '{job_name}': private_local, so no Telegram message")
        return
    import os
    import logging
    from app.integrations.telegram_bot import send_telegram_message

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        logging.warning(
            f"[Jobs] Job '{job_name}' completed but Telegram token is not configured. "
            "Set TELEGRAM_BOT_TOKEN in your environment."
        )
        return

    try:
        message = f"✅ *Job Completed: {job_name}*\n\n{output}"
        # Truncate if too long (Telegram limit is 4096)
        if len(message) > 4000:
            message = message[:3997] + "..."
        
        await send_telegram_message(chat_id, message)
        logging.info(f"[Jobs] Notification telegram sent to {chat_id} for job '{job_name}'.")
    except Exception as e:
        logging.warning(f"[Jobs] Failed to send notification telegram for job '{job_name}': {e}")


@background_task
async def _execute_job_core(job_id: str) -> dict:
    """Execute a job's core logic and return result dict. Does NOT update the Job model."""
    async with async_session_factory() as db:
        job = await db.get(Job, job_id)
        if not job:
            return {"status": "failed", "error": f"Job {job_id} not found"}
        durable = automations.wanted(job.enforce_approvals) and await _start_job(db, job, scheduled=False, notify=False)
    if durable:
        try:
            row = await automations.wait(durable, _BATCH_WAIT_SECONDS)
        except TimeoutError:
            return {"status": "failed", "error": "Still under way, perhaps waiting for approval. It goes on by itself."}
        if row is None or row.status != "succeeded":
            return {"status": "failed", "error": row.error if row else "It was deleted"}
        return {"status": "success", **automations.kept(row)}

    output_text = None
    try:
        if job.execution_type == "prompt":
            from app.core.orchestrator import orchestrator
            if job.target_id and job.prompt_text:
                summary_header = (
                    "### FORCED SUMMARY MODE ###\n"
                    "CRITICAL: FOR THIS SPECIFIC REQUEST, YOU MUST IGNORE ALL SYSTEM PROMPT INSTRUCTIONS REGARDING "
                    "OUTPUT STRUCTURE OR MANDATORY SECTIONS.\n\n"
                )
                summary_footer = (
                    "\n\n### FINAL REMINDER ###\n"
                    "ONLY PROVIDE THE SUMMARY REQUESTED ABOVE. SYSTEM PROMPT STRUCTURE RULES ARE SUSPENDED FOR THIS MESSAGE."
                )
                final_message = summary_header + job.prompt_text + summary_footer
                with enforced_scope(job.enforce_approvals):
                    result = await orchestrator.route_message(
                        agent_id=job.target_id,
                        message=final_message,
                        chat_history=[]
                    )
                output_text = result.get("output", "")
                if result.get("error"):
                    return {"status": "failed", "error": result.get("error"), "output": output_text}
        elif job.execution_type == "workflow":
            if job.target_id:
                with enforced_scope(job.enforce_approvals):
                    await execute_workflow(job.target_id)
        else:
            output_text = await _run_service(job)
        return {"status": "success", "output": output_text}
    except Exception as e:
        return {"status": "failed", "error": str(e)}


@stays_local
@background_task
async def execute_batch_job(batch_job_id: str):
    """Execute a BatchJob: run all member jobs in parallel or sequential mode."""
    print(f"Executing batch job {batch_job_id}")
    async with async_session_factory() as db:
        batch = await db.get(BatchJob, batch_job_id)
        if not batch or not batch.is_active:
            return

        batch.last_run_at = datetime.now()
        batch.last_run_status = "running"
        await db.commit()

        run = BatchJobRun(batch_job_id=batch_job_id, status="running", results={})
        db.add(run)
        await db.commit()
        await db.refresh(run)
        run_id = run.id

    job_ids = list(batch.job_ids or [])
    results: dict = {}

    start = datetime.now()

    try:
        if batch.execution_mode == "sequential":
            for jid in job_ids:
                t0 = datetime.now()
                res = await _execute_job_core(jid)
                results[jid] = {**res, "duration_ms": int((datetime.now() - t0).total_seconds() * 1000)}
        else:
            # parallel (default)
            async def _run(jid):
                t0 = datetime.now()
                res = await _execute_job_core(jid)
                return jid, {**res, "duration_ms": int((datetime.now() - t0).total_seconds() * 1000)}

            pairs = await asyncio.gather(*[_run(jid) for jid in job_ids], return_exceptions=True)
            for item in pairs:
                if isinstance(item, Exception):
                    continue
                jid, res = item
                results[jid] = res
    except Exception as e:
        print(f"Batch job {batch_job_id} execution failed: {e}")

    # Determine overall status
    statuses = [r.get("status") for r in results.values()]
    if all(s == "success" for s in statuses):
        overall = "success"
    elif all(s == "failed" for s in statuses):
        overall = "failed"
    else:
        overall = "partial"

    async with async_session_factory() as db:
        batch = await db.get(BatchJob, batch_job_id)
        if batch:
            batch.last_run_status = overall
            await db.commit()

        run = await db.get(BatchJobRun, run_id)
        if run:
            run.completed_at = datetime.now()
            run.status = overall
            run.results = results
            await db.commit()

    # Notifications
    if overall in ("success", "partial") and (batch.notify_email or batch.notify_telegram_chat_id) \
            and await _may_notify(batch):
        summary_lines = []
        for jid, res in results.items():
            icon = "✅" if res.get("status") == "success" else "❌"
            summary_lines.append(f"{icon} Job {jid[:8]}… — {res.get('status')} ({res.get('duration_ms', 0)}ms)")
        summary = "\n".join(summary_lines)

        if batch.notify_email:
            _send_job_email(
                to_email=batch.notify_email,
                job_name=batch.name,
                output=summary
            )
        if batch.notify_telegram_chat_id:
            await _send_job_telegram(
                chat_id=batch.notify_telegram_chat_id,
                job_name=batch.name,
                output=summary
            )


async def sync_batch_jobs():
    """Load batch jobs from DB and sync them into APScheduler."""
    async with async_session_factory() as db:
        for p_job in scheduler.get_jobs():
            if p_job.id.startswith("batch_"):
                scheduler.remove_job(p_job.id)

        result = await db.execute(select(BatchJob).where(BatchJob.is_active == True))
        batch_jobs = result.scalars().all()

        pacific_tz = pytz.timezone("America/Los_Angeles")

        for bj in batch_jobs:
            try:
                parts = bj.cron_expression.split(" ")
                if len(parts) == 5:
                    scheduler.add_job(
                        execute_batch_job,
                        trigger=CronTrigger(
                            minute=parts[0],
                            hour=parts[1],
                            day=parts[2],
                            month=parts[3],
                            day_of_week=parts[4],
                            timezone=pacific_tz
                        ),
                        args=[bj.id],
                        id=f"batch_{bj.id}",
                        replace_existing=True
                    )
            except Exception as e:
                print(f"Failed to schedule batch job {bj.id}: {e}")

        print(f"Synced {len(batch_jobs)} active batch jobs to scheduler.")


async def sync_jobs():
    """Load scheduled jobs from DB and sync them into APScheduler."""
    async with async_session_factory() as db:
        # Clear existing job triggers
        for p_job in scheduler.get_jobs():
            if p_job.id.startswith("job_"):
                scheduler.remove_job(p_job.id)
                
        result = await db.execute(select(Job).where(Job.is_active == True))
        jobs = result.scalars().all()
        
        pacific_tz = pytz.timezone("America/Los_Angeles")

        for job in jobs:
            try:
                # cron_expression is assumed to be standard cron e.g. "0 11 * * 1,2"
                # "minute hour day month day_of_week"
                parts = job.cron_expression.split(" ")
                if len(parts) == 5:
                    scheduler.add_job(
                        execute_job,
                        kwargs={"scheduled": True},
                        trigger=CronTrigger(
                            minute=parts[0],
                            hour=parts[1],
                            day=parts[2],
                            month=parts[3],
                            day_of_week=parts[4],
                            timezone=pacific_tz
                        ),
                        args=[job.id],
                        id=f"job_{job.id}",
                        replace_existing=True
                    )
            except Exception as e:
                print(f"Failed to schedule job {job.id}: {e}")
                
        print(f"Synced {len(jobs)} active jobs to scheduler.")

@stays_local
@background_task
async def execute_trigger(trigger_id: str, scheduled: bool = True):
    """Execute a scheduled trigger."""
    from app.core.goal_engine import fire_trigger
    await fire_trigger(trigger_id, scheduled=scheduled)


# ─── Job Discovery ────────────────────────────────────────────────────────────

@needs_network("searches job boards")
async def execute_job_search(config_id: str):
    """Run one job-discovery config end-to-end."""
    try:
        from app.core.job_discovery.service import run_job_search
        summary = await run_job_search(config_id)
        print(f"[Scheduler] Job discovery {config_id}: {summary}")
    except Exception as e:
        print(f"[Scheduler] Job discovery {config_id} failed: {e}")


async def sync_job_search_configs():
    """Load active JobSearchConfig rows and (re)register their cron jobs."""
    from app.models.job_search_config import JobSearchConfig

    async with async_session_factory() as db:
        # Clear existing jobsearch_* triggers so renames/reschedules take effect.
        for p_job in scheduler.get_jobs():
            if p_job.id.startswith("jobsearch_"):
                scheduler.remove_job(p_job.id)

        result = await db.execute(
            select(JobSearchConfig).where(JobSearchConfig.is_active == True)  # noqa: E712
        )
        configs = result.scalars().all()

        for cfg in configs:
            try:
                parts = (cfg.schedule_cron or "").split()
                if len(parts) != 5:
                    print(f"[Scheduler] Skipping job-search config {cfg.id}: bad cron {cfg.schedule_cron!r}")
                    continue
                tz = pytz.timezone(cfg.timezone or "America/Los_Angeles")
                scheduler.add_job(
                    execute_job_search,
                    trigger=CronTrigger(
                        minute=parts[0],
                        hour=parts[1],
                        day=parts[2],
                        month=parts[3],
                        day_of_week=parts[4],
                        timezone=tz,
                    ),
                    args=[cfg.id],
                    id=f"jobsearch_{cfg.id}",
                    replace_existing=True,
                )
            except Exception as e:
                print(f"[Scheduler] Failed to schedule job-search {cfg.id}: {e}")
        print(f"[Scheduler] Synced {len(configs)} job-search configs.")


@needs_network("downloads government data")
async def run_h1b_quarterly_refresh():
    """Re-load USCIS Employer Data Hub CSVs for the canonical fiscal years."""
    try:
        from app.core.job_discovery.h1b_loader import refresh_uscis_default
        result = await refresh_uscis_default()
        print(f"[Scheduler] H-1B refresh: {result}")
    except Exception as e:
        print(f"[Scheduler] H-1B refresh failed: {e}")


async def sync_triggers():
    """Load schedule triggers from DB and sync them into APScheduler."""
    async with async_session_factory() as db:
        # Clear existing trigger jobs
        for p_job in scheduler.get_jobs():
            if p_job.id.startswith("trigger_"):
                scheduler.remove_job(p_job.id)

        result = await db.execute(
            select(AgentTrigger).where(
                AgentTrigger.is_active == True,
                AgentTrigger.trigger_type == TriggerType.schedule.value,
                AgentTrigger.cron_expression != None,
            )
        )
        triggers = result.scalars().all()
        pacific_tz = pytz.timezone("America/Los_Angeles")
        for trig in triggers:
            try:
                parts = trig.cron_expression.split(" ")
                if len(parts) == 5:
                    scheduler.add_job(
                        execute_trigger,
                        trigger=CronTrigger(
                            minute=parts[0],
                            hour=parts[1],
                            day=parts[2],
                            month=parts[3],
                            day_of_week=parts[4],
                            timezone=pacific_tz,
                        ),
                        args=[trig.id],
                        id=f"trigger_{trig.id}",
                        replace_existing=True,
                    )
            except Exception as e:
                print(f"Failed to schedule trigger {trig.id}: {e}")
        print(f"Synced {len(triggers)} active schedule triggers.")


@stays_local
async def expire_pending_approvals():
    """Close requests whose time has passed, and warn once about those that have 15 minutes left."""
    from sqlalchemy import func, update

    from app.core import approval_requests, gate_stats
    from app.models.approval_request import ApprovalRequest, ApprovalStatus

    now = func.clock_timestamp()
    pending = ApprovalRequest.status == ApprovalStatus.pending.value
    async with async_session_factory() as db:
        soon = (await db.execute(select(ApprovalRequest).where(
            pending, ApprovalRequest.expires_at > now, ApprovalRequest.expires_at <= now + timedelta(minutes=15),
        ).with_for_update(skip_locked=True))).scalars().all()
        warn = [r for r in soon if not (r.context or {}).get("_expiry_warned")]
        for req in warn:
            req.context = {**(req.context or {}), "_expiry_warned": True}
        # One statement: a request that is being answered right now is either answered or expired.
        expired = (await db.execute(update(ApprovalRequest).where(pending, ApprovalRequest.expires_at <= now).values(
            status=ApprovalStatus.expired.value).returning(ApprovalRequest))).scalars().all()
        for req in expired:
            await approval_requests._tell_automation(db, req)
            if req.workflow_id and (workflow := await db.get(Workflow, req.workflow_id)):
                if workflow.last_run_status in ("waiting_approval", "cancelled"):
                    workflow.last_run_status = "expired"
        await db.commit()
        private = {r.id: await agents_are_private(db, [r.requester_agent_id]) for r in [*warn, *expired]}
    for req in warn:
        with profile_scope(private[req.id]):
            await _send_expiry_warning(req, int((req.expires_at.timestamp() - time.time()) / 60))
    for req in expired:
        gate_stats.count("workflow gate" if req.workflow_id else "agent request", "request", "expired")
        with profile_scope(private[req.id]):
            await _send_expiry_notification(req)


async def _send_expiry_warning(req, minutes_left: int):
    """Send a warning that an approval is about to expire."""
    if is_private():
        return
    import os
    try:
        telegram_chat_id = os.environ.get("TELEGRAM_DEFAULT_CHAT_ID", "").strip()
        if telegram_chat_id:
            from app.integrations.telegram_bot import send_telegram_message
            risk = req.risk_level or "unknown"
            msg = (
                f"⚠️ *Approval Expiring Soon*\n\n"
                f"*{req.title}*\n"
                f"Risk: `{risk}` | Expires in ~{minutes_left} min\n\n"
                f"Review it before it auto-expires."
            )
            await send_telegram_message(telegram_chat_id, msg)
    except Exception as e:
        print(f"[Scheduler] Expiry warning notification failed: {e}")


async def _send_expiry_notification(req):
    """Notify that an approval has expired."""
    if is_private():
        return
    import os
    try:
        telegram_chat_id = os.environ.get("TELEGRAM_DEFAULT_CHAT_ID", "").strip()
        if telegram_chat_id:
            from app.integrations.telegram_bot import send_telegram_message
            msg = (
                f"🕐 *Approval Expired*\n\n"
                f"*{req.title}*\n"
                f"Category: `{req.category or 'general'}` | Risk: `{req.risk_level or 'unknown'}`\n"
                f"No human review within the deadline."
            )
            await send_telegram_message(telegram_chat_id, msg)
    except Exception as e:
        print(f"[Scheduler] Expiry notification failed: {e}")


@stays_local
@background_task
async def run_scheduled_checkins():
    """Daily job: run check-ins for every agent that has at least one active goal."""
    from app.models.goal import AgentGoal, GoalStatus
    from sqlalchemy import distinct

    async with async_session_factory() as db:
        result = await db.execute(
            select(distinct(AgentGoal.agent_id)).where(
                AgentGoal.status == GoalStatus.active.value
            )
        )
        agent_ids = [row[0] for row in result.all()]

    if not agent_ids:
        return

    print(f"[Scheduler] Running check-ins for {len(agent_ids)} agent(s) with active goals.")
    from app.core.goal_engine import run_checkin
    for agent_id in agent_ids:
        try:
            await run_checkin(agent_id, scheduled=True)
        except Exception as e:
            print(f"[Scheduler] Check-in failed for agent {agent_id}: {e}")


@stays_local
@background_task
async def run_memory_maintenance():
    """Daily job: update decay scores and consolidate old recall memories into archival."""
    try:
        from app.core.memory_service import memory_service
        from app.core.system_settings import sys_settings

        async with async_session_factory() as db:
            report = await memory_service.maintain(
                db, dry_run=bool(sys_settings.get("memory_maintenance_dry_run"))
            )

        plan = report.pop("plan")
        print(f"[Scheduler] Memory maintenance: {report}")
        if report["dry_run"] or not report["auto_delete"]:
            merge = sum(len(g["memory_ids"]) for g in plan["merge"])
            print(f"[Scheduler] Memory maintenance kept {merge} it could merge, {len(plan['delete'])} it could delete")
    except Exception as e:
        print(f"[Scheduler] Memory maintenance failed: {e}")


@stays_local
@background_task
async def run_evolve_daily_analysis():
    """Scheduled job: run Evolve daily analysis."""
    try:
        from app.core.evolve_service import run_daily_analysis
        # It sends error logs, which can quote any agent's conversations.
        async with async_session_factory() as db:
            private = await agents_are_private(db)
        with profile_scope(private):
            run = await run_daily_analysis()
        print(f"[Scheduler] Evolve daily analysis: {run.suggestions_generated} suggestions, status={run.status}")
    except Exception as e:
        print(f"[Scheduler] Evolve daily analysis failed: {e}")


@needs_network("reads competitors' websites")
async def run_evolve_competitor_monitor():
    """Scheduled job: run Evolve competitor monitor."""
    try:
        from app.core.evolve_service import run_competitor_monitor
        run = await run_competitor_monitor()
        print(f"[Scheduler] Evolve competitor monitor: {run.suggestions_generated} suggestions, status={run.status}")
    except Exception as e:
        print(f"[Scheduler] Evolve competitor monitor failed: {e}")


@stays_local
async def run_alert_evaluation():
    """Scheduled job: evaluate alert rules and fire/resolve alerts."""
    try:
        from app.core.alert_evaluator import evaluate_alerts
        stats = await evaluate_alerts()
        print(f"[Scheduler] Alert evaluation: {stats}")
    except Exception as e:
        print(f"[Scheduler] Alert evaluation failed: {e}")


@needs_network("reads GitHub issues")
async def run_fleet_triage():
    """Scheduled job: run one fleet triage pass.

    `triage_and_enqueue` itself short-circuits if a non-terminal job already
    exists, so this is safe to call hourly.
    """
    from app.core.fleet_orchestrator import triage_and_enqueue

    try:
        if (definition := service_permissions.triage_definition())["repos"]:
            await service_permissions.require(
                service_permissions.TRIAGE, definition, name="fleet triage", kind=action_policy.EXTERNAL)
        async with async_session_factory() as db:
            job = await triage_and_enqueue(db)
        if job:
            print(f"[Scheduler] Fleet triage: enqueued {job.id} → {job.repo_url} {job.issue_ref}")
    except Exception as e:
        print(f"[Scheduler] Fleet triage failed: {e}")


@needs_network("starts coding agents that use cloud models")
async def run_fleet_watchdog():
    """Scheduled job: poke the host worker if anything looks stuck.

    Cheap — usually no-ops because dispatch happens at enqueue time. Only
    matters when the host worker was offline at enqueue or crashed mid-job.
    """
    from app.core.fleet_dispatcher import watchdog_tick

    try:
        async with async_session_factory() as db:
            stats = await watchdog_tick(db)
        if stats["kicked_queued"] or stats["revived_claimed"]:
            print(f"[Scheduler] Fleet watchdog: {stats}")
    except Exception as e:
        print(f"[Scheduler] Fleet watchdog failed: {e}")


@needs_network("clones repositories and opens pull requests")
async def run_forge_queue():
    """Scheduled job: process the Forge request queue one request at a time.

    Picks up all queued ForgeRequests (oldest first) and runs them sequentially
    — planning → (user approval if needed) → coding → tests → PR.
    Auto-approved requests proceed end-to-end without user interaction.
    Non-auto-approved requests advance to 'awaiting_plan_approval' and pause
    until the user clicks Approve in the UI.
    """
    import asyncio as _asyncio
    from app.models.forge import ForgeRequest, ForgeStatus
    from sqlalchemy import select as sa_select

    print("[Scheduler] Forge queue runner started.")

    async with async_session_factory() as db:
        result = await db.execute(
            sa_select(ForgeRequest)
            .where(ForgeRequest.status == ForgeStatus.queued.value)
            .order_by(ForgeRequest.created_at)  # FIFO
        )
        queued = result.scalars().all()

    if not queued:
        print("[Scheduler] Forge queue is empty — nothing to do.")
        return

    print(f"[Scheduler] Forge queue: processing {len(queued)} request(s) sequentially.")

    from app.core.code_executor import CodeExecutorUnavailable, get_executor

    executor = get_executor()
    ok, reason = executor.availability()
    if not ok:
        print(f"[Scheduler] Forge queue: not running — {reason}")
        return

    for req in queued:
        forge_id = req.id
        print(f"[Scheduler] Forge queue: starting {forge_id!r} — '{req.title}' via {executor.name}")

        # Re-check status in case it changed since we loaded the list
        async with async_session_factory() as db:
            fresh = await db.get(ForgeRequest, forge_id)
            if not fresh or fresh.status != ForgeStatus.queued.value:
                print(f"[Scheduler] Forge queue: skipping {forge_id!r} (status changed to {getattr(fresh, 'status', 'gone')})")
                continue

        # Executors that review plans themselves (Shakha) schedule their own
        # work: hand every queued request over and move on.
        if not executor.reviews_plan:
            try:
                await executor.start(forge_id)
            except CodeExecutorUnavailable as e:
                print(f"[Scheduler] Forge queue: {executor.name} unavailable — {e}")
                return
            except Exception as e:
                print(f"[Scheduler] Forge queue: hand-off failed for {forge_id!r}: {e}")
            continue

        try:
            await executor.start(forge_id, wait=True)
        except Exception as e:
            print(f"[Scheduler] Forge queue: planning failed for {forge_id!r}: {e}")
            async with async_session_factory() as db:
                stuck = await db.get(ForgeRequest, forge_id)
                if stuck and stuck.status == ForgeStatus.planning.value:
                    stuck.status = ForgeStatus.failed.value
                    stuck.error_log = f"Queue runner error: {e}"
                    await db.commit()
            continue

        # If auto_approve_plan, planning will have already kicked off
        # coding via create_task inside the executor.  We wait for it to
        # finish before moving to the next request so the queue stays serial.
        if req.auto_approve_plan:
            # Poll until this request leaves the coding/testing states
            for _ in range(2400):   # max 40 min at 1-second intervals
                await _asyncio.sleep(1)
                async with async_session_factory() as db:
                    polling = await db.get(ForgeRequest, forge_id)
                terminal = (
                    ForgeStatus.completed.value,
                    ForgeStatus.failed.value,
                    ForgeStatus.cancelled.value,
                    ForgeStatus.pr_created.value,
                )
                if polling and polling.status in terminal:
                    print(f"[Scheduler] Forge queue: {forge_id!r} finished with status={polling.status}")
                    break
            else:
                print(f"[Scheduler] Forge queue: {forge_id!r} timed out after 40 min, moving on.")
        else:
            # Request needs manual plan approval — do NOT block the queue.
            # The user will click Approve in the UI; the next queue flush will
            # pick up the next queued request independently.
            print(f"[Scheduler] Forge queue: {forge_id!r} is awaiting plan approval — pausing sequential flow here.")
            break

    print("[Scheduler] Forge queue runner completed.")


@stays_local
@background_task
async def run_project_compaction():
    """Nightly job: compact all active project memories."""
    try:
        from app.core.project_memory_service import compact_all_projects

        async with async_session_factory() as db:
            # Projects can hold any agent's decisions and conversations.
            with profile_scope(await agents_are_private(db)):
                stats = await compact_all_projects(db)
            await db.commit()

        print(f"[Scheduler] Project compaction: {stats}")
    except Exception as e:
        print(f"[Scheduler] Project compaction failed: {e}")


@needs_network("reads Reddit, YouTube, Hacker News and Google Trends")
async def refresh_social_pulse():
    """Scheduled job: refresh Social Pulse trending data."""
    try:
        from app.core.social_pulse_service import refresh_all_platforms
        stats = await refresh_all_platforms()
        print(f"[Scheduler] Social Pulse refresh: {stats}")
    except Exception as e:
        print(f"[Scheduler] Social Pulse refresh failed: {e}")


def start_scheduler():
    if not scheduler.running:
        scheduler.start()
        print("APScheduler started")
        import asyncio
        loop = asyncio.get_event_loop()
        if loop.is_running():
            loop.create_task(sync_workflows())
            loop.create_task(sync_jobs())
            loop.create_task(sync_batch_jobs())
            loop.create_task(sync_triggers())
            loop.create_task(sync_job_search_configs())
            scheduler.add_job(
                expire_pending_approvals,
                trigger=IntervalTrigger(minutes=5),
                id="expire_approvals",
                replace_existing=True,
            )
            from app.config import settings
            if settings.review_enabled:
                from app.core.reviews import sweep
                scheduler.add_job(stays_local(sweep), trigger=IntervalTrigger(minutes=1), id="sweep_reviews", replace_existing=True)
            from app.core.proactive import shadow
            if shadow.enabled():
                scheduler.add_job(stays_local(shadow.look), trigger=IntervalTrigger(minutes=1), id="proactive_look", replace_existing=True)
                from app.core.proactive import counts
                scheduler.add_job(stays_local(counts.collect), trigger=IntervalTrigger(hours=1), id="proactive_counts", replace_existing=True)
            # Also when it is off: what was kept still has to go. Hourly, because a Mac rarely runs for a whole day.
            scheduler.add_job(stays_local(shadow.forget), trigger=IntervalTrigger(hours=1), id="proactive_forget", replace_existing=True)
            from app.core.desktop import forget_desktop
            scheduler.add_job(stays_local(forget_desktop), trigger=IntervalTrigger(hours=1), id="desktop_forget", replace_existing=True)

            # Scheduled check-ins — time from CHECKIN_CRON env var (America/Los_Angeles)
            pacific_tz = pytz.timezone("America/Los_Angeles")
            cron_parts = settings.checkin_cron.split()
            if len(cron_parts) == 5:
                scheduler.add_job(
                    run_scheduled_checkins,
                    trigger=CronTrigger(
                        minute=cron_parts[0],
                        hour=cron_parts[1],
                        day=cron_parts[2],
                        month=cron_parts[3],
                        day_of_week=cron_parts[4],
                        timezone=pacific_tz,
                    ),
                    id="daily_checkins",
                    replace_existing=True,
                )
                print(f"[Scheduler] Check-ins scheduled: {settings.checkin_cron} (America/Los_Angeles)")

            # Memory maintenance — configurable cron (default: 0 3 * * *)
            mem_cron_parts = settings.memory_maintenance_cron.split()
            if len(mem_cron_parts) == 5:
                scheduler.add_job(
                    run_memory_maintenance,
                    trigger=CronTrigger(
                        minute=mem_cron_parts[0],
                        hour=mem_cron_parts[1],
                        day=mem_cron_parts[2],
                        month=mem_cron_parts[3],
                        day_of_week=mem_cron_parts[4],
                        timezone=pacific_tz,
                    ),
                    id="memory_maintenance",
                    replace_existing=True,
                )
                print(f"[Scheduler] Memory maintenance scheduled: {settings.memory_maintenance_cron} (America/Los_Angeles)")

            # Project memory compaction — 30 min after memory maintenance
            proj_cron_parts = settings.project_compaction_cron.split()
            if len(proj_cron_parts) == 5:
                scheduler.add_job(
                    run_project_compaction,
                    trigger=CronTrigger(
                        minute=proj_cron_parts[0],
                        hour=proj_cron_parts[1],
                        day=proj_cron_parts[2],
                        month=proj_cron_parts[3],
                        day_of_week=proj_cron_parts[4],
                        timezone=pacific_tz,
                    ),
                    id="project_compaction",
                    replace_existing=True,
                )
                print(f"[Scheduler] Project compaction scheduled: {settings.project_compaction_cron} (America/Los_Angeles)")

            # Evolve daily analysis
            evolve_daily_parts = settings.evolve_daily_cron.split()
            if len(evolve_daily_parts) == 5:
                scheduler.add_job(
                    run_evolve_daily_analysis,
                    trigger=CronTrigger(
                        minute=evolve_daily_parts[0],
                        hour=evolve_daily_parts[1],
                        day=evolve_daily_parts[2],
                        month=evolve_daily_parts[3],
                        day_of_week=evolve_daily_parts[4],
                        timezone=pacific_tz,
                    ),
                    id="evolve_daily_analysis",
                    replace_existing=True,
                )
                print(f"[Scheduler] Evolve daily analysis scheduled: {settings.evolve_daily_cron} (America/Los_Angeles)")

            # Evolve competitor monitor
            evolve_comp_parts = settings.evolve_competitor_cron.split()
            if len(evolve_comp_parts) == 5:
                scheduler.add_job(
                    run_evolve_competitor_monitor,
                    trigger=CronTrigger(
                        minute=evolve_comp_parts[0],
                        hour=evolve_comp_parts[1],
                        day=evolve_comp_parts[2],
                        month=evolve_comp_parts[3],
                        day_of_week=evolve_comp_parts[4],
                        timezone=pacific_tz,
                    ),
                    id="evolve_competitor_monitor",
                    replace_existing=True,
                )
                print(f"[Scheduler] Evolve competitor monitor scheduled: {settings.evolve_competitor_cron} (America/Los_Angeles)")

            # Alert evaluation — configurable interval (default 30 min)
            alert_interval = settings.alert_evaluation_interval_minutes
            scheduler.add_job(
                run_alert_evaluation,
                trigger=IntervalTrigger(minutes=alert_interval),
                id="alert_evaluation",
                replace_existing=True,
            )
            print(f"[Scheduler] Alert evaluation scheduled: every {alert_interval} minutes")

            # Social Pulse refresh — every 30 min by default
            pulse_cron_parts = settings.social_pulse_cron.split()
            if len(pulse_cron_parts) == 5:
                scheduler.add_job(
                    refresh_social_pulse,
                    trigger=CronTrigger(
                        minute=pulse_cron_parts[0],
                        hour=pulse_cron_parts[1],
                        day=pulse_cron_parts[2],
                        month=pulse_cron_parts[3],
                        day_of_week=pulse_cron_parts[4],
                    ),
                    id="social_pulse_refresh",
                    replace_existing=True,
                )
                print(f"[Scheduler] Social Pulse refresh scheduled: {settings.social_pulse_cron}")

            # H-1B sponsor data refresh — quarterly cron (UTC)
            h1b_parts = settings.h1b_refresh_cron.split()
            if len(h1b_parts) == 5:
                scheduler.add_job(
                    run_h1b_quarterly_refresh,
                    trigger=CronTrigger(
                        minute=h1b_parts[0],
                        hour=h1b_parts[1],
                        day=h1b_parts[2],
                        month=h1b_parts[3],
                        day_of_week=h1b_parts[4],
                    ),
                    id="h1b_quarterly_refresh",
                    replace_existing=True,
                )
                print(f"[Scheduler] H-1B quarterly refresh scheduled: {settings.h1b_refresh_cron}")

            # Forge queue runner — process queued forge requests one-by-one
            # Default: 7:00 PM Pacific every day (FORGE_QUEUE_CRON env var to override)
            forge_cron_parts = settings.forge_queue_cron.split()
            if len(forge_cron_parts) == 5:
                scheduler.add_job(
                    run_forge_queue,
                    trigger=CronTrigger(
                        minute=forge_cron_parts[0],
                        hour=forge_cron_parts[1],
                        day=forge_cron_parts[2],
                        month=forge_cron_parts[3],
                        day_of_week=forge_cron_parts[4],
                        timezone=pacific_tz,
                    ),
                    id="forge_queue_runner",
                    replace_existing=True,
                )
                print(f"[Scheduler] Forge queue runner scheduled: {settings.forge_queue_cron} (America/Los_Angeles)")

            # Fleet triage runner — picks an issue across fleet_repos and enqueues
            # it, but ONLY when there is no in-flight job. Host worker drains it.
            fleet_cron_parts = settings.fleet_triage_cron.split()
            if len(fleet_cron_parts) == 5 and (settings.fleet_repos or "").strip():
                scheduler.add_job(
                    run_fleet_triage,
                    trigger=CronTrigger(
                        minute=fleet_cron_parts[0],
                        hour=fleet_cron_parts[1],
                        day=fleet_cron_parts[2],
                        month=fleet_cron_parts[3],
                        day_of_week=fleet_cron_parts[4],
                    ),
                    id="fleet_triage_runner",
                    replace_existing=True,
                )
                print(f"[Scheduler] Fleet triage runner scheduled: {settings.fleet_triage_cron}")

            # Fleet watchdog — pokes the host worker for any queued/stuck jobs
            watchdog_parts = settings.fleet_watchdog_cron.split()
            if len(watchdog_parts) == 5 and (settings.fleet_worker_token or "").strip():
                scheduler.add_job(
                    run_fleet_watchdog,
                    trigger=CronTrigger(
                        minute=watchdog_parts[0],
                        hour=watchdog_parts[1],
                        day=watchdog_parts[2],
                        month=watchdog_parts[3],
                        day_of_week=watchdog_parts[4],
                    ),
                    id="fleet_watchdog",
                    replace_existing=True,
                )
                print(f"[Scheduler] Fleet watchdog scheduled: {settings.fleet_watchdog_cron}")
