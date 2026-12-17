"""Weekly counts for S6.5: figures with their opportunities, no names, and really deleted.

    SUTRA_TEST_DATABASE_URL=postgresql+asyncpg://localhost/sutra_s1_test pytest tests/test_proactive_counts_db.py
"""

import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.config import settings
from app.core.proactive import counts, shadow
from app.models.approval_request import ApprovalRequest
from app.models.automation import AutomationRun
from app.models.conversation import Conversation
from app.models.proactive import WeeklyCount
from app.models.project import Project
from app.models.review import Review
from tests import runs_support as rs
from tests.test_approval_paths_db import add, paths, rows  # noqa: F401
from tests.test_proactive_db import LA, NOON, all_of, failed, pro, web  # noqa: F401
from tests.test_runs_db import env  # noqa: F401

pytestmark = pytest.mark.skipif(not rs.URL, reason="SUTRA_TEST_DATABASE_URL not set")
ALL = "automations,approvals,reviews,task_titles"  # NOON is a Wednesday


@pytest.fixture
async def c(web, monkeypatch):  # noqa: F811
    async with web.db() as db:
        await db.execute(text("TRUNCATE weekly_counts, count_keys, projects, conversations, approval_requests CASCADE"))
        await db.commit()
    monkeypatch.setattr(settings, "pattern_sources", ALL)
    monkeypatch.setattr(settings, "confidential_workspaces", "")
    yield web


async def title(e, words, at=NOON, **kw):
    await add(e, Conversation(agent_id=rs.AGENT, title=words, created_at=at, **kw))


async def forget(now=NOON):
    await shadow.forget(now)


async def shown(e):
    async with e.db() as db:
        return (await counts.summary(db, rs.USER))["patterns"]


async def test_nothing_is_counted_unless_it_is_allowed(c, monkeypatch):
    assert type(settings).model_fields["pattern_sources"].default == ""
    await failed(c)
    await title(c, "Prepare the weekly report")
    monkeypatch.setattr(settings, "pattern_sources", "mail, calendar")
    await counts.collect(NOON)
    monkeypatch.setattr(settings, "pattern_sources", "reviews")
    await counts.collect(NOON)
    assert await all_of(c, WeeklyCount) == []
    monkeypatch.setattr(settings, "pattern_sources", ALL)
    monkeypatch.setattr(settings, "proactive_mode", "off")
    await counts.collect(NOON)
    assert await all_of(c, WeeklyCount) == []


async def test_how_often_and_how_often_it_could_have(c):
    await failed(c, times=2)
    await failed(c, times=3, status="succeeded")
    await failed(c, times=1, status="cancelled")
    run = (await rows(c, AutomationRun))[0].id
    for status in ("approved", "rejected", "expired", "pending"):
        await add(c, ApprovalRequest(title="Gate", status=status, context={"automation": run}, created_at=NOON))
    for result in ("passed", "failed", "could_not_run"):
        await add(c, Review(user_id=rs.USER, repo="site", sha=os.urandom(20).hex(), status="tested", result=result, created_at=NOON))
    await counts.collect(NOON)
    await counts.collect(NOON)  # again: the same, not twice
    found = await shown(c)
    figures = {p: (w[0]["occurrences"], w[0]["opportunities"], w[0]["rate"]) for p, w in found.items()}
    assert figures == {"automation_failed": (2, 5, .4), "gate_refused": (2, 3, .667), "tests_broken": (1, 2, .5)}
    assert {r.slot for r in await all_of(c, WeeklyCount) if r.pattern == "automation_failed"} == {11}, "the local hour"


async def test_no_name_or_title_is_kept(c):
    await failed(c, name="Salary export")
    await title(c, "Plan my secret surgery")
    await counts.collect(NOON)
    async with c.db() as db:
        kept = str((await db.execute(text("SELECT w.*, k.* FROM weekly_counts w, count_keys k"))).all()).lower()
    assert kept and not any(word in kept for word in ("salary", "surgery", "j1"))


async def test_the_same_kind_of_task_is_recognised_across_weeks_and_projects(c):
    for name in ("Alpha", "Beta"):
        await add(c, Project(name=name))
    alpha, beta = (p.id for p in sorted(await rows(c, Project), key=lambda p: p.name))
    await title(c, "Weekly report 12/9", NOON - timedelta(days=7), project_id=alpha)
    await title(c, "weekly report, 12/16!", project_id=beta)
    await title(c, "Something else entirely", project_id=beta)
    await title(c, "Hi")
    await title(c, "Weekly report from Telegram", source="telegram")
    await title(c, "Weekly report with foreign text", untrusted=True)
    await counts.collect(NOON)
    by = {}
    for r in await all_of(c, WeeklyCount):
        by.setdefault(r.subject, []).append(r)
    one, two = sorted(by.values(), key=len, reverse=True)
    assert len(one) == 2 and len({r.workspace for r in one}) == 2 and len(two) == 1
    assert sorted((r.occurrences, r.opportunities) for r in one) == [(1, 1), (1, 2)]
    assert [(w["occurrences"], w["opportunities"]) for w in (await shown(c))["started_again"]] == [(1, 1), (1, 2)]


