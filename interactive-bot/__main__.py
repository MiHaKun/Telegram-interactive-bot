"""Legacy PTB entry point and adapters for the shared business handlers.

New deployments use :mod:`interactive_bot.runtime.runner`; this module keeps the
existing PTB entry alive during the transition so the old release can be used
for rollback without copying business logic.
"""

from __future__ import annotations

import os
from datetime import time as time_of_day

from telegram import Update
from telegram.error import BadRequest as PTBBadRequest
from telegram.error import Forbidden as PTBForbidden
from telegram.error import InvalidToken as PTBInvalidToken
from telegram.error import RetryAfter as PTBRetryAfter
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from db import repository  # noqa: F401 - legacy tests patch this module attribute
from db.database import init_db

from . import (
    admin_group_id,
    bot_token,
    disable_captcha,
    is_delete_topic_as_ban_forever,
    is_delete_user_messages,
    message_interval,
)
from .handlers import user as business
from .runtime import bot_api
from .runtime.context import BotContext
from .runtime.models import (
    CallbackEvent,
    Chat,
    Entity,
    MessageEvent,
    UpdateEvent,
    UserIdentity,
)
from .services.cleanup import enabled as cleanup_enabled
from .services.task_scheduler import TaskScheduler


def allowed_updates() -> list[str]:
    return ["message", "callback_query"]


def http_settings() -> dict:
    def integer(name, default):
        try:
            return int(os.getenv(name, str(default)))
        except ValueError:
            return default

    return {
        "connection_pool_size": integer("HTTP_POOL_SIZE", 8),
        "pool_timeout": integer("HTTP_POOL_TIMEOUT", 5),
        "connect_timeout": integer("HTTP_CONNECT_TIMEOUT", 5),
        "read_timeout": integer("HTTP_READ_TIMEOUT", 10),
        "write_timeout": integer("HTTP_WRITE_TIMEOUT", 20),
    }


