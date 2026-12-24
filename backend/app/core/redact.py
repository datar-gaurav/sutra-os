"""Removes credentials from text that is stored or shown for information.

What a tool receives is never changed, and neither is what an approval's digest covers.
"""

from __future__ import annotations

import re
from typing import Any

HIDDEN = "[hidden]"

_PATTERNS = [re.compile(p, re.S) for p in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}", r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{20,}", r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}",
    r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{16,}", r"(?<![A-Za-z0-9])xox[abposr]-[A-Za-z0-9-]{10,}", r"(?<![A-Za-z0-9])xapp-[A-Za-z0-9-]{10,}",
    r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])", r"(?<![A-Za-z0-9])AIza[A-Za-z0-9_-]{30,}", r"(?<![A-Za-z0-9])gsk_[A-Za-z0-9]{20,}", r"(?<![A-Za-z0-9])nvapi-[A-Za-z0-9_-]{20,}",
    r"(?<![A-Za-z0-9])(?:pplx|ntn|secret|GOCSPX)[_-][A-Za-z0-9_-]{24,}", r"(?<![A-Za-z0-9])SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}",
    r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", r"(?<![A-Za-z0-9])\d{8,10}:AA[A-Za-z0-9_-]{30,}",
)]
# A digit, "=" or a capital inside the word, so that "basic understanding" stays.
_HEADER = re.compile(r"(?<![A-Za-z0-9])((?i:bearer|basic))\s+(?=[A-Za-z0-9._~+/-]*(?:[0-9=]|[a-z][A-Z]))[A-Za-z0-9._~+/=-]{12,}")
_NAME = r"(?:password|passwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token|access[_-]?token|private[_-]?key)"
# Repeated, because in "secret = api_key = x" the value is x.
_PAIR = re.compile(r"(?i)(\b(?:[\w-]*" + _NAME + r"[\w-]*[\"']?\s*[:=]\s*[\"']?)+)([^\s\"',;}]{4,})")
_URL = re.compile(r"(?i)(?<![A-Za-z0-9])([a-z][a-z0-9+.-]*://[^/\s:@]*:)[^@\s/]+@")
_KEY = re.compile(r"(?i)(password|passwd|secret|api[_-]?key|access[_-]?key|token|private[_-]?key|credential|authorization)")


_known: set[str] = set()
_known_pattern: re.Pattern[str] | None = None


def know(*values: str | None) -> None:
    """These exact values are credentials, whatever they look like. Kept in memory only."""
    global _known_pattern
    # In pieces of a text, a credential is found because no space is in it.
    new = {v.strip() for v in values if v and len(v.strip()) >= 12 and v.isascii() and not re.search(r"\s|^[a-z+]+://", v.strip())}
    if new - _known:
        _known.update(new)
        _known_pattern = re.compile("|".join(re.escape(v) for v in sorted(_known, key=len, reverse=True)))


def know_settings() -> None:
    from app.config import settings

    secret = re.compile(r"(?:_key|_token|_secret|password|^signal_key_git|^signal_key_cadence)$")
    know(*(v for k, v in settings.model_dump().items()
           if isinstance(v, str) and secret.search(k) and k != "whatsapp_verify_token"))


def redact_text(text: str) -> str:
    if _known_pattern:
        text = _known_pattern.sub(HIDDEN, text)
    for pattern in _PATTERNS:
        text = pattern.sub(HIDDEN, text)
    text = _HEADER.sub(lambda m: f"{m[1]} {HIDDEN}", text)
    text = _URL.sub(lambda m: f"{m[1]}{HIDDEN}@", text)
    return _PAIR.sub(lambda m: m[0] if m[2].startswith(HIDDEN[:5]) else m[1] + HIDDEN, text)


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: HIDDEN if isinstance(k, str) and _KEY.search(k) and isinstance(v, str) and v else redact(v)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


# ── Text that arrives in pieces ──────────────────────────────────────────────

_BEGIN, _END = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
_BEGINNING = re.compile(r"-----BEGIN [A-Z ]*$")
_NAMED = re.compile(r"(?i)" + _NAME)
# Ends with something whose value may come next, after the space.
_OPEN = re.compile(r"(?i)(?:(?<![A-Za-z0-9])(?:bearer|basic)\s+|" + _NAME + r"[\w-]*[\"']?\s*(?:[:=]\s*)?)$")


class StreamRedactor:
    """``redact_text`` for a text that comes in pieces cut anywhere.

    Holds back the end of the text while it could still be, or become, part of a
    credential. The pieces it returns joined are the same as redacting the whole.
    """

    def __init__(self):
        self._held = ""

    def feed(self, piece: str) -> str:
        self._held += piece
        cut = self._safe(self._held)
        out, self._held = self._held[:cut], self._held[cut:]
        return redact_text(out)

    def finish(self) -> str:
        """Nothing more comes."""
        out, self._held = self._held, ""
        return redact_text(out)

    @staticmethod
    def _word(text: str, at: int) -> int:
        while at > 0 and not text[at - 1].isspace():
            at -= 1
        return at

    @classmethod
    def _safe(cls, text: str) -> int:
        """Up to where the text can be judged without knowing what follows."""
        cut = cls._word(text, len(text))
        word = text[cut:]
        if not word.isascii() and not re.search(r"[:=]|---", word) and not _NAMED.search(word) and not _OPEN.search(text[:cut]):
            # Languages without spaces: credentials are ASCII, so one can't go on across another letter.
            cut += max(i for i, c in enumerate(word) if not c.isascii()) + 1
        while True:
            before, at = cut, 0
            while begin := _BEGIN.search(text, at):
                end = _END.search(text, begin.end())
                if end is None or begin.start() < cut < end.end():
                    cut = min(cut, cls._word(text, begin.start()))
                if end is None:
                    break
                at = end.end()
            for opened in (_BEGINNING.search(text[:cut]), _OPEN.search(text[:cut])):
                if opened:
                    cut = min(cut, cls._word(text, opened.start()))
            if cut == before:
                return cut
