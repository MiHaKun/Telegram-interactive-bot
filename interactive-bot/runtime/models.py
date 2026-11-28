"""Minimal Telegram Update data model.

Only fields the bot actually uses are decoded.  In particular, a replied-to
message is reduced to its ``message_id``; the full nested object is never kept
alive in memory.
"""

from __future__ import annotations

import html
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


class InvalidUpdate(ValueError):
    """The raw update object cannot be decoded safely."""


@dataclass(slots=True, frozen=True)
class Entity:
    type: str
    offset: int
    length: int


@dataclass(slots=True, frozen=True)
class UserIdentity:
    id: int
    first_name: str | None = None
    last_name: str | None = None
    username: str | None = None
    is_premium: bool | None = None

    @property
    def full_name(self) -> str:
        return " ".join(part for part in (self.first_name, self.last_name) if part)


@dataclass(slots=True, frozen=True)
class Chat:
    id: int
    type: str
    title: str | None = None
    username: str | None = None
    first_name: str | None = None
    is_forum: bool = False


@dataclass(slots=True)
class MessageEvent:
    message_id: int
    chat: Chat
    from_user: UserIdentity | None
    date: int | None = None
    text: str | None = None
    caption: str | None = None
    entities: tuple[Entity, ...] = ()
    caption_entities: tuple[Entity, ...] = ()
    message_thread_id: int | None = None
    reply_to_message_id: int | None = None
    media_group_id: str | None = None
    forum_topic_created: str | None = None
    forum_topic_closed: bool = False
    forum_topic_reopened: bool = False

    @property
    def caption_html(self) -> str | None:
        """HTML-escaped caption, matching the value media-group rows persist.

        Entity markup is intentionally not reconstructed here: the value is
        only stored for diagnostics and never sent back to Telegram.
        """
        if self.caption is None:
            return None
        return html.escape(self.caption, quote=False)


@dataclass(slots=True)
class CallbackEvent:
    id: str
    from_user: UserIdentity | None
    message: MessageEvent | None = None
    data: str | None = None
    chat_instance: str | None = None


@dataclass(slots=True)
class UpdateEvent:
    update_id: int
    kind: str = "unknown"
    message: MessageEvent | None = None
    callback_query: CallbackEvent | None = None

    @property
    def effective_user(self) -> UserIdentity | None:
        if self.message is not None:
            return self.message.from_user
        if self.callback_query is not None:
            return self.callback_query.from_user
        return None

    @property
    def effective_chat(self) -> Chat | None:
        if self.message is not None:
            return self.message.chat
        if self.callback_query is not None and self.callback_query.message is not None:
            return self.callback_query.message.chat
        return None

    @property
    def effective_message(self) -> MessageEvent | None:
        if self.message is not None:
            return self.message
        if self.callback_query is not None:
            return self.callback_query.message
        return None


def _expect_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise InvalidUpdate(f"{name} must be an object")
    return value


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _parse_user(value: Any) -> UserIdentity | None:
    if value is None:
        return None
    user = _expect_mapping(value, "user")
    user_id = _optional_int(user.get("id"))
    if user_id is None:
        return None
    return UserIdentity(
        id=user_id,
        first_name=user.get("first_name"),
        last_name=user.get("last_name"),
        username=user.get("username"),
        is_premium=user.get("is_premium"),
    )


def _parse_chat(value: Any) -> Chat:
    chat = _expect_mapping(value, "chat")
    chat_id = _optional_int(chat.get("id"))
    if chat_id is None:
        raise InvalidUpdate("chat.id is required")
    return Chat(
        id=chat_id,
        type=str(chat.get("type") or ""),
        title=chat.get("title"),
        username=chat.get("username"),
        first_name=chat.get("first_name"),
        is_forum=bool(chat.get("is_forum", False)),
    )


