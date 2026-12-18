"""A reply that says it did something must have a tool behind it."""

import pytest

from app.core import claim_check as cc


@pytest.mark.parametrize("reply,tools,expected", [
    # the slip seen in the benchmark: delegation claimed, no ask_agent
    ("Here is my answer. Claude Opus's second opinion: it agrees.", [], ["asked another agent"]),
    ("I asked Claude and it says the plan is fine.", [], ["asked another agent"]),
    ("I've emailed Priya the summary.", [], ["sent a message or email"]),
    ("I saved that to memory.", ["search_memory"], ["saved something to memory"]),  # a search is not a save
    ("I set a reminder for 5pm.", [], ["set a reminder, task or event"]),
    ("I ran the script and it passed.", [], ["run a command"]),
    ("I pushed the fix.", [], ["committed or pushed code"]),
    ("I asked Claude and I've emailed Priya.", [], ["asked another agent", "sent a message or email"]),
])
def test_claim_without_tool_is_flagged(reply, tools, expected):
    assert cc.unbacked_claims(reply, tools) == expected


@pytest.mark.parametrize("reply,tools", [
    ("I asked Claude and it says the plan is fine.", ["ask_agent"]),
    ("Claude's second opinion: fine.", ["discuss_with_agent"]),
    ("I've emailed Priya the summary.", ["send_email"]),
    ("I saved that to memory.", ["save_memory"]),
    ("I set a reminder for 5pm.", ["create_reminder"]),
    ("I ran the script.", ["run_shell_command"]),
    ("I wrote the file.", ["write_file"]),
])
def test_claim_with_matching_tool_is_fine(reply, tools):
    assert cc.unbacked_claims(reply, tools) == []


@pytest.mark.parametrize("reply", [
    "I haven't sent anything yet.",
    "I can't email her from here.",
    "Should I email Priya?",
    "I'll email Priya once you confirm.",
    "If I had asked Claude, it would probably agree.",
    "I already emailed her yesterday.",
    "Paris is the capital of France.",
    "",
])
def test_plans_negations_and_questions_are_not_claims(reply):
    assert cc.unbacked_claims(reply, []) == []


def test_note_is_appended_not_rewritten():
    reply = "I asked Claude and it agrees."
    note = cc.check(reply, [])
    assert "Check by Sutra" in note and "asked another agent" in note
    assert cc.check(reply, ["ask_agent"]) == ""


def test_counts():
    before = dict(cc.stats)
    cc.check("I emailed her.", [])
    cc.check("Fine.", [])
    assert cc.stats["checked"] == before.get("checked", 0) + 2
    assert cc.stats["flagged"] == before.get("flagged", 0) + 1
