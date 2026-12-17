"""Structured logging configuration with correlation ID injection."""

import logging
import re

from app.core.redact import know_settings, redact_text
from app.middleware.correlation import get_request_id

# Patterns that look like secrets — matched case-insensitively against log messages.
_SECRET_PATTERNS = [
    re.compile(r"(sk-sutra_)[a-zA-Z0-9]{8,}", re.IGNORECASE),
    re.compile(r"(/bot)\d{5,}:[A-Za-z0-9_-]{20,}"),  # Telegram has the token in its addresses
    re.compile(r"(Bearer\s+)[a-zA-Z0-9\-_.]+", re.IGNORECASE),
    re.compile(r"((?:api[_-]?key|secret[_-]?key|token|password|encryption[_-]?key)\s*[=:]\s*)\S+", re.IGNORECASE),
]


def _redact(message: str) -> str:
    message = redact_text(message)
    for pattern in _SECRET_PATTERNS:
        message = pattern.sub(lambda m: m.group(1) + "***REDACTED***", message)
    return message


class CorrelationFilter(logging.Filter):
    """Injects the current request ID into every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_request_id() or "-"
        return True


def _argument(value: object) -> object:
    """Also things that are no text but print as some, such as the address that httpx logs. Numbers stay for %d."""
    return value if value is None or isinstance(value, (int, float)) else _redact(str(value))


class SecretRedactionFilter(logging.Filter):
    """Redacts common secret patterns from log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: _argument(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(_argument(a) for a in record.args)
        if record.exc_info and not record.exc_text:
            record.exc_text = _redact(logging.Formatter().formatException(record.exc_info))  # formatters reuse it
        return True


def hide_credentials(logger: logging.Logger) -> None:
    """For a logger that somebody else set up, such as Celery's."""
    know_settings()
    for handler in logger.handlers:
        if not any(isinstance(f, SecretRedactionFilter) for f in handler.filters):
            handler.addFilter(SecretRedactionFilter())


def configure_logging(debug: bool = False) -> None:
    """
    Replace basicConfig with structured logging that includes request IDs.
    Call this once at application startup.
    """
    know_settings()
    fmt = "%(asctime)s | %(levelname)-8s | %(name)s | rid=%(request_id)s | %(message)s"
    level = logging.DEBUG if debug else logging.INFO

    # Apply filter + formatter to the root handler
    root = logging.getLogger()
    root.setLevel(level)

    # Remove existing handlers to avoid duplicate output
    for h in root.handlers[:]:
        root.removeHandler(h)

    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(fmt))
    handler.addFilter(CorrelationFilter())
    handler.addFilter(SecretRedactionFilter())
    root.addHandler(handler)
