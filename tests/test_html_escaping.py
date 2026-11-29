"""Regression tests: dynamic text in HTML messages must be escaped.

Production hit ``Bad Request: can't parse entities: Unsupported start tag ""
at byte offset 93`` when an admin's group title contained ``<``.  The admin
branch of ``start`` interpolates several dynamic values into a
``parse_mode="HTML"`` message; this module pins the escaping contract.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

models = importlib.import_module("interactive-bot.runtime.models")
context_mod = importlib.import_module("interactive-bot.runtime.context")
handlers = importlib.import_module("interactive-bot.handlers.user")
bot_api = importlib.import_module("interactive-bot.runtime.bot_api")

ADMIN_ID = 42
ADMIN_GROUP_ID = -1001234567890
CHAT_ID = 4242


class RecordingBot:
    def __init__(self, chat=None, get_chat_error=None):
        self.chat = chat
        self.get_chat_error = get_chat_error
        self.messages = []
        self.username = "unit_test_bot"

    async def get_chat(self, chat_id):
        if self.get_chat_error is not None:
            raise self.get_chat_error
        return self.chat

    async def send_message(self, *args, **kwargs):
        self.messages.append((args, kwargs))
        return SimpleNamespace(message_id=1)


def _event(first_name: str):
    user = models.UserIdentity(
        id=ADMIN_ID,
        first_name=first_name,
        last_name=None,
        username="tester",
        is_premium=False,
    )
    chat = models.Chat(id=CHAT_ID, type="private")
    message = models.MessageEvent(
        message_id=7, chat=chat, from_user=user, text="/start"
    )
    return models.UpdateEvent(update_id=1, kind="message", message=message)


def _context(bot) -> object:
    return context_mod.BotContext(bot=bot, job_queue=SimpleNamespace(), legacy_ptb=False)


@pytest.fixture(autouse=True)
def _admin_config(monkeypatch):
    monkeypatch.setattr(handlers, "admin_user_ids", [ADMIN_ID])
    monkeypatch.setattr(handlers, "admin_group_id", ADMIN_GROUP_ID)

    async def _noop(function, /, *args, **kwargs):
        return None

    monkeypatch.setattr(handlers, "run_db", _noop)


async def test_start_escapes_admin_group_title_in_html_message():
    bot = RecordingBot(chat=SimpleNamespace(type="supergroup", title="客服 <官方> 群"))

    await handlers.start(_event("管理员"), _context(bot))

    assert len(bot.messages) == 1
    kwargs = bot.messages[0][1]
    assert kwargs["parse_mode"] == "HTML"
    assert "客服 &lt;官方&gt; 群" in kwargs["text"]
    assert "<官方>" not in kwargs["text"]


async def test_start_escapes_admin_first_name_in_html_message():
    bot = RecordingBot(chat=SimpleNamespace(type="supergroup", title="正常群"))

    await handlers.start(_event("A <B>"), _context(bot))

    text = bot.messages[0][1]["text"]
    assert "A &lt;B&gt;" in text
    assert "<B>" not in text


async def test_start_escapes_error_detail_in_html_message():
    error = bot_api.BadRequest("Bad Request: chat <not> found")
    bot = RecordingBot(get_chat_error=error)

    await handlers.start(_event("管理员"), _context(bot))

    text = bot.messages[0][1]["text"]
    assert "chat &lt;not&gt; found" in text
    assert "<not>" not in text
