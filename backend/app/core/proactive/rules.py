"""Which signals are worth a suggestion, and how urgent, important and certain each is.

Plain figures: the same facts at the same time give the same result. ``text`` is made from the facts
by fixed sentences, so nothing that somebody wrote into a commit or an event can speak through it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class Parts:
    """Each from 0 to 1."""

    urgency: float  # how soon it is too late
    importance: float
    confidence: float  # that the facts mean what the rule takes them to mean


@dataclass(frozen=True)
class Rule:
    name: str
    judge: Callable[[dict, datetime], Parts | None]
    text: Callable[[dict], str]


def _count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def _unpushed(facts: dict, now: datetime) -> Parts | None:
    days = (now - datetime.fromisoformat(facts["oldest_at"])) / timedelta(days=1)
    return Parts(min(0.3 + 0.05 * days, 0.8), 0.4, 0.6) if days >= 3 else None  # often on purpose


def _gate(facts: dict, now: datetime) -> Parts | None:
    hours = (datetime.fromisoformat(facts["until"]) - now) / timedelta(hours=1)
    return Parts(1 - 0.2 * hours, 0.7, 1.0) if 0 < hours <= 2 else None


def _overdue(facts: dict, now: datetime) -> Parts | None:
    # Long overdue is more often forgotten than urgent, so it counts for less than a few days overdue.
    days = facts["oldest_days"]
    return Parts(min(0.4 + 0.1 * days, 0.8) if days <= 5 else 0.5, 0.5, 0.7)


def _brief_age(facts: dict, now: datetime) -> Parts | None:
    return Parts(0.3, 0.3, 0.6) if facts["hours"] >= 30 else None  # the app writes one a day when it runs


# By (source, kind) of the signal.
RULES: dict[tuple[str, str], Rule] = {
    ("sutra", "broken_tests"): Rule(
        "broken_tests", lambda f, now: Parts(0.7, 0.8, 0.9),
        lambda f: f"A commit in {f['repo']} ({f['sha'][:8]}) broke {_count(f['broken'], 'test')} that passed before."),
    ("sutra", "keeps_failing"): Rule(
        "keeps_failing", lambda f, now: Parts(0.6, 0.6, 0.9) if f["times"] >= 2 else None,
        lambda f: f"{f['name']} failed {f['times']} times in a row."),
    ("sutra", "outcome_unknown"): Rule(
        "outcome_unknown", lambda f, now: Parts(0.8, 0.8, 1.0),
        lambda f: f"{f['name']} was interrupted during an action. Nobody knows whether it happened."),
    ("sutra", "gate_expiring"): Rule(
        "gate_expiring", _gate, lambda f: f"{f['name']} waits for your approval, which expires soon."),
    ("cadence", "overdue"): Rule(
        "cadence_overdue", _overdue,
        lambda f: f"{_count(f['count'], 'task')} in Cadence {'is' if f['count'] == 1 else 'are'} overdue, "
                  f"the oldest by {_count(f['oldest_days'], 'day')}."),
    ("cadence", "due_soon"): Rule(
        "cadence_due_soon", lambda f, now: Parts(0.6, 0.6, 0.8),
        lambda f: f"{_count(f['count'], 'task')} in Cadence {'is' if f['count'] == 1 else 'are'} due within two days."),
    ("cadence", "inbox"): Rule(
        "cadence_inbox", lambda f, now: Parts(0.3, 0.4, 0.7) if f["count"] >= 10 else None,
        lambda f: f"Cadence's Inbox has {_count(f['count'], 'item')} waiting to be sorted."),
    ("cadence", "open_load"): Rule(
        "cadence_open_load", lambda f, now: Parts(0.2, 0.3, 0.6) if f["count"] >= 40 else None,
        lambda f: f"Cadence has {_count(f['count'], 'open task')}."),
    ("cadence", "brief_age"): Rule(
        "cadence_brief_age", _brief_age,
        lambda f: f"Cadence's brief is {int(f['hours'] // 24)} days old. Is Cadence still running?" if f["hours"] >= 48
        else "Cadence's brief is more than a day old. Is Cadence still running?"),
    ("git", "unpushed"): Rule(
        "unpushed", _unpushed,
        lambda f: f"{f['repo']} has {_count(f['commits'], 'commit')} on {_count(f['branches'], 'branch', 'branches')} "
                  "that only this Mac has, some for days."),
}
BY_NAME = {rule.name: rule for rule in RULES.values()}
