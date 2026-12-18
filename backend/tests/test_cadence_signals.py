"""The Cadence source of S6 turns Cadence's tasks into six numbers, and nothing else can be sent."""

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cadence_signals.py"
if not SCRIPT.exists():
    pytest.skip("only in a checkout", allow_module_level=True)
spec = importlib.util.spec_from_file_location("cadence_signals", SCRIPT)
source = importlib.util.module_from_spec(spec)
spec.loader.exec_module(source)

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def answers(tasks, written="2026-12-18T06:00:00Z"):
    return {"read_tasks": {"version": 1, "tasks": tasks}, "read_brief": {"version": 1, "generatedAt": written}}


def task(title="SECRET TITLE", deadline=None, inbox=False):
    return {"id": "x", "title": title, "deadline": deadline, "inInbox": inbox}


def test_it_counts_late_soon_inbox_and_open_and_the_brief_age():
    got = source.counts(answers([
        task(deadline="2026-12-10T12:00:00Z"), task(deadline="2026-12-17T12:00:00Z"),  # late by 8 and by 1 day
        task(deadline="2026-12-19T00:00:00Z"), task(deadline="2026-12-25T00:00:00Z"),  # due soon, due later
        task(inbox=True), task()]), NOW)
    assert got == {"version": 1, "open_tasks": 6, "overdue_tasks": 2, "oldest_overdue_days": 8, "due_soon_tasks": 1,
                   "inbox_tasks": 1, "brief_age_hours": 6.0}


def test_nothing_that_was_written_in_a_task_is_in_the_report():
    got = source.counts(answers([task("Call Dr. Rao about the results", "2026-12-01T00:00:00Z", True)]), NOW)
    assert "SECRET" not in str(got) and "Rao" not in str(got)
    assert all(isinstance(v, (int, float, type(None))) for v in got.values())


def test_no_tasks_and_no_brief_are_zeros_and_none_not_errors():
    assert source.counts({"read_tasks": {"version": 1, "tasks": []}, "read_brief": {"version": 1}}, NOW) == {
        "version": 1, "open_tasks": 0, "overdue_tasks": 0, "oldest_overdue_days": 0, "due_soon_tasks": 0, "inbox_tasks": 0,
        "brief_age_hours": None}


def test_a_cadence_that_could_write_is_not_asked(tmp_path):
    fake = tmp_path / "cadence-mcp"
    fake.write_text('#!/bin/sh\nread l\necho \'{"jsonrpc":"2.0","id":1,"result":{"serverInfo":{"name":"cadence"}}}\'\ncat >/dev/null\n')
    fake.chmod(0o755)
    with pytest.raises(ValueError, match="reading only"):
        source.ask(str(fake))