async def test_a_confidential_workspace_is_left_out_and_its_past_deleted(c, monkeypatch):
    await add(c, Project(name="Client X"))
    project = (await rows(c, Project))[0].id
    await title(c, "Draft the offer letter", NOON - timedelta(days=21), project_id=project)
    await title(c, "Water the plants today", NOON - timedelta(days=21))
    await counts.collect(NOON - timedelta(days=21))
    assert len(await all_of(c, WeeklyCount)) == 2
    monkeypatch.setattr(settings, "confidential_workspaces", "other, client x")
    await title(c, "Draft the offer letter", project_id=project)
    await add(c, Review(user_id=rs.USER, repo="Other", sha="a" * 40, status="tested", result="failed", created_at=NOON))
    await forget()
    await counts.collect(NOON)
    left = await all_of(c, WeeklyCount)
    assert len(left) == 1 and left[0].workspace == ""


async def test_taking_a_source_away_deletes_its_counts_also_when_all_is_off(c, monkeypatch):
    await failed(c)
    await title(c, "Prepare the weekly report")
    await counts.collect(NOON)
    monkeypatch.setattr(settings, "proactive_mode", "off")
    monkeypatch.setattr(settings, "pattern_sources", "automations")
    await forget()
    assert {r.source for r in await all_of(c, WeeklyCount)} == {"automations"}


async def test_old_counts_go_and_single_titles_sooner(c):
    old = NOON - timedelta(days=60)
    await title(c, "Only done once ever", old)
    for at in (old, NOON - timedelta(days=53)):
        await title(c, "Prepare the weekly report", at)
        await counts.collect(at)
    await forget()
    assert len({r.subject for r in await all_of(c, WeeklyCount)}) == 1
    await forget(NOON + timedelta(days=130))
    assert await all_of(c, WeeklyCount) == []


async def test_what_is_deleted_is_not_counted_again(c):
    now = datetime.now(timezone.utc)
    await title(c, "Prepare the weekly report", now - timedelta(minutes=5))
    await counts.collect(now)
    before = (await all_of(c, WeeklyCount))[0].subject
    assert (await c.send("DELETE", "/proactive/counts", as_="stranger")).status_code == 204
    assert len(await all_of(c, WeeklyCount)) == 1, "somebody else's stay"
    assert (await c.send("DELETE", "/proactive/counts")).status_code == 204
    later = now + timedelta(minutes=5)
    await counts.collect(later)
    assert await all_of(c, WeeklyCount) == []
    await title(c, "Prepare the weekly report", later)
    await counts.collect(later + timedelta(minutes=1))
    assert (await all_of(c, WeeklyCount))[0].subject != before


async def test_a_conversation_that_was_deleted_leaves_this_weeks_count(c):
    await title(c, "Prepare the weekly report")
    await counts.collect(NOON)
    async with c.db() as db:
        await db.execute(text("DELETE FROM conversations"))
        await db.commit()
    await counts.collect(NOON)
    assert await all_of(c, WeeklyCount) == []


async def test_the_week_is_the_local_one(c):
    await failed(c, times=1, at=datetime(2026, 12, 14, 0, 1, 30, tzinfo=LA))  # 08:00 UTC on Monday, just after midnight here
    await failed(c, times=1, at=datetime(2026, 12, 14, 0, 0, 30, tzinfo=LA))  # a minute earlier: Sunday
    await counts.collect(NOON)
    assert [w["week"].isoformat() for w in (await shown(c))["automation_failed"]] == ["2026-12-07", "2026-12-14"]


async def test_a_lost_key_neither_stops_the_deletion_nor_mixes_old_and_new(c):
    await title(c, "Prepare the weekly report")
    await counts.collect(NOON)
    async with c.db() as db:
        await db.execute(text("UPDATE count_keys SET key = 'gAAAAAunreadable'"))
        await db.commit()
    await forget()
    assert await all_of(c, WeeklyCount) == []
    await counts.collect(NOON)
    assert len(await all_of(c, WeeklyCount)) == 1


async def test_what_began_in_a_trial_counts_nowhere(c):
    from app.core.proactive import metrics, trials
    from app.models.proactive import Suggestion, Trial

    def suggestion(subject, at):
        return Suggestion(user_id=rs.USER, rule="gate", subject=subject, facts={}, parts={}, product=1, weighted=1,
                          product_at=at, answer="useful_now", answered_at=at, created_at=at)

    async with c.db() as db:
        await db.execute(text("TRUNCATE proactive_trials, suggestions"))
        db.add_all([suggestion("real", NOON - timedelta(hours=9)), suggestion("test", NOON - timedelta(minutes=30))])
        await trials.begin(db, "approval test", NOON - timedelta(hours=1))
        await trials.end(db, NOON - timedelta(minutes=10))
        await db.commit()
    for at in (NOON - timedelta(minutes=30), NOON - timedelta(minutes=11), NOON - timedelta(minutes=9)):
        await title(c, "Prepare the weekly report", at=at)
    await counts.collect(NOON)
    assert [r.occurrences for r in await all_of(c, WeeklyCount) if r.pattern == "started_again"] == [1]
    async with c.db() as db:
        told = await metrics.report(db, rs.USER, NOON)
        assert told["suggestions"] == 1 and told["formulas"]["product"]["rated"] == 1
        assert [t["note"] for t in told["trials"]] == ["approval test"]
        # A forgotten one ends by itself
        assert (await trials.begin(db, "x", NOON)).ended_at == NOON + trials.LONGEST
        await trials.begin(db, "y", NOON + timedelta(hours=1))
        ends = sorted(t["to"] for t in await trials.listed(db))
        assert ends[1] == NOON + timedelta(hours=1)
        await db.execute(text("TRUNCATE proactive_trials, suggestions"))
        await db.commit()
    assert Trial.__tablename__ == "proactive_trials"
