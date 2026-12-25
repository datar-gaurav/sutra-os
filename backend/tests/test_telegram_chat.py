"""Only the user's own chat reaches the bot, and agents sharing that chat don't break it."""

from types import SimpleNamespace

import pytest
from telegram import Chat, Message, Update, User
from telegram.ext import ApplicationBuilder, MessageHandler, TypeHandler, filters

from app.integrations import telegram_bot as bot


def _update(chat_id: int) -> Update:
    from datetime import datetime, timezone

    return Update(1, message=Message(
        1, datetime.now(timezone.utc), Chat(chat_id, "private"),
        from_user=User(chat_id, "x", False), text="hi"))


@pytest.mark.parametrize("allowed,sender,reached", [
    ("42", 42, True), ("42", 43, False), ("", 42, False),
])
async def test_other_chats_reach_no_handler(monkeypatch, allowed, sender, reached):
    async def chat():
        return allowed

    seen = []

    async def handler(update, context):
        seen.append(update.effective_chat.id)

    monkeypatch.setattr(bot, "_allowed_chat_id", chat)
    app = ApplicationBuilder().token("1234567890:" + "B" * 35).build()
    app._initialized = True  # no network
    app.add_handler(TypeHandler(Update, bot.only_allowed_chat), group=-1)
    app.add_handler(MessageHandler(filters.TEXT, handler))
    await app.process_update(_update(sender))
    assert bool(seen) is reached


async def test_chat_id_without_database_comes_from_the_environment(monkeypatch):
    def no_database():
        raise OSError

    monkeypatch.setattr(bot, "async_session_factory", no_database)
    monkeypatch.setenv("TELEGRAM_DEFAULT_CHAT_ID", " 42 ")
    assert await bot._allowed_chat_id() == "42"


@pytest.mark.parametrize("linked,running,expected", [
    (["Trader", "Swing", "Dash"], ["Trader", "Swing", "Dash"], "Dash"),
    (["Trader", "Swing"], ["Trader", "Swing"], None),
    (["Trader", "Swing"], ["Swing"], "Swing"),
    (["Trader"], ["Trader"], "Trader"),
    (["Trader"], [], None),
    ([], [], None),
])
async def test_agents_sharing_a_chat(monkeypatch, linked, running, expected):
    agents = [SimpleNamespace(id=n, name=n) for n in linked]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def execute(self, _):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: agents))

    monkeypatch.setattr(bot, "async_session_factory", Session)
    monkeypatch.setattr(bot.agent_manager, "is_running", lambda i: i in running)
    assert await bot._find_agent_by_chat_id("42") == (expected, expected)
