"""Where signals come from. Each source says everything that is the case now; what it leaves out has ended.

So the same thing sent ten times, late or after a restart is still one signal, and nothing that
ended while the Mac slept is brought up afterwards.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.core import reviews
from app.core.redact import redact_text
from app.models.approval_request import ApprovalRequest, ApprovalStatus
from app.models.automation import FINISHED, AutomationRun
from app.models.base import generate_uuid
from app.models.proactive import Signal, SignalSource
from app.models.review import Review

RECENT = timedelta(days=3)  # older failures are no news


class Unpushed(BaseModel):
    """Commits of a repository that no remote has. Only names of repositories and figures."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["unpushed"]
    repo: str = Field(min_length=1, max_length=100, pattern=r"^[\w.-]+$")
    branches: int = Field(ge=1, le=10_000)
    commits: int = Field(ge=1, le=1_000_000)
    oldest_at: AwareDatetime


class GitReport(BaseModel):
    """Version 1. ``items`` is all there is to say: a repository that isn't in it has nothing unpushed."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    items: list[Unpushed] = Field(max_length=100)


class CadenceReport(BaseModel):
    """Counts from Cadence's tasks and brief, and nothing else: no title, no message, no name. Version 1.

    ``brief_age_hours`` is None when Cadence has not written a brief at all.
    """

    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    open_tasks: int = Field(ge=0, le=1_000_000)
    overdue_tasks: int = Field(ge=0, le=1_000_000)
    oldest_overdue_days: int = Field(ge=0, le=36_500)
    due_soon_tasks: int = Field(ge=0, le=1_000_000)  # not overdue, due within two days
    inbox_tasks: int = Field(ge=0, le=1_000_000)
    brief_age_hours: float | None = Field(ge=0, le=1_000_000)


async def store(db: Any, user_id: str, source: str, found: dict[str, tuple[str, dict, datetime | None]]) -> None:
    """``found``: key → (kind, facts, when it ends by itself). The caller commits."""
    # In a fixed order, so that two reports at once can't block each other.
    for key, (kind, facts, until) in sorted(found.items()):
        new = insert(Signal).values(id=generate_uuid(), user_id=user_id, source=source, kind=kind, key=key[:200],
                                    facts=facts, expires_at=until, ended_at=None)
        await db.execute(new.on_conflict_do_update(constraint="uq_signals_key", set_={
            "kind": kind, "facts": facts, "expires_at": until, "ended_at": None, "updated_at": func.now()}))
    await db.execute(update(Signal).where(
        Signal.user_id == user_id, Signal.source == source, Signal.ended_at.is_(None),
        Signal.key.not_in([key[:200] for key in found])).values(ended_at=func.now()))


async def heard(db: Any, user_id: str, source: str, now: datetime, error: str | None = None) -> None:
    """Notes that a source reported, or why it couldn't."""
    new = insert(SignalSource).values(user_id=user_id, source=source, reports=int(not error), ok_at=None if error else now,
                                      failed_at=now if error else None, error=error)
    then = {"failed_at": now, "error": error} if error else {"reports": SignalSource.reports + 1, "ok_at": now, "error": None}
    await db.execute(new.on_conflict_do_update(index_elements=["user_id", "source"], set_=then))


async def from_git(db: Any, user_id: str, report: GitReport) -> None:
    await store(db, user_id, "git", {
        f"unpushed:{i.repo}": ("unpushed", {
            "repo": i.repo, "branches": i.branches, "commits": i.commits,
            "oldest_at": i.oldest_at.astimezone(timezone.utc).isoformat()}, None)
        for i in report.items})
    await heard(db, user_id, "git", datetime.now(timezone.utc))


async def from_cadence(db: Any, user_id: str, report: CadenceReport) -> None:
    """Each is said only while it is the case, so that fixing it ends the signal."""
    found: dict[str, tuple[str, dict, datetime | None]] = {}
    if report.overdue_tasks:
        found["overdue"] = ("overdue", {"count": report.overdue_tasks, "oldest_days": report.oldest_overdue_days}, None)
    if report.due_soon_tasks:
        found["due_soon"] = ("due_soon", {"count": report.due_soon_tasks}, None)
    if report.inbox_tasks:
        found["inbox"] = ("inbox", {"count": report.inbox_tasks}, None)
    if report.open_tasks:
        found["open_load"] = ("open_load", {"count": report.open_tasks}, None)
    if report.brief_age_hours is not None:
        found["brief_age"] = ("brief_age", {"hours": round(report.brief_age_hours, 1)}, None)
    await store(db, user_id, "cadence", found)
    await heard(db, user_id, "cadence", datetime.now(timezone.utc))


async def from_sutra(db: Any, user_id: str, now: datetime) -> None:
    """Read from Sutra's own tables. Nothing there had to change for it."""
    found: dict[str, tuple[str, dict, datetime | None]] = {}
    ended = (await db.execute(select(AutomationRun).where(
        AutomationRun.user_id == user_id, AutomationRun.status.in_(FINISHED), AutomationRun.finished_at > now - RECENT,
    ).order_by(AutomationRun.finished_at.desc(), AutomationRun.id))).scalars().all()
    sources: dict[tuple[str, str], list[AutomationRun]] = {}
    for run in ended:
        if run.kind != "review":
            sources.setdefault((run.kind, run.source_id), []).append(run)
        if run.status == "outcome_unknown" and not run.settled:
            found[f"unknown:{run.id}"] = ("outcome_unknown", {"name": redact_text(run.name)}, run.finished_at + RECENT)
    for (kind, id_), runs in sources.items():  # newest first
        times = next((n for n, run in enumerate(runs) if run.status != "failed"), len(runs))
        if times:
            found[f"failing:{kind}:{id_}"] = (
                "keeps_failing", {"name": redact_text(runs[0].name), "times": times}, runs[0].finished_at + RECENT)

    newest: set[str] = set()
    for review in (await db.execute(select(Review).where(
            Review.user_id == user_id, Review.status == "tested", Review.created_at > now - RECENT,
    ).order_by(Review.created_at.desc(), Review.id))).scalars():
        if review.repo in newest:
            continue  # a later commit tells how things are now
        newest.add(review.repo)
        if review.result != "failed":
            continue
        evidence = reviews.opened(review.evidence) or {}
        before = evidence.get("parent_tests") or {}
        broken = set(evidence.get("names") or []) - set(before.get("names") or [])
        if before.get("result") in ("passed", "failed") and broken:
            found[f"broken:{review.repo}:{review.sha}"] = (
                "broken_tests", {"repo": review.repo, "sha": review.sha, "broken": len(broken)}, review.created_at + RECENT)

    gate_of = ApprovalRequest.context["automation"].as_string()
    for id_, name, until in (await db.execute(select(AutomationRun.id, AutomationRun.name, ApprovalRequest.expires_at).join(
            ApprovalRequest, gate_of == AutomationRun.id).where(
            AutomationRun.user_id == user_id, AutomationRun.status == "waiting_gate",
            ApprovalRequest.status == ApprovalStatus.pending.value, ApprovalRequest.expires_at > now))).all():
        found[f"gate:{id_}"] = ("gate_expiring", {"name": redact_text(name), "until": until.isoformat()}, until)
    await store(db, user_id, "sutra", found)