class PTBBotPort:
    """Adapt a PTB ``Bot`` to the transport-neutral :class:`BotPort`."""

    def __init__(self, bot) -> None:
        self._bot = bot

    @property
    def username(self):
        return getattr(self._bot, "username", None)

    async def _invoke(self, method: str, *args, **kwargs):
        try:
            return await getattr(self._bot, method)(*args, **kwargs)
        except PTBRetryAfter as error:
            delay = error.retry_after
            raise bot_api.RateLimited(
                delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
            ) from None
        except PTBBadRequest as error:
            raise bot_api.BadRequest(str(error)) from None
        except PTBForbidden as error:
            raise bot_api.AuthError(str(error)) from None
        except PTBInvalidToken as error:
            raise bot_api.AuthError(str(error)) from None

    async def send_message(self, *args, **kwargs):
        message_thread_id = kwargs.pop("message_thread_id", None)
        parse_mode = kwargs.pop("parse_mode", None)
        reply_markup = kwargs.pop("reply_markup", None)
        if message_thread_id is not None:
            kwargs["message_thread_id"] = message_thread_id
        if parse_mode is not None:
            kwargs["parse_mode"] = parse_mode
        if reply_markup is not None:
            from telegram import InlineKeyboardButton as TGButton
            from telegram import InlineKeyboardMarkup as TGMarkup

            rows = [
                [
                    TGButton(text=button.text, url=button.url, callback_data=button.callback_data)
                    for button in row
                ]
                for row in reply_markup.rows
            ]
            kwargs["reply_markup"] = TGMarkup(rows)
        return await self._invoke("send_message", *args, **kwargs)

    async def send_photo(
        self,
        chat_id,
        photo,
        caption=None,
        *,
        message_thread_id=None,
        parse_mode=None,
        reply_markup=None,
    ):
        kwargs = {}
        if caption is not None:
            kwargs["caption"] = caption
        if message_thread_id is not None:
            kwargs["message_thread_id"] = message_thread_id
        if parse_mode is not None:
            kwargs["parse_mode"] = parse_mode
        if reply_markup is not None:
            from telegram import InlineKeyboardButton as TGButton
            from telegram import InlineKeyboardMarkup as TGMarkup

            rows = [
                [
                    TGButton(text=button.text, url=button.url, callback_data=button.callback_data)
                    for button in row
                ]
                for row in reply_markup.rows
            ]
            kwargs["reply_markup"] = TGMarkup(rows)
        return await self._invoke("send_photo", chat_id, str(photo), **kwargs)

    async def send_contact(
        self,
        chat_id,
        *,
        phone_number,
        first_name,
        last_name=None,
        message_thread_id=None,
        reply_markup=None,
    ):
        kwargs = {
            "phone_number": phone_number,
            "first_name": first_name,
        }
        if last_name is not None:
            kwargs["last_name"] = last_name
        if message_thread_id is not None:
            kwargs["message_thread_id"] = message_thread_id
        if reply_markup is not None:
            from telegram import InlineKeyboardButton as TGButton
            from telegram import InlineKeyboardMarkup as TGMarkup

            rows = [
                [
                    TGButton(text=button.text, url=button.url, callback_data=button.callback_data)
                    for button in row
                ]
                for row in reply_markup.rows
            ]
            kwargs["reply_markup"] = TGMarkup(rows)
        return await self._invoke("send_contact", chat_id, **kwargs)

    async def copy_message(
        self,
        chat_id,
        from_chat_id,
        message_id,
        *,
        message_thread_id=None,
        reply_to_message_id=None,
    ):
        kwargs = {}
        if message_thread_id is not None:
            kwargs["message_thread_id"] = message_thread_id
        if reply_to_message_id is not None:
            kwargs["reply_to_message_id"] = reply_to_message_id
        return await self._invoke(
            "copy_message", chat_id=chat_id, from_chat_id=from_chat_id, message_id=message_id, **kwargs
        )

    async def copy_messages(
        self,
        chat_id,
        from_chat_id,
        message_ids,
        *,
        message_thread_id=None,
    ):
        kwargs = {}
        if message_thread_id is not None:
            kwargs["message_thread_id"] = message_thread_id
        return list(
            await self._invoke(
                "copy_messages",
                chat_id=chat_id,
                from_chat_id=from_chat_id,
                message_ids=list(message_ids),
                **kwargs,
            )
        )

    async def create_forum_topic(self, chat_id, name):
        return await self._invoke("create_forum_topic", chat_id, name=name)

    async def delete_forum_topic(self, chat_id, message_thread_id):
        return await self._invoke(
            "delete_forum_topic", chat_id=chat_id, message_thread_id=message_thread_id
        )

    async def delete_messages(self, chat_id, message_ids):
        return await self._invoke("delete_messages", chat_id, list(message_ids))

    async def delete_message(self, chat_id, message_id):
        return await self._invoke("delete_message", chat_id, message_id)

    async def get_user_profile_photos(self, user_id):
        return await self._invoke("get_user_profile_photos", user_id)

    async def get_chat(self, chat_id):
        return await self._invoke("get_chat", chat_id)

    async def answer_callback_query(self, callback_query_id, text=None):
        return await self._invoke("answer_callback_query", callback_query_id, text=text)

    async def ban_chat_member(self, chat_id, user_id, until_date=None):
        return await self._invoke(
            "ban_chat_member", chat_id, user_id, until_date=until_date
        )


def _user_identity(user) -> UserIdentity | None:
    if user is None:
        return None
    return UserIdentity(
        id=int(user.id),
        first_name=getattr(user, "first_name", None),
        last_name=getattr(user, "last_name", None),
        username=getattr(user, "username", None),
        is_premium=getattr(user, "is_premium", None),
    )


def _chat(chat) -> Chat:
    return Chat(
        id=int(chat.id),
        type=str(getattr(chat, "type", "") or ""),
        title=getattr(chat, "title", None),
        username=getattr(chat, "username", None),
        first_name=getattr(chat, "first_name", None),
        is_forum=bool(getattr(chat, "is_forum", False)),
    )


def _entities(value) -> tuple:
    if not value:
        return ()
    return tuple(
        Entity(type=entity.type, offset=int(entity.offset), length=int(entity.length))
        for entity in value
    )


def _message_from_ptb(message) -> MessageEvent:
    reply = getattr(message, "reply_to_message", None)
    created = getattr(message, "forum_topic_created", None)
    created_name = getattr(created, "name", None) if created is not None else None
    return MessageEvent(
        message_id=int(message.message_id),
        chat=_chat(message.chat),
        from_user=_user_identity(getattr(message, "from_user", None)),
        date=getattr(message, "date", None),
        text=getattr(message, "text", None),
        caption=getattr(message, "caption", None),
        entities=_entities(getattr(message, "entities", None)),
        caption_entities=_entities(getattr(message, "caption_entities", None)),
        message_thread_id=getattr(message, "message_thread_id", None),
        reply_to_message_id=getattr(reply, "message_id", None) if reply is not None else None,
        media_group_id=getattr(message, "media_group_id", None),
        forum_topic_created=created_name,
        forum_topic_closed=getattr(message, "forum_topic_closed", None) is not None,
        forum_topic_reopened=getattr(message, "forum_topic_reopened", None) is not None,
    )


