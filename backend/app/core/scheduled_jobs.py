"""Which scheduled jobs need the internet, and a scheduler that respects it.

Every job says so with ``@needs_network("why")`` or ``@stays_local``. The first kind is
skipped in a private deployment. A job that says nothing is treated as the first kind,
so a new job can't go out because somebody forgot to think about it.

``stays_local`` doesn't loosen anything: an agent's run still has its own profile, and
the network guard still refuses what the job wasn't expected to do.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler

logger = logging.getLogger(__name__)

Job = Callable[..., Awaitable[Any]]

skipped: dict[str, int] = {}  # how often each job was skipped since the start


def stays_local(job: Job) -> Job:
    job.network_reason = None
    return job


def needs_network(reason: str) -> Callable[[Job], Job]:
    """Skip the job, however it is called, while nothing may leave this machine."""

    def decorate(job: Job) -> Job:
        @functools.wraps(job)
        async def run(*args: Any, **kwargs: Any) -> Any:
            from app.core.deployment import jobs_may_go_out

            if await jobs_may_go_out():
                return await job(*args, **kwargs)
            skipped[job.__name__] = skipped.get(job.__name__, 0) + 1
            logger.info("Scheduled job %s skipped: private_local, and it %s", job.__name__, reason)
            return None

        run.network_reason = reason
        return run

    return decorate


class Scheduler(AsyncIOScheduler):
    def add_job(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        if not hasattr(func, "network_reason"):
            logger.warning("Scheduled job %r doesn't say whether it needs the network", func)
            func = needs_network("doesn't say what it contacts")(func)
        return super().add_job(func, *args, **kwargs)
