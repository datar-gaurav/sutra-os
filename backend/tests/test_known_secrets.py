"""Credentials stay out of logs, stored text and traces, also those that look like nothing in particular."""

import io
import logging

import pytest

from app.core import redact as r
from app.core.logging_config import SecretRedactionFilter, hide_credentials
from tests.test_redact_stream import pieces

PLAIN = "0f3a9c5e7b1d2468ace013579bdf"  # no prefix, as Todoist's or a bridge's


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(r, "_known", set())
    monkeypatch.setattr(r, "_known_pattern", None)


def test_a_known_value_is_hidden_everywhere():
    assert PLAIN in r.redact_text(f"the value {PLAIN} here")
    r.know(PLAIN)
    for text in (f"the value {PLAIN} here", f"https://x.test/{PLAIN}/get?a=1", f"({PLAIN})", f"a{PLAIN}b"):
        assert PLAIN not in r.redact_text(text)
        for cut in range(len(text)):
            assert "".join(pieces(text, [cut])) == r.redact_text(text)


@pytest.mark.parametrize("value", ["", None, "short", "http://localhost:8080/v1/long", "two words of text"])
def test_ordinary_values_arent_credentials(value):
    r.know(value)
    assert r._known_pattern is None


def test_settings_are_known(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "fleet_worker_token", PLAIN)
    r.know_settings()
    assert PLAIN in r._known and settings.whatsapp_verify_token not in r._known


def test_a_provider_key_is_known(monkeypatch):
    from app.core.llm_registry import LLMRegistry

    LLMRegistry().register_provider(name="X", provider_type="openai_compatible", api_key=PLAIN, base_url="http://127.0.0.1:1")
    assert PLAIN in r._known


@pytest.mark.parametrize("key", ["pplx-" + "a1" * 20, "ntn_" + "b2" * 20, "GOCSPX-" + "c3" * 14, "sk-ant-api03-" + "d4" * 20,
                                 "gsk_" + "e5" * 26, "1234567890:AA" + "f6" * 17, "ghp_" + "a7" * 18])
def test_the_usual_shapes(key):
    for text in (f"used {key}, failed", f"x-api-key: {key}", f"https://api.test/v1/{key}/x"):
        assert key not in r.redact_text(text)


def test_the_workers_log():
    out = io.StringIO()
    logger = logging.Logger("worker")
    logger.addHandler(logging.StreamHandler(out))
    hide_credentials(logger)
    hide_credentials(logger)
    r.know(PLAIN)
    logger.info("calling %s with %s", "x", PLAIN)
    try:
        raise ValueError(f"token {PLAIN} refused")
    except ValueError:
        logger.exception("failed")
    assert PLAIN not in out.getvalue() and r.HIDDEN in out.getvalue()
    assert sum(isinstance(f, SecretRedactionFilter) for f in logger.handlers[0].filters) == 1


def test_celery_uses_it():
    from celery.signals import after_setup_logger, after_setup_task_logger

    import app.worker  # noqa: F401

    for signal in (after_setup_logger, after_setup_task_logger):
        assert any("_hide_credentials" in str(getattr(ref, "__name__", ref)) or "_hide_credentials" in repr(ref() if callable(ref) else ref)
                   for _, ref in signal.receivers)
