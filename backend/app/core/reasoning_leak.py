"""Keep a model's own reasoning out of a reply.

Some local models, with thinking switched off, still write their reasoning into the answer:

    The user is asking in Marathi: "Which sweet does my sister like?"
    Looking at the memories:
    - "..." - This says ...
    So the answer is that she likes peda. Let me answer in Marathi
    <the actual answer>

This removes such an opening, and nothing else. A reply that doesn't begin like a transcript of reasoning is
never touched, and if nothing but reasoning would be left, the reply is kept as it is. For a streamed reply,
``LeakFilter`` holds back the first words until it knows which kind it is; a normal reply then flows at once,
and only a reply that does begin with reasoning waits until its end.
"""

from __future__ import annotations

import re

_OPENING = re.compile(
    r"^\s*(?:the user (?:is|has|wants|asked|asks|said|says|writes|wrote|seems|would)\b"
    r"|looking at (?:the|my|these|this)\b"
    r"|(?:okay|ok|alright),? (?:so )?(?:the user|let me|i )"
    r"|so,? the (?:answer|user)\b"
    r"|i should (?:not |also )?(?:mention|answer|respond|reply|use|check|note)\b"
    r"|i need to (?:answer|respond|reply|check|look|figure)\b"
    r"|let me (?:answer|respond|reply|look at|think|figure|analy[sz]e|check the memor)\b"
    r"|this (?:says|doesn't mention|does not mention|memory|is a question)\b)",
    re.IGNORECASE,
)
# Lines inside a reasoning opening: more of the same, quotes of memories, bullets, blank lines.
_REASONING_LINE = re.compile(
    r"^\s*$|^\s*[-*•]\s+[\"“'(]|^\s*[-*•]\s+.*\((?:eval|memory|saved|core)\b|"
    + _OPENING.pattern.removeprefix("^\\s*"),
    re.IGNORECASE,
)
_HOLD = 28  # characters to see before deciding: every opening above shows itself within them


def starts_with_reasoning(text: str) -> bool:
    return bool(_OPENING.match(text))


def strip(text: str) -> str:
    """``text`` without a reasoning opening; unchanged if it has none or would be left empty."""
    if not _OPENING.match(text):
        return text
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if not _REASONING_LINE.match(line):
            dropped = [x for x in lines[:i] if x.strip()]
            rest = "\n".join(lines[i:]).strip()
            # one such line may be a real answer ("The user has to restart the app."); a transcript has several
            return rest if len(dropped) >= 2 and rest else text
    return text


class LeakFilter:
    """Feed streamed text with ``feed``; call ``finish`` at the end. What comes out is what may be shown."""

    def __init__(self) -> None:
        self._buffer, self._mode = "", None  # None: still deciding; "pass" or "hold"
        self.removed = False

    def feed(self, text: str) -> str:
        if self._mode == "pass":
            return text
        self._buffer += text
        if self._mode is None:
            if len(self._buffer) < _HOLD and "\n" not in self._buffer:
                return ""
            self._mode = "hold" if starts_with_reasoning(self._buffer) else "pass"
            if self._mode == "pass":
                out, self._buffer = self._buffer, ""
                return out
        return ""

    def settle(self) -> str:
        """The model's message or a tool call has begun: nothing more will come to decide on. Releases a short
        message at once (\"I'll check that.\" before a slow tool) unless it is a reasoning opening."""
        if self._mode is not None:
            return ""
        self._mode = "hold" if starts_with_reasoning(self._buffer) else "pass"
        if self._mode == "pass":
            out, self._buffer = self._buffer, ""
            return out
        return ""

    def finish(self) -> str:
        buffered, self._buffer = self._buffer, ""
        if self._mode == "hold":
            cleaned = strip(buffered)
            self.removed = cleaned != buffered
            return cleaned
        return buffered
