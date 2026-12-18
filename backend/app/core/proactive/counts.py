"""Weekly counts for finding patterns later (S6.5). Figures only: no names, no titles, no text.

Counted are occurrences and opportunities ("failed 3 of 40 times"), because a number alone doesn't
say whether something is frequent. What is counted is told apart by a keyed hash, so a count can be
matched with itself in another week or another project, but not read. The key is random, belongs to
the counts alone, and goes when they are deleted.

Only sources named in PATTERN_SOURCES are counted, and nothing from CONFIDENTIAL_WORKSPACES. Taking
a source away, or calling a workspace confidential, also deletes what was counted before.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, or_, select, text

from app.config import settings
from app.core import automations, vault
from app.core.proactive import shadow
from app.core.proactive.trials import real
from app.db.session import async_session_factory
from app.models.action_approval import ActionApproval
from app.models.approval_request import ApprovalRequest
from app.models.automation import AutomationRun
from app.models.conversation import Conversation
from app.models.proactive import CountKey, WeeklyCount
from app.models.project import Project
from app.models.review import Review

# Source → the patterns it can show.
SOURCES = {"automations": ("automation_failed",), "approvals": ("gate_refused", "action_refused"),
           "reviews": ("tests_broken",), "task_titles": ("started_again",)}
KEEP = timedelta(days=180)
KEEP_SINGLE = timedelta(days=42)  # a title that didn't come back


def _not_evaluation(agent_column):
    """Not a test agent's (app.core.evaluation): kept here, so that this package imports nothing new."""
    from sqlalchemy import exists

    from app.models.agent import Agent

    return ~exists().where(Agent.id == agent_column, Agent.metadata_["evaluation"].as_boolean().is_(True))


def _names(value: str) -> set[str]:
    return {n.strip().casefold() for n in value.split(",") if n.strip()}


def allowed() -> set[str]:
    return _names(settings.pattern_sources) & set(SOURCES) if shadow.enabled() else set()


def normal(title: str) -> str:
    """"Weekly report 12/9" and "weekly report, 12/16" are the same kind of task."""
    return " ".join(re.findall(r"[^\W\d_]+", title.casefold()))


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


class _Week:
    def __init__(self, db: Any, user_id: str, week: date, key: bytes, not_before: datetime | None):
        self.db, self.user_id, self.week, self.key = db, user_id, week, key
        self.since, self.until = (datetime.combine(d, time(), shadow.zone()).astimezone(timezone.utc)
                                  for d in (week, week + timedelta(days=7)))
        self.since = max(self.since, not_before) if not_before else self.since
        self.rows: dict[tuple, list[int]] = {}

    def add(self, source: str, pattern: str, subject: str, workspace: str = "", slot: int = -1, *, n: int = 1, of: int = 1) -> None:
        row = self.rows.setdefault((source, pattern, mark(self.key, "workspace", workspace), mark(self.key, pattern, subject), slot), [0, 0])
        row[0] += n
        row[1] += of

    def _in(self, column: Any) -> Any:
        return (column >= self.since) & (column < self.until)

    async def automations(self, secret: set[str]) -> None:
        for kind, id_, status, at in (await self.db.execute(select(
                AutomationRun.kind, AutomationRun.source_id, AutomationRun.status, AutomationRun.finished_at).where(
                AutomationRun.user_id == self.user_id, self._in(AutomationRun.finished_at), real(AutomationRun.created_at), AutomationRun.kind != "review",
                AutomationRun.status.in_(("succeeded", "failed", "outcome_unknown"))))).all():
            self.add("automations", "automation_failed", f"{kind}:{id_}", slot=at.astimezone(shadow.zone()).hour, n=status == "failed")

    async def approvals(self, secret: set[str]) -> None:
        gate_of = ApprovalRequest.context["automation"].as_string()
        for kind, id_, status in (await self.db.execute(select(AutomationRun.kind, AutomationRun.source_id, ApprovalRequest.status).join(
                ApprovalRequest, gate_of == AutomationRun.id).where(
                AutomationRun.user_id == self.user_id, self._in(ApprovalRequest.created_at), real(ApprovalRequest.created_at), ApprovalRequest.status != "pending"))).all():
            self.add("approvals", "gate_refused", f"{kind}:{id_}", n=status in ("rejected", "expired"))
        for tool, status in (await self.db.execute(select(ActionApproval.tool, ActionApproval.status).where(
                ActionApproval.user_id == self.user_id, self._in(ActionApproval.created_at), real(ActionApproval.created_at),
                ActionApproval.status.in_(("approved", "rejected", "expired"))))).all():
            self.add("approvals", "action_refused", tool, n=status != "approved")

    async def reviews(self, secret: set[str]) -> None:
        for repo, result in (await self.db.execute(select(Review.repo, Review.result).where(
                Review.user_id == self.user_id, self._in(Review.created_at), real(Review.created_at), Review.result.in_(("passed", "failed", "flaky"))))).all():
            if repo.casefold() not in secret:
                self.add("reviews", "tests_broken", repo, repo, n=result == "failed")

    async def task_titles(self, secret: set[str]) -> None:
        """Conversations a person began in Sutra or Powerdial. Not those with another agent's text in them."""
        found: dict[str, Counter] = {}
        for title, project, slug in (await self.db.execute(select(Conversation.title, Project.name, Project.slug).outerjoin(
                Project, Project.id == Conversation.project_id).where(
                self._in(Conversation.created_at), real(Conversation.created_at), Conversation.source == "ui", Conversation.untrusted.is_(False),
                _not_evaluation(Conversation.agent_id)))).all():
            if {(project or "").casefold(), (slug or "").casefold()} & secret:
                continue
            if len(words := normal(title or "")) >= 8:  # "hi" isn't a task
                found.setdefault(project or "", Counter())[words] += 1
        for workspace, titles in found.items():
            for words, n in titles.items():
                self.add("task_titles", "started_again", words, workspace, n=n, of=titles.total())


