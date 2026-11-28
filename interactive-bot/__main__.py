"""Production entry point for the PTB-free Telegram runtime.

The old PTB application lived in this module during the transition.  It is
intentionally gone now: production installs the runtime in
``interactive_bot.runtime.runner`` and never imports ``telegram`` or
``telegram.ext``.  The small compatibility helpers below only coerce legacy
test doubles (or an old release's update objects) into the runtime model; they
do not import PTB.
"""

from __future__ import annotations

import os

from db import repository  # noqa: F401 - legacy tests patch this module attribute
from db.database import init_db

from . import (
    disable_captcha,
    is_delete_topic_as_ban_forever,
    is_delete_user_messages,
    message_interval,
)
from .handlers import user as business
from .runtime.context import BotContext
from .runtime.models import (
    CallbackEvent,
    Chat,
    Entity,
    MessageEvent,
    UpdateEvent,
    UserIdentity,
)
from .runtime.runner import run_bot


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


def event_from_ptb(update) -> UpdateEvent:
    """Coerce a legacy update-shaped object (or return a runtime event)."""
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
    """Coerce a legacy context-shaped object into the runtime context."""
    if isinstance(context, BotContext):
        return context
    return BotContext(
        bot=getattr(context, "bot", None),
        job_queue=getattr(context, "job_queue", None),
        job=getattr(context, "job", None),
        application=getattr(context, "application", None),
        legacy_ptb=True,
    )


# Direct re-exports kept for the compatibility contract in
# tests/test_p2_improvements.py; the business functions coerce legacy objects.
start = business.start
check_human = business.check_human
callback_query_vcode = business.callback_query_vcode
send_contact_card = business.send_contact_card
broadcast = business.broadcast
_broadcast = business._broadcast
_send_media_group_later = business._send_media_group_later
_cleanup_job = business._cleanup_job


async def forwarding_message_u2a(update, context) -> None:
    business.is_delete_topic_as_ban_forever = is_delete_topic_as_ban_forever
    business.disable_captcha = disable_captcha
    business.message_interval = message_interval
    await business.forwarding_message_u2a(event_from_ptb(update), _context_from_ptb(context))


async def forwarding_message_a2u(update, context) -> None:
    await business.forwarding_message_a2u(event_from_ptb(update), _context_from_ptb(context))


async def clear(update, context) -> None:
    business.is_delete_user_messages = is_delete_user_messages
    await business.clear(event_from_ptb(update), _context_from_ptb(context))


# Idempotent schema creation for fresh installs; existing databases are
# upgraded by the migrations under db/migrations/ during deployment.
init_db()


if __name__ == "__main__":
    raise SystemExit(run_bot())