def event_from_ptb(update: Update) -> UpdateEvent:
    if isinstance(update, UpdateEvent):
        return update
    if getattr(update, "message", None) is not None:
        return UpdateEvent(
            update_id=int(update.update_id),
            kind="message",
            message=_message_from_ptb(update.message),
        )
    query = getattr(update, "callback_query", None)
    if query is not None:
        message = (
            _message_from_ptb(query.message)
            if getattr(query, "message", None) is not None
            else None
        )
        return UpdateEvent(
            update_id=int(update.update_id),
            kind="callback_query",
            callback_query=CallbackEvent(
                id=str(query.id),
                from_user=_user_identity(getattr(query, "from_user", None)),
                message=message,
                data=getattr(query, "data", None),
                chat_instance=getattr(query, "chat_instance", None),
            ),
        )
    return UpdateEvent(update_id=int(update.update_id), kind="unknown")


def _context_from_ptb(context) -> BotContext:
    return BotContext(
        bot=PTBBotPort(context.bot),
        job_queue=context.job_queue,
        job=getattr(context, "job", None),
        application=getattr(context, "application", None),
        legacy_ptb=True,
    )


# These three handlers are kept as direct re-exports for the compatibility
# contract asserted by tests/test_p2_improvements.py; the business functions
# accept legacy Update/Context objects through their coercion helpers.
start = business.start
check_human = business.check_human
callback_query_vcode = business.callback_query_vcode


async def send_contact_card(chat_id, message_thread_id, user, update, context) -> None:
    await business.send_contact_card(
        _context_from_ptb(context), chat_id, message_thread_id, _user_identity(user)
    )


async def forwarding_message_u2a(update: Update, context) -> None:
    business.is_delete_topic_as_ban_forever = is_delete_topic_as_ban_forever
    business.disable_captcha = disable_captcha
    business.message_interval = message_interval
    await business.forwarding_message_u2a(event_from_ptb(update), _context_from_ptb(context))


async def forwarding_message_a2u(update: Update, context) -> None:
    await business.forwarding_message_a2u(event_from_ptb(update), _context_from_ptb(context))


async def clear(update: Update, context) -> None:
    business.is_delete_user_messages = is_delete_user_messages
    await business.clear(event_from_ptb(update), _context_from_ptb(context))


async def broadcast(update: Update, context) -> None:
    await business.broadcast(event_from_ptb(update), _context_from_ptb(context))


async def _broadcast(context) -> None:
    await business._broadcast(_context_from_ptb(context))


async def _send_media_group_later(context) -> None:
    await business._send_media_group_later(_context_from_ptb(context))


async def _cleanup_job(context) -> None:
    await business._cleanup_job(_context_from_ptb(context))


# Idempotent schema creation for fresh installs; existing databases are
# upgraded by the migrations under db/migrations/ during deployment.
init_db()


if __name__ == "__main__":
    if os.getenv("BOT_RUNTIME", "").strip().lower() == "lite":
        from .runtime.runner import run_bot

        raise SystemExit(run_bot())

    http = http_settings()
    builder = (
        ApplicationBuilder()
        .token(bot_token)
        .connection_pool_size(http["connection_pool_size"])
        .pool_timeout(http["pool_timeout"])
        .connect_timeout(http["connect_timeout"])
        .read_timeout(http["read_timeout"])
        .write_timeout(http["write_timeout"])
        .job_queue(TaskScheduler())
    )
    application = builder.build()
    if cleanup_enabled():
        application.job_queue.run_daily(_cleanup_job, time=time_of_day(hour=3, minute=0))

    application.add_handler(CommandHandler("start", start, filters.ChatType.PRIVATE))
    application.add_handler(
        MessageHandler(
            ~filters.COMMAND & filters.ChatType.PRIVATE, forwarding_message_u2a
        )
    )
    application.add_handler(
        MessageHandler(
            ~filters.COMMAND & filters.Chat([admin_group_id]), forwarding_message_a2u
        )
    )
    application.add_handler(
        CommandHandler("clear", clear, filters.Chat([admin_group_id]))
    )
    application.add_handler(
        CommandHandler("broadcast", broadcast, filters.Chat([admin_group_id]))
    )
    application.add_handler(
        CallbackQueryHandler(callback_query_vcode, pattern="^vcode_")
    )
    application.run_polling(allowed_updates=allowed_updates())