def mark(key: bytes, kind: str, value: str) -> str:
    return hmac.new(key, f"{kind}\0{value.casefold()}".encode(), hashlib.sha256).hexdigest()[:32] if value else ""


async def _key(db: Any, user_id: str) -> tuple[bytes, datetime | None]:
    row = await db.get(CountKey, user_id)
    if row is not None:
        try:
            return bytes.fromhex(vault.decrypt_secret(row.key)), row.not_before
        except ValueError:  # ENCRYPTION_KEY was replaced: the old counts can't be matched with anything any more
            await db.execute(delete(WeeklyCount).where(WeeklyCount.user_id == user_id))
    new = secrets.token_hex(32)
    row = await db.merge(CountKey(user_id=user_id, key=vault.encrypt_secret(new), not_before=row and row.not_before))
    await db.flush()
    return bytes.fromhex(new), row.not_before


async def collect(now: datetime | None = None) -> None:
    """Hourly. Counts this week and the last one anew, so what was deleted in between isn't counted any more."""
    now = now or datetime.now(timezone.utc)
    sources = allowed()
    if not sources:
        return
    async with async_session_factory() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('proactive-counts', 0))"))
        user_id = await automations.owner(db, None)
        key, not_before = await _key(db, user_id)
        secret = _names(settings.confidential_workspaces)
        this = _week_start(now.astimezone(shadow.zone()).date())
        for monday in (this - timedelta(days=7), this):
            week = _Week(db, user_id, monday, key, not_before)
            for source in sorted(sources):
                await getattr(week, source)(secret)
            await db.execute(delete(WeeklyCount).where(WeeklyCount.user_id == user_id, WeeklyCount.week == monday))
            db.add_all(WeeklyCount(user_id=user_id, week=monday, source=source, pattern=pattern, workspace=workspace, subject=subject,
                                   slot=slot, occurrences=n, opportunities=of)
                       for (source, pattern, workspace, subject, slot), (n, of) in week.rows.items())
        await db.commit()


async def forget(db: Any, now: datetime) -> None:
    """Part of the daily deletion, which also runs when suggestions are off. The caller commits."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('proactive-counts', 0))"))
    today = now.astimezone(shadow.zone()).date()
    await db.execute(delete(WeeklyCount).where(or_(
        WeeklyCount.source.not_in(_names(settings.pattern_sources)), WeeklyCount.week < today - KEEP)))
    for user_id in (await db.execute(select(CountKey.user_id))).scalars().all():
        key, _ = await _key(db, user_id)
        hidden = [mark(key, "workspace", name) for name in _names(settings.confidential_workspaces)]
        await db.execute(delete(WeeklyCount).where(WeeklyCount.user_id == user_id, WeeklyCount.workspace.in_(hidden)))
        once = select(WeeklyCount.subject).where(WeeklyCount.user_id == user_id, WeeklyCount.pattern == "started_again").group_by(
            WeeklyCount.subject).having(func.sum(WeeklyCount.occurrences) < 2, func.max(WeeklyCount.week) < today - KEEP_SINGLE)
        await db.execute(delete(WeeklyCount).where(
            WeeklyCount.user_id == user_id, WeeklyCount.pattern == "started_again", WeeklyCount.subject.in_(once)))


async def delete_all(db: Any, user_id: str, now: datetime) -> None:
    """Nothing from before now is counted again, and a new key keeps old backups from matching. The caller commits."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('proactive-counts', 0))"))
    await db.execute(delete(WeeklyCount).where(WeeklyCount.user_id == user_id))
    await db.merge(CountKey(user_id=user_id, key=vault.encrypt_secret(secrets.token_hex(32)), not_before=now))


async def summary(db: Any, user_id: str) -> dict:
    rows = (await db.execute(select(WeeklyCount).where(WeeklyCount.user_id == user_id).order_by(WeeklyCount.week))).scalars().all()
    seen = Counter()
    for r in rows:
        seen[r.pattern, r.subject] += r.occurrences
    out: dict[str, dict[date, list[int]]] = {}
    for r in rows:
        week = out.setdefault(r.pattern, {}).setdefault(r.week, [0, 0])
        if r.pattern == "started_again":
            # Each title's opportunities are all titles of its workspace, so they would be added many times.
            week[0] += r.occurrences if seen[r.pattern, r.subject] > 1 else 0
            week[1] += r.occurrences
        else:
            week[0] += r.occurrences
            week[1] += r.opportunities
    return {
        "sources": sorted(allowed()), "excluded_workspaces": len(_names(settings.confidential_workspaces)), "kept_days": KEEP.days,
        "patterns": {p: [{"week": w, "occurrences": n, "opportunities": of, "rate": round(n / of, 3) if of else None}
                         for w, (n, of) in weeks.items()] for p, weeks in out.items()},
    }
