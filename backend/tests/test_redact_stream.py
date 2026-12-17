"""S3.1: credentials in text that arrives in pieces. No database."""

import logging
import random

import pytest

from app.core.logging_config import SecretRedactionFilter
from app.core.redact import StreamRedactor, redact_text
from tests.test_action_policy import SECRETS

# (text, the part that must never come out)
CASES = [(f"Use {s} now, please.", s) for s in SECRETS] + [
    ("DB_PASSWORD = \"hunter2222\" is set", "hunter2222"),
    ("password:\n  hunter2222\nnext", "hunter2222"),
    ("Authorization: Bearer abcDEF123456ghijkl ok", "abcDEF123456ghijkl"),
    ("see postgres://me:hunter2222@db/x for it", "hunter2222"),
    ("secret = api_key = hunter2222 end", "hunter2222"),
    ("key:\n-----BEGIN RSA PRIVATE KEY-----\nMIIabc def\nghi\n-----END RSA PRIVATE KEY-----\nbye", "MIIabc"),
    ("-----BEGIN PRIVATE KEY-----\nMIIabc never closed", "MIIabc"),
    ("これは鍵です" + SECRETS[0] + "です。次の文。", SECRETS[0]),
    ("api_key：これはpassword=hunter2222です", "hunter2222"),
]


def pieces(text, cuts):
    stream, out = StreamRedactor(), []
    at = 0
    for cut in [*sorted(cuts), len(text)]:
        out.append(stream.feed(text[at:cut]))
        at = cut
    return [*out, stream.finish()]


@pytest.mark.parametrize("text, secret", CASES)
def test_every_way_to_cut_in_three(text, secret):
    whole = redact_text(text)
    assert secret not in whole
    for a in range(len(text) + 1):
        for b in range(a, len(text) + 1, 1 if len(text) < 60 else 3):
            assert "".join(pieces(text, [a, b])) == whole, (text[:a], text[a:b])


@pytest.mark.parametrize("text, secret", CASES)
def test_one_character_at_a_time_shows_no_part_of_it(text, secret):
    out = pieces(text, range(1, len(text)))
    assert "".join(out) == redact_text(text)
    shown = ""
    for piece in out:  # what is stored at any moment
        shown += piece
        assert secret[:8] not in shown


def test_random_texts_and_cuts():
    rng = random.Random(7)
    parts = [*SECRETS, "password", "secret", "=", ":", " ", " ", "\n", "\"", "'", "-----BEGIN ", "PRIVATE KEY-----", "-----END ",
             "bearer", "basic", "hunter2222", "word", "です", "。", "sk-", "https://", "user:", "@host/", "-", "_", ".", ",", "eyJ", "é"]
    for _ in range(20_000):
        text = "".join(rng.choice(parts) for _ in range(rng.randint(1, 14)))
        cuts = [rng.randint(0, len(text)) for _ in range(rng.randint(0, 8))]
        assert "".join(pieces(text, cuts)) == redact_text(text), (text, sorted(cuts))


def test_ordinary_text_is_not_held_back_or_changed():
    for text in ("A basic understanding of secrets. The password is yours to choose: think well. Done. ", "今日は晴れです。明日は雨でしょう。"):
        assert redact_text(text) == text
        stream, held = StreamRedactor(), 0
        for i, c in enumerate(text, 1):
            stream.feed(c)
            held = max(held, len(stream._held))
        assert held <= 20 and not stream._held


def test_logs_hide_credentials_in_exceptions_too():
    secret = SECRETS[0]
    try:
        raise ValueError(f"refused: {secret}")
    except ValueError as e:
        import sys

        record = logging.LogRecord("x", logging.ERROR, "f", 1, "failed: %s", (e,), sys.exc_info())
    SecretRedactionFilter().filter(record)
    assert secret not in logging.Formatter().format(record)


def test_a_token_inside_an_address_stays_out_of_the_log():
    import logging

    import httpx

    from app.core.logging_config import SecretRedactionFilter

    token = "1234567890:" + "AAFh" * 8
    url = httpx.URL(f"https://api.telegram.org/bot{token}/getMe")
    for args in ((url, 200), (str(url), 200)):
        record = logging.LogRecord("httpx", logging.INFO, "", 0, 'HTTP Request: POST %s "%d"', args, None)
        SecretRedactionFilter().filter(record)
        assert token not in record.getMessage() and "/getMe" in record.getMessage() and "200" in record.getMessage()
