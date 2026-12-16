"""Removes credentials from text that is stored or shown for information.

What a tool receives is never changed, and neither is what an approval's digest covers.
"""

from __future__ import annotations

import re
from typing import Any

HIDDEN = "[hidden]"

_PATTERNS = [re.compile(p, re.S) for p in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
    r"\bsk-[A-Za-z0-9_-]{16,}", r"\bgh[pousr]_[A-Za-z0-9]{20,}", r"\bgithub_pat_[A-Za-z0-9_]{20,}",
    r"\bglpat-[A-Za-z0-9_-]{16,}", r"\bxox[abposr]-[A-Za-z0-9-]{10,}", r"\bxapp-[A-Za-z0-9-]{10,}",
    r"\bAKIA[0-9A-Z]{16}\b", r"\bAIza[A-Za-z0-9_-]{30,}", r"\bgsk_[A-Za-z0-9]{20,}", r"\bnvapi-[A-Za-z0-9_-]{20,}",
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}",
)]
_HEADER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}")
_PAIR = re.compile(
    r"(?i)(\b[\w-]*(?:password|passwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token|access[_-]?token|private[_-]?key)"
    r"[\w-]*[\"']?\s*[:=]\s*[\"']?)([^\s\"',;}]{4,})")
_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@]*:)[^@\s/]+@")
_KEY = re.compile(r"(?i)(password|passwd|secret|api[_-]?key|access[_-]?key|token|private[_-]?key|credential|authorization)")


def redact_text(text: str) -> str:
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
