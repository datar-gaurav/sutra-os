"""What may go to Claude and Codex when another agent asks them something.

They are run by other companies than the one whose model answers here, and the user hasn't chosen them for this
question; the asking model has. So it may pass on the question, but nothing personal: no credentials, addresses or
numbers of people and accounts, nothing it was told from memory, nothing it read with a tool. What the user wrote in
this conversation is theirs to pass on. If they want more to go there, they talk to that agent directly.

This is checked where the tool runs, and again by the program's executor, whichever way the question came. It recognizes wording, not meaning: what a model puts
in entirely other words gets through.
"""

from __future__ import annotations

import contextvars
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage

from app.core.redact import redact_text

CLI_PROVIDERS = frozenset({"claude_code", "codex"})

_turn: contextvars.ContextVar[tuple[BaseMessage, ...]] = contextvars.ContextVar("messages_of_the_asking_turn", default=())

_PERSONAL = {
    "an email address": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "a phone number": re.compile(r"(?<![\w.])(?<!\d )(?:\+|00)\d{1,3}[\s./-]?(?:\(?\d{1,5}\)?[\s./-]?){2,5}\d{2,}|(?<![\w.-])\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?![\w-])"),
    "an account number": re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,3})?\b"),
    "a card number": re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)"),
    "a social security number": re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)"),
    "a folder on this Mac": re.compile(r"/Users/\w+"),
}
_RUN = 8  # this many words in a row, as a tool gave them, are a quotation


@contextmanager
def turn_messages(state: Any) -> Iterator[None]:
    """While a tool runs, it can be seen what the asking model has before it."""
    messages = state.get("messages") if isinstance(state, dict) else getattr(state, "messages", None)
    messages, outer = list(messages or ()), _turn.get()
    if outer:  # an agent that another one asked: what it was told is that agent's wording, not the user's
        messages = [HumanMessage(m.content, additional_kwargs={"said": ""}) if isinstance(m, HumanMessage) else m for m in messages]
    token = _turn.set((*outer, *messages))
    try:
        yield
    finally:
        _turn.reset(token)


def said_by_user(message: HumanMessage) -> tuple[str, str]:
    """(what the user wrote, what Sutra put before it)."""
    text = message.content if isinstance(message.content, str) else str(message.content)
    said = message.additional_kwargs.get("said")
    if isinstance(said, str):  # also when the whole was shortened since
        return said, text.removesuffix(said)
    return text, ""


def _luhn(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    return sum(d if i % 2 == 0 else sum(divmod(2 * d, 10)) for i, d in enumerate(reversed(digits))) % 10 == 0


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def _runs(text: str) -> set[tuple[str, ...]]:
    words = _words(text)
    return {tuple(words[i:i + _RUN]) for i in range(len(words) - _RUN + 1)}


def _distinctive(text: str) -> set[str]:
    """Names and numbers of a memory, as keywords: a capitalised word that doesn't begin a sentence, or a
    word with a digit. They tell one person's facts apart; words like "answers" don't."""
    from app.core.memory_service import _keywords

    found: set[str] = set()
    for i, m in enumerate(re.finditer(r"[A-Za-z0-9][\w'-]*", text)):
        word, before = m[0], text[:m.start()].rstrip()
        starts = i == 0 or before.endswith((".", "!", "?", ":", ";"))
        if any(c.isdigit() for c in word) or (word[0].isupper() and not starts and word.lower() not in ("i", "user")):
            found |= _keywords(word)
    return found


def personal(text: str, messages: Sequence[BaseMessage] = ()) -> list[str]:
    """What in this text must not go out. Empty: nothing found."""
    from app.core.memory_service import _keywords

    found = ["a credential"] if redact_text(text) != text else []
    own, given, read = "", [], []
    for m in messages:
        if isinstance(m, HumanMessage):
            said, before = said_by_user(m)
            own += "\n" + said
            given.append(before)
        elif isinstance(m, ToolMessage) and m.name not in ("ask_agent", "discuss_with_agent", "open_tools"):
            (given if m.name == "search_memory" else read).append(str(m.content))

    for what, pattern in _PERSONAL.items():
        hits = [m[0] for m in pattern.finditer(text) if what != "a card number" or _luhn(m[0])]
        if any(h not in own for h in hits):
            found.append(what)

    words, own_words = _keywords(text), _keywords(own)
    for line in (line for block in given for line in block.splitlines() if line.startswith("- ")):
        content = re.sub(r"^- (?:\[[^\]]*\] \(id:\w+\) )?|\([^()]*\d{4}\)$", "", line)
        memory = _keywords(content)
        needed = max(2, round(0.7 * len(memory)))
        # Or a part of it: two of its names or numbers that the user didn't write.
        marks = _distinctive(content) & words - own_words
        if (len(memory & words) >= needed and len(memory & own_words) < needed) or len(marks) >= 2:
            found.append("something from memory")
            break
    out = _runs(text) - _runs(own)
    if out and any(out & _runs(r) for r in read):
        found.append("text that a tool read")
    return found


def found_in_question(text: str) -> list[str]:
    """What in the question of an asking agent must not go out. Empty if the user asks directly."""
    asking = _turn.get()
    return personal(text, asking) if asking else []


async def answers_outside(agent: dict[str, Any]) -> bool:
    """True if this agent's questions can go to Claude's or Codex's program."""
    purpose_id = agent.get("purpose_id")
    if not purpose_id:
        return agent.get("llm_provider") in CLI_PROVIDERS
    from app.db.session import async_session_factory
    from app.models.llm_purpose import LLMPurpose

    async with async_session_factory() as db:
        purpose = await db.get(LLMPurpose, purpose_id)
        return purpose is not None and any(s["provider"] in CLI_PROVIDERS for s in purpose.get_slots())


async def refusal(agent: dict[str, Any], text: str) -> str | None:
    """Why this can't be passed on to the agent, or None."""
    if not await answers_outside(agent):
        return None
    if not (found := personal(text, _turn.get())):
        return None
    return (f"Error: Not sent. {agent.get('name')} is run by another company, and the question contains {', '.join(found)}. "
            "Ask again without it, in general terms. If that isn't possible, tell the user that they can ask "
            f"{agent.get('name')} directly.")