def _parse_entities(value: Any) -> tuple[Entity, ...]:
    if not isinstance(value, list):
        return ()
    entities: list[Entity] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        kind = item.get("type")
        offset = _optional_int(item.get("offset"))
        length = _optional_int(item.get("length"))
        if not isinstance(kind, str) or offset is None or length is None:
            continue
        entities.append(Entity(type=kind, offset=offset, length=length))
    return tuple(entities)


def _parse_message(value: Any) -> MessageEvent:
    message = _expect_mapping(value, "message")
    message_id = _optional_int(message.get("message_id") or message.get("id"))
    if message_id is None:
        raise InvalidUpdate("message.message_id is required")
    chat = _parse_chat(message.get("chat"))
    reply = message.get("reply_to_message")
    reply_id = None
    if isinstance(reply, Mapping):
        reply_id = _optional_int(reply.get("message_id") or reply.get("id"))
    created = message.get("forum_topic_created")
    created_name = None
    if isinstance(created, Mapping):
        created_name = str(created.get("name") or "")
    return MessageEvent(
        message_id=message_id,
        chat=chat,
        from_user=_parse_user(message.get("from")),
        date=_optional_int(message.get("date")),
        text=message.get("text"),
        caption=message.get("caption"),
        entities=_parse_entities(message.get("entities")),
        caption_entities=_parse_entities(message.get("caption_entities")),
        message_thread_id=_optional_int(message.get("message_thread_id")),
        reply_to_message_id=reply_id,
        media_group_id=message.get("media_group_id"),
        forum_topic_created=created_name,
        forum_topic_closed="forum_topic_closed" in message,
        forum_topic_reopened="forum_topic_reopened" in message,
    )


def _parse_callback(value: Any) -> CallbackEvent:
    query = _expect_mapping(value, "callback_query")
    callback_id = query.get("id")
    if not isinstance(callback_id, str) or not callback_id:
        raise InvalidUpdate("callback_query.id is required")
    message = None
    if "message" in query and query["message"] is not None:
        message = _parse_message(query["message"])
    return CallbackEvent(
        id=callback_id,
        from_user=_parse_user(query.get("from")),
        message=message,
        data=query.get("data"),
        chat_instance=query.get("chat_instance"),
    )


def parse_update(raw: Mapping[str, object]) -> UpdateEvent:
    """Decode one raw Bot API update into the small runtime model.

    ``update_id`` must be a real integer; a malformed batch is rejected by the
    poller before dispatch.  An unknown update kind with a valid id becomes an
    ``unknown`` event, which the poller treats as terminal and ignores.
    """
    if not isinstance(raw, Mapping):
        raise InvalidUpdate("update must be an object")
    update_id = _optional_int(raw.get("update_id"))
    if update_id is None:
        raise InvalidUpdate("update_id is required and must be an integer")

    if "message" in raw and raw["message"] is not None:
        return UpdateEvent(update_id=update_id, kind="message", message=_parse_message(raw["message"]))
    if "callback_query" in raw and raw["callback_query"] is not None:
        return UpdateEvent(
            update_id=update_id,
            kind="callback_query",
            callback_query=_parse_callback(raw["callback_query"]),
        )
    return UpdateEvent(update_id=update_id, kind="unknown")


def utf16_slice(text: str, offset: int, length: int) -> str:
    """Slice a Python string using Telegram's UTF-16 code-unit offsets."""
    if offset < 0 or length <= 0:
        return ""
    encoded = text.encode("utf-16-le")
    start = offset * 2
    end = (offset + length) * 2
    try:
        return encoded[start:end].decode("utf-16-le", errors="ignore")
    except UnicodeDecodeError:
        return ""


def first_bot_command(message: MessageEvent) -> str | None:
    """Return the first ``bot_command`` entity text, matching PTB's rule."""
    entities = message.entities or message.caption_entities
    text = message.text if message.entities else message.caption
    if not text:
        return None
    for entity in entities:
        if entity.type == "bot_command":
            return utf16_slice(text, entity.offset, entity.length)
    return None
