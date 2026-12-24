"""A bot token that became known isn't used again, and a new one works without another change."""

import hashlib

import pytest

from app.config import settings
from app.integrations import telegram_bot as bot

OLD, NEW = "1234567890:" + "A" * 35, "1234567890:" + "B" * 35


@pytest.mark.parametrize("token,works", [(OLD, False), (OLD + "\n", False), (NEW, True), ("", False)])
async def test_only_the_known_token_is_off(monkeypatch, caplog, token, works):
    monkeypatch.setattr(settings, "telegram_blocked_tokens", "ff, " + hashlib.sha256(OLD.encode()).hexdigest().upper())
    monkeypatch.setattr(settings, "telegram_bot_token", token)

    def no_database():
        raise OSError

    monkeypatch.setattr("app.db.session.async_session_factory", no_database)
    assert bool(await bot.get_telegram_bot_token()) is works
    assert OLD not in caplog.text


async def test_nothing_is_built_or_sent_with_it(monkeypatch):
    async def off():
        return bot._usable(OLD)

    monkeypatch.setattr(settings, "telegram_blocked_tokens", hashlib.sha256(OLD.encode()).hexdigest())
    monkeypatch.setattr(bot, "get_telegram_bot_token", off)
    monkeypatch.setattr(bot, "_application", None)
    monkeypatch.setattr(bot, "ApplicationBuilder", lambda: pytest.fail("built"))
    monkeypatch.setattr("telegram.Bot", lambda **_: pytest.fail("sent"))
    await bot.start_telegram_bot()
    await bot.send_telegram_message("1", "x")
