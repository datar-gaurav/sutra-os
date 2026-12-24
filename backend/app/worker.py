"""Celery worker configuration."""

from celery import Celery
from celery.signals import after_setup_logger, after_setup_task_logger, worker_init, worker_process_init

from app.config import settings

celery_app = Celery(
    "sutra",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
)

# Register task modules so workers see them.
celery_app.autodiscover_tasks(["app.tasks"])

_WAIT_FOR_MIGRATION_SECONDS = 180
_RETRY_SECONDS = 2


@worker_init.connect
def _protect_worker(**_kwargs) -> None:
    """Apply the deployment's network protection before any child process is forked.

    Celery only logs an Exception raised here and goes on, so a failure has to end the process.
    """
    import asyncio
    import time

    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    async def establish() -> None:
        from app.core import deployment
        from app.core.system_settings import sys_settings
        from app.db.session import async_session_factory, engine

        try:
            async with async_session_factory() as db:
                await db.execute(text("SELECT 1 FROM system_config LIMIT 1"))  # load() only logs a missing table
                await sys_settings.load(db)
                await deployment.establish(db)
        finally:
            await engine.dispose()  # its connections belong to this short-lived loop

    waiting_until = time.monotonic() + _WAIT_FOR_MIGRATION_SECONDS
    try:
        while True:
            try:
                asyncio.run(establish())
                return
            except DBAPIError as e:
                # Compose starts the backend, which adds missing tables and columns, at the same time.
                if getattr(e.orig, "sqlstate", None) not in ("42P01", "42703") or time.monotonic() > waiting_until:
                    raise
            print("Waiting for the backend to update the database...", flush=True)
            time.sleep(_RETRY_SECONDS)
    except Exception as e:
        raise SystemExit(f"Refusing to start the worker: {e}") from e


@after_setup_logger.connect
@after_setup_task_logger.connect
def _hide_credentials(logger=None, **_):
    from app.core.logging_config import hide_credentials

    hide_credentials(logger)


@worker_process_init.connect
def _init_worker_tracing(**_kwargs) -> None:
    """Initialize MLflow tracing per worker process.

    Workers fork from the master, so module-level state isn't shared — tracing
    must be (re-)initialized in each child process for auto-memory-extraction
    and other Celery-side LLM work to land in MLflow.
    """
    try:
        from app.core.tracing import init_tracing
        init_tracing()
    except Exception:
        # Tracing init is failure-isolated internally; this catch is belt-and-suspenders.
        pass
