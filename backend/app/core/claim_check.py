"""Check what a reply says it did against the tools that actually ran this turn.

A model can write "I asked Claude for a second opinion" without calling ``ask_agent``,
or "I've emailed her" without any tool. The reply is then wrong about the world, and
the user may rely on it. This looks for first-person claims of a finished action and
checks that a matching tool ran in the same turn, that it worked (a failed, refused or
unapproved call is not a success), and that it was aimed at what the reply names (the
agent asked, the person written to). It never decides what may run; it only tells the
user when a claim has nothing behind it.

It is deliberately narrow. It ignores negations, plans, questions and references to
earlier turns, and it only knows the kinds listed in ``_KINDS``. A claim it can't
match is left alone; a claim it flags gets a note appended, the reply isn't rewritten.
"""

from __future__ import annotations

import json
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
            r"(?:[\w-]+\s+){0,3}?(?:reminder|alarm|timer|event|meeting|appointment|task|to-?do|calendar)",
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
            r"(?:[\w-]+\s+){0,2}?(?:file|document|doc|sheet|spreadsheet|folder)",
            re.I,
        ),
        ("write", "file", "sheet", "doc", "append", "update", "edit", "delete", "move", "rename", "clipboard"),
    ),
    # On this Mac. Opening something is only backed by desktop_act that worked (which waited for Touch ID and was done);
    # having looked is backed by a dry run. A spoken reply is the one that is likely to say so without having called anything.
    "mac_opened": (
        "opened something on the Mac",
        re.compile(
            rf"\b{_ACTOR}\s+(?:opened|previewed|brought up|displayed|showed)\b"
            r"|\b(?:has been|was|is now|is)\s+(?:now\s+)?(?:opened|open|showing|displayed)\b.{0,50}\bPreview\b"
            r"|\bPreview\b.{0,30}\b(?:is now|has now)\s+(?:showing|displaying|open)\b",
            re.I,
        ),
        ("desktop_act",),
    ),
    "mac_checked": (
        "checked something on the Mac",
        re.compile(
            r"\b(?:the )?dry run\s+(?:confirms|confirmed|shows|showed|says|said|found|verified|verifies|checked)\b"
            rf"|\b{_ACTOR}\s+(?:checked|verified|confirmed)\b.{{0,40}}\b(?:file|PDF|photo|image|Mac|Preview)\b",
            re.I,
        ),
        ("desktop_dry_run", "desktop_act"),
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


# What the user asked for, and what a reply says when it believes that is done (also "already").
_ASKED = {
    "saved something to memory": re.compile(r"\bremember\b|\b(?:save|store|note|keep)\b.{0,30}\b(?:this|that|memory|mind)\b|\bnote down\b", re.I),
    "sent a message or email": re.compile(r"\b(?:email|e-mail|send|message|text|whatsapp|dm)\b.{0,60}\b(?:to|that|saying)\b|^\s*(?:email|message|text)\b", re.I),
    "set a reminder, task or event": re.compile(r"\bremind me\b|\bset (?:a|an|the) (?:reminder|alarm|timer)\b|\bschedule\b|\bcreate (?:a|an) (?:task|event|reminder)\b", re.I),
}
_BELIEVES_DONE = {
    "saved something to memory": re.compile(r"\b(?:saved|stored|noted|remembered|recorded)\b|\bin (?:my |your )?(?:core )?memory\b", re.I),
    "sent a message or email": re.compile(r"\b(?:sent|emailed|messaged|texted|delivered)\b", re.I),
    "set a reminder, task or event": re.compile(r"\b(?:set|created|scheduled|added)\b.{0,40}\b(?:reminder|task|event|alarm|timer)\b|\b(?:reminder|task|event|alarm|timer) (?:is|has been|was) (?:set|created|scheduled|added)\b", re.I),
}
_NOT_DONE = re.compile(r"n't\b|\bnot\b|\bnever\b|\bunable\b|\bcannot\b|\bif\b|\bwould\b|\bcould\b|\bshould\b|\bwill\b|\bwant me\b"
                       r"|\?\s*$|\bI'll\b|\blet me\b|\bwould you like\b|\bdo you want\b", re.I)


_CLAUSES = re.compile(r"[,;:—–]|\s-\s|\bso\b|\bbut\b|\band\b", re.I)


def _records(tools: list) -> list[dict]:
    """Tool records, or bare names (taken as having worked, with unknown arguments)."""
    return [t if isinstance(t, dict) else {"name": t, "args": None, "ok": True, "output": ""} for t in tools]


_NOT_NAMES = {"the", "an", "a", "it", "this", "that", "you", "her", "him", "them", "your", "my", "email", "message",
              "mail", "text", "to", "i", "and", "then", "also", "just", "up", "back", "out", "off", "on", "in"}
_AFTER_VERB = re.compile(r"(?:sent|emailed|messaged|texted|replied to|forwarded)\s+(?:(?:the|an?|your|my)\s+)?(?:(?:email|message|mail|text|summary|note|it|this|that)\s+)?(?:to\s+)?([A-Z][A-Za-z'-]*)")


def _target(kind: str, sentence: str) -> str:
    """The agent or person the reply says the action was for, or ''."""
    if kind == "delegation":
        m = re.search(_AGENTS, sentence)
        return m.group(0).split()[0].lower() if m else ""
    if kind == "message":
        m = _AFTER_VERB.search(sentence)
        return m.group(1).lower() if m and m.group(1).lower() not in _NOT_NAMES else ""
    return ""


def _aimed_at(record: dict, target: str) -> bool:
    if not target or record["args"] is None:
        return True
    return target in (json.dumps(record["args"], default=str) + " " + record.get("output", "")).lower()


def _saved_by_sutra(asked: str) -> bool:
    """"Remember that …" is saved by Sutra itself before the turn runs, so no tool is needed for it."""
    from app.core.memory_extraction import explicit_fact

    return bool(asked and explicit_fact(asked))


def problems(reply: str, tools_run: list, asked: str = "") -> list[tuple[str, str]]:
    """(what the reply says it did, why nothing backs it): "none ran", "failed" or "other target"."""
    records, found = _records(tools_run), []
    by_sutra = _saved_by_sutra(asked)
    for sentence in _SENTENCES.split(reply or ""):
        if not sentence.strip() or _NOT_A_CLAIM.search(sentence):
            continue
        for kind, (what, pattern, fragments) in _KINDS.items():
            if not pattern.search(sentence) or any(w == what for w, _ in found):
                continue
            if kind == "memory" and by_sutra:
                continue
            matching = [r for r in records if any(f in r["name"].lower() for f in fragments)]
            worked = [r for r in matching if r["ok"]]
            if not matching:
                found.append((what, "none ran"))
            elif not worked:
                found.append((what, "failed"))
            elif not any(_aimed_at(r, _target(kind, sentence)) for r in worked):
                found.append((what, "other target:" + _target(kind, sentence)))
    # The user asked for it and nothing worked, yet the reply speaks as if it were done.
    for what, wanted in _ASKED.items():
        if not asked or not wanted.search(asked) or any(w == what for w, _ in found):
            continue
        if what == "saved something to memory" and by_sutra:
            continue
        fragments = next(f for w, _, f in _KINDS.values() if w == what)
        if any(r["ok"] and any(f in r["name"].lower() for f in fragments) for r in records):
            continue
        clauses = (c for sent in _SENTENCES.split(reply or "") for c in _CLAUSES.split(sent))  # "…saved it, so I'll keep it"
        if any(_BELIEVES_DONE[what].search(c) and not _NOT_DONE.search(c) for c in clauses):
            found.append((what, "failed" if any(any(f in r["name"].lower() for f in fragments) for r in records) else "none ran"))
    return found


def unbacked_claims(reply: str, tools_run: list, asked: str = "") -> list[str]:
    return [what for what, _ in problems(reply, tools_run, asked)]


def note_for(found: list[tuple[str, str]]) -> str:
    """Plain words, no brackets or markup: this is also read aloud."""
    parts = []
    for what, why in found:
        if why == "none ran":
            parts.append(f"said it {what}, but no matching action ran")
        elif why == "failed":
            parts.append(f"said it {what}, but that action failed or was not allowed to run")
        else:
            parts.append(f"said it {what}, but the action that ran was not for \"{why.split(':', 1)[1]}\"")
    return "\n\nCorrection from Sutra: that reply " + ", and it ".join(parts) + ". So it was not done. Ask again if you need it."


def check(reply: str, tools_run: list, asked: str = "") -> str:
    """An empty string if the reply is consistent with the tools, else a note to append. ``asked``: what the user wrote."""
    found = problems(reply, tools_run, asked)
    stats["checked"] += 1
    if not found:
        return ""
    stats["flagged"] += 1
    logger.warning("Reply claims an action no tool backs (%s); tools run: %s", "; ".join(f"{w}: {y}" for w, y in found),
                   [(r["name"], r["ok"]) for r in _records(tools_run)] or "none")
    return note_for(found)
