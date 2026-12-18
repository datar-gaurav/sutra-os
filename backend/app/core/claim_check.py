"""Check what a reply says it did against the tools that actually ran this turn.

A model can write "I asked Claude for a second opinion" without calling ``ask_agent``,
or "I've emailed her" without any tool. The reply is then wrong about the world, and
the user may rely on it. This looks for first-person claims of a finished action and
checks that a matching tool ran in the same turn. It never decides what may run; it
only tells the user when a claim has nothing behind it.

It is deliberately narrow. It ignores negations, plans, questions and references to
earlier turns, and it only knows the kinds listed in ``_KINDS``. A claim it can't
match is left alone; a claim it flags gets a note appended, the reply isn't rewritten.
"""

from __future__ import annotations

import logging
import re
from collections import Counter

logger = logging.getLogger(__name__)

stats: Counter = Counter()

_ACTOR = r"(?:I|I've|I have|I just|I've just|I have just|I also|I then)"
_AGENTS = r"(?:Claude(?: Opus| Code)?|Codex|Gemini|GPT|[A-Z][a-z]+ agent|the [a-z]+ agent)"

# kind -> (what the user is told, claim pattern, fragments one of the tools' names must contain)
_KINDS: dict[str, tuple[str, re.Pattern[str], tuple[str, ...]]] = {
    "delegation": (
        "asked another agent",
        re.compile(
            rf"\b{_ACTOR}\s+(?:asked|consulted|checked with|delegated\b.*?\bto|passed (?:it|this|that) (?:on )?to|sent (?:it|this|that) to)\s+{_AGENTS}"
            rf"|\b{_AGENTS}(?:'s|’s)\s+(?:second opinion|answer|response|view|verdict|review)\b"
            rf"|\b(?:according to|per)\s+{_AGENTS}\b",
            re.I,
        ),
        ("ask_agent", "discuss_with_agent", "gemini", "claude", "codex", "delegate"),
    ),
    "message": (
        "sent a message or email",
        re.compile(rf"\b{_ACTOR}\s+(?:sent|emailed|messaged|texted|replied to|forwarded)\b", re.I),
        ("mail", "message", "notification", "telegram", "slack", "whatsapp", "sms", "reply", "send"),
    ),
    "memory": (
        "saved something to memory",
        re.compile(rf"\b{_ACTOR}\s+(?:saved|stored|remembered|noted down|made a note)\b", re.I),
        ("memory_update", "memory_promote", "remember", "save", "note", "write_file", "sheet"),
    ),
    "schedule": (
        "set a reminder, task or event",
        re.compile(
            rf"\b{_ACTOR}\s+(?:set|created|added|scheduled|booked|put)\s+(?:up\s+)?(?:a|an|the|your|that|this)?\s*"
            r"(?:reminder|alarm|timer|event|meeting|appointment|task|to-?do|calendar)",
            re.I,
        ),
        ("remind", "alarm", "timer", "calendar", "event", "task", "schedule", "todo", "note"),
    ),
    "code": (
        "committed or pushed code",
        re.compile(rf"\b{_ACTOR}\s+(?:committed|pushed|merged|opened (?:a|an|the) (?:PR|pull request|issue))", re.I),
        ("git", "commit", "github", "pr", "issue"),
    ),
    "ran": (
        "run a command",
        re.compile(rf"\b{_ACTOR}\s+(?:ran|executed|launched|installed|restarted)\b", re.I),
        ("shell", "run_", "exec", "command", "process", "ollama", "restart", "control_agent", "install"),
    ),
    "wrote": (
        "written or changed a file",
        re.compile(
            rf"\b{_ACTOR}\s+(?:wrote|created|updated|edited|deleted|renamed|moved)\s+(?:the |a |an |your )?"
            r"(?:file|document|doc|sheet|spreadsheet|folder)",
            re.I,
        ),
        ("write", "file", "sheet", "doc", "append", "update", "edit", "delete", "move", "rename", "clipboard"),
    ),
}

_NOT_A_CLAIM = re.compile(
    r"n't\b|\bnot\b|\bnever\b|\bno\b|\bunable\b|\bcannot\b|\bif\b|\bwould\b|\bcould\b|\bshould\b|\bwill\b|\bwant me\b"
    r"|\bearlier\b|\bbefore\b|\bpreviously\b|\balready\b|\blast (?:time|week|session)\b|\byesterday\b|\?\s*$|\bI'll\b|\bI'd\b",
    re.I,
)
_SENTENCES = re.compile(r"(?<=[.!?\n])\s+|\n+")


def enabled() -> bool:
    from app.core.system_settings import sys_settings

    return bool(sys_settings.get("claim_check_enabled"))


def _name_matches(tools: list[str], fragments: tuple[str, ...]) -> bool:
    lowered = [t.lower() for t in tools]
    return any(f in name for name in lowered for f in fragments)


def unbacked_claims(reply: str, tools_run: list[str]) -> list[str]:
    """What the reply says it did that no tool of this turn can account for."""
    found: list[str] = []
    for sentence in _SENTENCES.split(reply or ""):
        if not sentence.strip() or _NOT_A_CLAIM.search(sentence):
            continue
        for what, pattern, fragments in _KINDS.values():
            if what not in found and pattern.search(sentence) and not _name_matches(tools_run, fragments):
                found.append(what)
    return found


def note_for(claims: list[str]) -> str:
    said = " and ".join(claims) if len(claims) < 3 else ", ".join(claims[:-1]) + " and " + claims[-1]
    return (
        f"\n\n(Check by Sutra: this reply says it {said}, but no matching tool ran in this turn. "
        "Treat that as not done. Ask again if you need it.)"
    )


def check(reply: str, tools_run: list[str]) -> str:
    """An empty string if the reply is consistent with the tools, else a note to append."""
    claims = unbacked_claims(reply, tools_run)
    stats["checked"] += 1
    if not claims:
        return ""
    stats["flagged"] += 1
    logger.warning("Reply claims an action no tool backs (%s); tools run: %s", "; ".join(claims), tools_run or "none")
    return note_for(claims)
