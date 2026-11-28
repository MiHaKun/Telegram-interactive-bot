"""Transport-neutral context and Bot API port used by business handlers.

The long-running bot must be able to run without ``python-telegram-bot``.  The
business layer therefore talks to this small port instead of PTB's ``Bot`` and
``Context`` objects.  ``HTTPBotPort`` implements the port on top of
``runtime.bot_api``; the transitional PTB entry provides its own adapter in
``interactive-bot/__main__.py``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

from . import bot_api


@dataclass(slots=True, frozen=True)
class InlineKeyboardButton:
    text: str
    url: str | None = None
    callback_data: str | None = None


@dataclass(slots=True, frozen=True)
class InlineKeyboardMarkup:
    rows: tuple[tuple[InlineKeyboardButton, ...], ...]

    @classmethod
    def from_rows(cls, rows: Sequence[Sequence[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
        return cls(tuple(tuple(row) for row in rows))


@dataclass(slots=True)
class BotContext:
    """Small shared context passed to every business handler."""

    bot: BotPort
    job_queue: Any = None
    job: Any = None
    application: Any = None
    legacy_ptb: bool = False


class BotPort(Protocol):
    """The subset of the Bot API used by this bot's business code."""

    username: str | None

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: Any = None,
    ) -> Any: ...

    async def send_photo(
        self,
        chat_id: int,
        photo: str | Path,
        caption: str | None = None,
        *,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: Any = None,
    ) -> Any: ...

    async def send_contact(
        self,
        chat_id: int,
        *,
        phone_number: str,
        first_name: str,
        last_name: str | None = None,
        message_thread_id: int | None = None,
        reply_markup: Any = None,
    ) -> Any: ...

    async def copy_message(
        self,
        chat_id: int,
        from_chat_id: int,
        message_id: int,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> Any: ...

    async def copy_messages(
        self,
        chat_id: int,
        from_chat_id: int,
        message_ids: Sequence[int],
        *,
        message_thread_id: int | None = None,
    ) -> list[Any]: ...

    async def create_forum_topic(self, chat_id: int, name: str) -> Any: ...

    async def delete_forum_topic(self, chat_id: int, message_thread_id: int) -> Any: ...

    async def delete_messages(self, chat_id: int, message_ids: Sequence[int]) -> Any: ...

    async def delete_message(self, chat_id: int, message_id: int) -> Any: ...

    async def get_user_profile_photos(self, user_id: int) -> Any: ...

    async def get_chat(self, chat_id: int) -> Any: ...

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> Any: ...

    async def ban_chat_member(self, chat_id: int, user_id: int, until_date: Any = None) -> Any: ...


def _reply_markup_payload(markup: Any) -> Any:
    if isinstance(markup, InlineKeyboardMarkup):
        return {
            "inline_keyboard": [
                [
                    {
                        key: value
                        for key, value in (
                            ("text", button.text),
                            ("url", button.url),
                            ("callback_data", button.callback_data),
                        )
                        if value is not None
                    }
                    for button in row
                ]
                for row in markup.rows
            ]
        }
    return markup


def _sent_message(result: object) -> SimpleNamespace:
    if not isinstance(result, Mapping):
        raise bot_api.TransientError("telegram returned a malformed message result")
    chat = result.get("chat")
    return SimpleNamespace(
        message_id=int(result["message_id"]),
        chat=SimpleNamespace(id=chat.get("id") if isinstance(chat, Mapping) else None),
        message_thread_id=result.get("message_thread_id"),
    )


class HTTPBotPort:
    """BotPort implementation backed by :class:`runtime.bot_api.BotAPI`."""

    def __init__(self, api: bot_api.BotAPI, *, username: str | None = None) -> None:
        self._api = api
        self.username = username

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: Any = None,
    ) -> SimpleNamespace:
        payload: dict[str, object] = {"chat_id": chat_id, "text": text}
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = _reply_markup_payload(reply_markup)
        return _sent_message(await self._api.call("sendMessage", payload))

    async def send_photo(
        self,
        chat_id: int,
        photo: str | Path,
        caption: str | None = None,
        *,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: Any = None,
    ) -> SimpleNamespace:
        payload: dict[str, object] = {"chat_id": chat_id}
        upload = None
        if isinstance(photo, Path):
            upload = photo
        else:
            payload["photo"] = photo
        if caption is not None:
            payload["caption"] = caption
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = _reply_markup_payload(reply_markup)
        result = await self._api.call("sendPhoto", payload, upload=upload)
        message = _sent_message(result)
        photos = result.get("photo") if isinstance(result, Mapping) else None
        message.photo = [
            SimpleNamespace(
                file_id=item.get("file_id"),
                file_size=item.get("file_size", 0),
            )
            for item in photos or []
            if isinstance(item, Mapping)
        ]
        return message

    async def send_contact(
        self,
        chat_id: int,
        *,
        phone_number: str,
        first_name: str,
        last_name: str | None = None,
        message_thread_id: int | None = None,
        reply_markup: Any = None,
    ) -> SimpleNamespace:
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "phone_number": phone_number,
            "first_name": first_name,
        }
        if last_name is not None:
            payload["last_name"] = last_name
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if reply_markup is not None:
            payload["reply_markup"] = _reply_markup_payload(reply_markup)
        return _sent_message(await self._api.call("sendContact", payload))

    async def copy_message(
        self,
        chat_id: int,
        from_chat_id: int,
        message_id: int,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> SimpleNamespace:
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "from_chat_id": from_chat_id,
            "message_id": message_id,
        }
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if reply_to_message_id is not None:
            payload["reply_parameters"] = {"message_id": reply_to_message_id}
        return _sent_message(await self._api.call("copyMessage", payload))

    async def copy_messages(
        self,
        chat_id: int,
        from_chat_id: int,
        message_ids: Sequence[int],
        *,
        message_thread_id: int | None = None,
    ) -> list[SimpleNamespace]:
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "from_chat_id": from_chat_id,
            "message_ids": list(message_ids),
        }
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        result = await self._api.call("copyMessages", payload)
        if not isinstance(result, list):
            raise bot_api.TransientError("telegram copyMessages returned a non-list result")
        return [_sent_message(item) for item in result]

    async def create_forum_topic(self, chat_id: int, name: str) -> SimpleNamespace:
        result = await self._api.call("createForumTopic", {"chat_id": chat_id, "name": name})
        if not isinstance(result, Mapping):
            raise bot_api.TransientError("telegram createForumTopic returned a malformed result")
        return SimpleNamespace(message_thread_id=result.get("message_thread_id"))

    async def delete_forum_topic(self, chat_id: int, message_thread_id: int) -> bool:
        await self._api.call(
            "deleteForumTopic",
            {"chat_id": chat_id, "message_thread_id": message_thread_id},
        )
        return True

    async def delete_messages(self, chat_id: int, message_ids: Sequence[int]) -> bool:
        await self._api.call("deleteMessages", {"chat_id": chat_id, "message_ids": list(message_ids)})
        return True

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        await self._api.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        return True

    async def get_user_profile_photos(self, user_id: int) -> SimpleNamespace:
        result = await self._api.call("getUserProfilePhotos", {"user_id": user_id})
        if not isinstance(result, Mapping):
            raise bot_api.TransientError("telegram getUserProfilePhotos returned a malformed result")
        photos = [
            [
                SimpleNamespace(
                    file_id=item.get("file_id"),
                    file_size=item.get("file_size", 0),
                )
                for item in group
                if isinstance(item, Mapping)
            ]
            for group in result.get("photos") or []
            if isinstance(group, list)
        ]
        return SimpleNamespace(total_count=int(result.get("total_count", 0)), photos=photos)

    async def get_chat(self, chat_id: int) -> SimpleNamespace:
        result = await self._api.call("getChat", {"chat_id": chat_id})
        if not isinstance(result, Mapping):
            raise bot_api.TransientError("telegram getChat returned a malformed result")
        return SimpleNamespace(type=result.get("type"), title=result.get("title"))

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> bool:
        payload: dict[str, object] = {"callback_query_id": callback_query_id}
        if text is not None:
            payload["text"] = text
        await self._api.call("answerCallbackQuery", payload)
        return True

    async def ban_chat_member(self, chat_id: int, user_id: int, until_date: Any = None) -> bool:
        payload: dict[str, object] = {"chat_id": chat_id, "user_id": user_id}
        if until_date is not None:
            payload["until_date"] = int(until_date.timestamp()) if hasattr(until_date, "timestamp") else int(until_date)
        await self._api.call("banChatMember", payload)
        return True
