"""Tests for the minimal update parser (Task 2)."""

from __future__ import annotations

import importlib

import pytest

models = importlib.import_module("interactive-bot.runtime.models")
UpdateEvent = models.UpdateEvent


def _private_message(**overrides):
    message = {
        "message_id": 10,
        "date": 1732800000,
        "chat": {"id": 100, "type": "private", "first_name": "Alice"},
        "from": {
            "id": 100,
            "is_bot": False,
            "first_name": "Alice",
            "last_name": "L",
            "username": "alice",
            "is_premium": True,
        },
        "text": "hello",
    }
    message.update(overrides)
    return {"update_id": 51, "message": message}


def test_parse_text_message_exposes_business_fields():
    event = models.parse_update(_private_message(message_thread_id=7))
    assert isinstance(event, UpdateEvent)
    assert event.update_id == 51
    assert event.kind == "message"
    assert event.message.message_id == 10
    assert event.message.chat.id == 100
    assert event.message.chat.type == "private"
    assert event.message.from_user.id == 100
    assert event.message.from_user.full_name == "Alice L"
    assert event.message.text == "hello"
    assert event.message.message_thread_id == 7
    assert event.message.reply_to_message_id is None
    assert event.message.media_group_id is None


def test_parse_reply_only_keeps_reply_id_not_full_object():
    raw = _private_message(reply_to_message={"message_id": 99, "text": "quoted"})
    event = models.parse_update(raw)
    assert event.message.reply_to_message_id == 99
    assert not hasattr(event.message, "reply_to_message")


def test_parse_callback_query_with_message():
    raw = {
        "update_id": 52,
        "callback_query": {
            "id": "cb-1",
            "from": {"id": 100, "is_bot": False, "first_name": "Alice"},
            "chat_instance": "ci",
            "data": "vcode_ABCDE_100",
            "message": {
                "message_id": 20,
                "date": 1732800000,
                "chat": {"id": 100, "type": "private", "first_name": "Alice"},
                "text": "captcha",
            },
        },
    }
    event = models.parse_update(raw)
    assert event.kind == "callback_query"
    assert event.callback_query.id == "cb-1"
    assert event.callback_query.data == "vcode_ABCDE_100"
    assert event.callback_query.from_user.id == 100
    assert event.callback_query.message.message_id == 20


def test_unknown_kind_with_valid_id_is_unknown_event():
    event = models.parse_update({"update_id": 53, "edited_message": {"message_id": 1}})
    assert event.update_id == 53
    assert event.kind == "unknown"
    assert event.message is None
    assert event.callback_query is None


def test_invalid_update_id_raises_invalid_update():
    with pytest.raises(models.InvalidUpdate):
        models.parse_update({"message": {"message_id": 1}})
    with pytest.raises(models.InvalidUpdate):
        models.parse_update({"update_id": "51", "message": {"message_id": 1}})


def test_missing_from_is_explicit_none_not_crash():
    raw = _private_message()
    del raw["message"]["from"]
    event = models.parse_update(raw)
    assert event.message.from_user is None


def test_first_bot_command_uses_utf16_offsets():
    raw = _private_message(
        text="😀/start@Unit_Test_Bot",
        entities=[{"type": "bot_command", "offset": 2, "length": 20}],
    )
    event = models.parse_update(raw)
    assert models.first_bot_command(event.message) == "/start@Unit_Test_Bot"
    assert models.first_bot_command(
        models.parse_update(_private_message(text="hello")).message
    ) is None
