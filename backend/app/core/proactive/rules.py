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
    ("git", "unpushed"): Rule(
        "unpushed", _unpushed,
        lambda f: f"{f['repo']} has {_count(f['commits'], 'commit')} on {_count(f['branches'], 'branch', 'branches')} "
                  "that only this Mac has, some for days."),
}
BY_NAME = {rule.name: rule for rule in RULES.values()}
