"""Parity tests for the PTB-free dispatcher (Task 3).

The legacy characterisation module is the oracle for routes and outbound
semantics.  The new dispatcher is fed the same sanitized fixtures through
``parse_update`` and must produce the same API calls and database snapshot on
the normal paths.  Explicit tests cover the approved defect fixes that are
intentionally *not* byte-for-byte parity.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from db import repository

models = importlib.import_module("interactive-bot.runtime.models")
dispatcher_mod = importlib.import_module("interactive-bot.runtime.dispatcher")
context_mod = importlib.import_module("interactive-bot.runtime.context")
handlers = importlib.import_module("interactive-bot.handlers.user")
bot_api = importlib.import_module("interactive-bot.runtime.bot_api")

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "telegram_updates"
ADMIN_GROUP_ID = -1001234567890
BOT_USERNAME = "unit_test_bot"


def _legacy_helpers():
    path = Path(__file__).with_name("test_ptb_characterization.py")
    spec = importlib.util.spec_from_file_location("_legacy_ptb_characterization", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


legacy = _legacy_helpers()


def _payload(name: str) -> dict:
    return json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _context(bot, job_queue, *, job=None):
    application = SimpleNamespace(bot=bot, user_data={}, chat_data={}, bot_data={})
    return context_mod.BotContext(
        bot=bot,
        job_queue=job_queue,
        job=job,
        application=application,
        legacy_ptb=False,
    )


def _run_jobs(bot, job_queue, application):
    for job in list(job_queue.calls):
        if job.get("daily"):
            continue
        job_context = _context(
            bot,
            job_queue,
            job=SimpleNamespace(
                data=job["data"], name=job["name"], chat_id=job["chat_id"]
            ),
        )
        job_context.application = application
        yield job, job_context


async def run_new_fixture(name: str) -> dict:
    payload = _payload(name)
    legacy._reset_database()
    legacy._seed_for_fixture(name, payload)
    if name.startswith("clear_"):
        handlers.is_delete_user_messages = True

    bot = legacy.FakeBot()
    job_queue = legacy.FakeJobQueue()
    application = SimpleNamespace(bot=bot, user_data={}, chat_data={}, bot_data={})
    dispatcher = dispatcher_mod.Dispatcher(
        _context(bot, job_queue),
        bot_username=BOT_USERNAME,
        admin_group_id=ADMIN_GROUP_ID,
    )
    error = None
    for raw in payload["updates"]:
        try:
            await dispatcher.dispatch(models.parse_update(raw))
        except Exception as exc:  # noqa: BLE001 - test records unexpected failures
            error = f"{type(exc).__name__}: {exc}"
            break

    for job, job_context in _run_jobs(bot, job_queue, application):
        try:
            await job["callback"](job_context)
        except Exception as exc:  # noqa: BLE001 - test records unexpected failures
            error = f"{type(exc).__name__}: {exc}"

    return {
        "name": name,
        "api_calls": bot.calls,
        "jobs": [
            {
                "when": job["when"],
                "chat_id": job["chat_id"],
                "name": job["name"],
                "data": job["data"],
            }
            for job in job_queue.calls
            if not job.get("daily")
        ],
        "db": legacy._snapshot(),
        "error": error,
    }


def _raw_message(
    *,
    user_id=1,
    chat_id=1,
    chat_type="private",
    text="hello",
    message_id=1,
    thread_id=None,
    reply_to=None,
    media_group_id=None,
    forum_topic_created=None,
    forum_topic_closed=None,
    forum_topic_reopened=None,
):
    message = {
        "message_id": message_id,
        "date": 1732800000,
        "chat": {"id": chat_id, "type": chat_type, "first_name": "User"},
        "from": {"id": user_id, "is_bot": False, "first_name": "User"},
        "text": text,
    }
    if thread_id is not None:
        message["message_thread_id"] = thread_id
    if reply_to is not None:
        message["reply_to_message"] = {
            "message_id": reply_to,
            "date": 1732799999,
            "chat": {"id": chat_id, "type": chat_type},
            "text": "quoted",
        }
    if media_group_id is not None:
        message["media_group_id"] = media_group_id
    if forum_topic_created is not None:
        message["forum_topic_created"] = forum_topic_created
    if forum_topic_closed is not None:
        message["forum_topic_closed"] = forum_topic_closed
    if forum_topic_reopened is not None:
        message["forum_topic_reopened"] = forum_topic_reopened
    if text and text.startswith("/"):
        message["entities"] = [
            {"type": "bot_command", "offset": 0, "length": len(text)}
        ]
    return {
        "update_id": message_id,
        "message": message,
    }


def _raw_callback(*, user_id=1, data="vcode_ABCDE_1", message_id=1, chat_id=None):
    chat_id = chat_id if chat_id is not None else user_id
    return {
        "update_id": message_id,
        "callback_query": {
            "id": f"cb-{message_id}",
            "from": {"id": user_id, "is_bot": False, "first_name": "User"},
            "chat_instance": "ci",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": 1732800000,
                "chat": {"id": chat_id, "type": "private", "first_name": "User"},
                "text": "captcha",
            },
        },
    }


def _route_name(route) -> str | None:
    return route.name if route is not None else None


def test_route_matrix_matches_ptb_for_commands_and_chat_types():
    cases = [
        (_raw_message(user_id=100, chat_id=100, text="/start"), "start"),
        (
            _raw_message(user_id=101, chat_id=101, text="/start@other_bot"),
            None,
        ),
        (
            _raw_message(user_id=102, chat_id=102, text="/start@UNIT_TEST_BOT"),
            "start",
        ),
        (_raw_message(user_id=103, chat_id=103, text="hello"), "u2a"),
        (_raw_message(user_id=104, chat_id=104, text="/clear"), None),
        (
            _raw_message(
                user_id=1,
                chat_id=ADMIN_GROUP_ID,
                chat_type="supergroup",
                text="/clear",
                thread_id=601,
            ),
            "clear",
        ),
        (
            _raw_message(
                user_id=1,
                chat_id=ADMIN_GROUP_ID,
                chat_type="supergroup",
                text="/broadcast",
                thread_id=701,
                reply_to=44,
            ),
            "broadcast",
        ),
        (
            _raw_message(
                user_id=1,
                chat_id=ADMIN_GROUP_ID,
                chat_type="supergroup",
                text="hello",
                thread_id=701,
            ),
            "a2u",
        ),
        (
            _raw_message(
                user_id=1,
                chat_id=-1009999999999,
                chat_type="supergroup",
                text="hello",
                thread_id=701,
            ),
            None,
        ),
        (_raw_callback(user_id=105, data="vcode_ABCDE_105"), "captcha"),
        (_raw_callback(user_id=106, data="other"), None),
    ]

    for raw, expected in cases:
        ptb_update = legacy.telegram.Update.de_json(raw, legacy.FakeBot())
        legacy_route = legacy._route(ptb_update)
        legacy_name = None
        if legacy_route is not None:
            legacy_name = {
                legacy.main_mod.start: "start",
                legacy.main_mod.callback_query_vcode: "captcha",
                legacy.main_mod.forwarding_message_u2a: "u2a",
                legacy.main_mod.forwarding_message_a2u: "a2u",
                legacy.main_mod.clear: "clear",
                legacy.main_mod.broadcast: "broadcast",
            }[legacy_route]

        new_route = dispatcher_mod.select_route(
            models.parse_update(raw),
            bot_username=BOT_USERNAME,
            admin_group_id=ADMIN_GROUP_ID,
        )
        assert _route_name(new_route) == legacy_name == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "start",
        "start_other_bot",
        "start_own_bot",
        "text",
        "reply",
        "vcode_accept",
        "vcode_wrong",
        "topic_closed",
        "topic_reopened",
        "topic_created",
        "clear_0",
        "clear_100",
        "clear_250",
        "clear_denied",
        "broadcast_allowed",
        "broadcast_denied",
    ],
)
async def test_normal_fixture_parity(name):
    old = await legacy.run_fixture(name)
    new = await run_new_fixture(name)
    assert new["error"] is None
    # Compare the outbound method sequence and resulting database snapshot;
    # individual tests below pin the exact arguments on the sensitive paths.
    assert [call["method"] for call in new["api_calls"]] == [
        call["method"] for call in old["api_calls"]
    ]
    assert new["db"] == old["db"]


@pytest.mark.asyncio
async def test_invalid_callback_cannot_change_other_user_state():
    legacy._reset_database()
    repository.set_user_vcode(109, "ABCDE")
    bot = legacy.FakeBot()
    job_queue = legacy.FakeJobQueue()
    dispatcher = dispatcher_mod.Dispatcher(
        _context(bot, job_queue),
        bot_username=BOT_USERNAME,
        admin_group_id=ADMIN_GROUP_ID,
    )

    await dispatcher.dispatch(models.parse_update(_raw_callback(user_id=109, data="vcode_", message_id=91)))

    assert legacy._snapshot()["user_states"] == [
        {"user_id": 109, "is_human": 0, "is_error": 0}
    ]
    assert bot.calls == []
    assert job_queue.calls == []


@pytest.mark.asyncio
async def test_reply_mapping_is_scoped_to_user():
    legacy._reset_database()
    repository.get_or_create_user(22, "MappedA")
    repository.get_or_create_user(23, "MappedB")
    repository.set_user_thread(22, 20)
    repository.set_user_thread(23, 21)
    repository.create_message_maps_batch([(99, 801, 22), (99, 802, 23)])

    bot = legacy.FakeBot()
    job_queue = legacy.FakeJobQueue()
    dispatcher = dispatcher_mod.Dispatcher(
        _context(bot, job_queue),
        bot_username=BOT_USERNAME,
        admin_group_id=ADMIN_GROUP_ID,
    )
    await dispatcher.dispatch(
        models.parse_update(
            _raw_message(
                user_id=23,
                chat_id=23,
                message_id=2201,
                text="reply",
                reply_to=99,
            )
        )
    )

    copies = [call for call in bot.calls if call["method"] == "copy_message"]
    assert len(copies) == 1
    assert copies[0]["kwargs"]["reply_to_message_id"] == 802


@pytest.mark.asyncio
async def test_first_album_reuses_persisted_thread():
    legacy._reset_database()
    bot = legacy.FakeBot()
    job_queue = legacy.FakeJobQueue()
    dispatcher = dispatcher_mod.Dispatcher(
        _context(bot, job_queue),
        bot_username=BOT_USERNAME,
        admin_group_id=ADMIN_GROUP_ID,
    )
    for message_id in (3001, 3002):
        await dispatcher.dispatch(
            models.parse_update(
                _raw_message(
                    user_id=31,
                    chat_id=31,
                    message_id=message_id,
                    text=None,
                    media_group_id="album-one",
                )
            )
        )

    assert len(job_queue.calls) == 1
    assert len([call for call in bot.calls if call["method"] == "create_forum_topic"]) == 1
    job = job_queue.calls[0]
    await job["callback"](
        _context(
            bot,
            job_queue,
            job=SimpleNamespace(data=job["data"], name=job["name"], chat_id=job["chat_id"]),
        )
    )
    copy = next(call for call in bot.calls if call["method"] == "copy_messages")
    assert copy["kwargs"]["message_thread_id"] == 777
    assert copy["kwargs"]["message_ids"] == [3001, 3002]


@pytest.mark.asyncio
async def test_album_partial_result_never_creates_wrong_maps():
    legacy._reset_database()
    bot = legacy.FakeBot()

    async def partial_copy(*args, **kwargs):
        return [SimpleNamespace(message_id=9001)]

    bot.copy_messages = partial_copy
    job_queue = legacy.FakeJobQueue()
    dispatcher = dispatcher_mod.Dispatcher(
        _context(bot, job_queue),
        bot_username=BOT_USERNAME,
        admin_group_id=ADMIN_GROUP_ID,
    )
    for message_id in (3101, 3102):
        await dispatcher.dispatch(
            models.parse_update(
                _raw_message(
                    user_id=32,
                    chat_id=32,
                    message_id=message_id,
                    text=None,
                    media_group_id="album-partial",
                )
            )
        )

    job = job_queue.calls[0]
    await job["callback"](
        _context(
            bot,
            job_queue,
            job=SimpleNamespace(data=job["data"], name=job["name"], chat_id=job["chat_id"]),
        )
    )

    assert repository.get_message_ids_for_user(32) == []
    assert repository.get_media_group_messages("album-partial", 32) != []
    assert not any(
        call["method"] == "delete_media_group_messages" for call in bot.calls
    )


@pytest.mark.asyncio
async def test_clear_keeps_failed_chunks():
    legacy._reset_database()
    repository.get_or_create_user(77, "Seed")
    repository.set_user_thread(77, 314)
    repository.create_message_maps_batch(
        [(message_id, message_id + 1000, 77) for message_id in range(1, 251)]
    )
    handlers.is_delete_user_messages = True

    bot = legacy.FakeBot()
    job_queue = legacy.FakeJobQueue()
    dispatcher = dispatcher_mod.Dispatcher(
        _context(bot, job_queue),
        bot_username=BOT_USERNAME,
        admin_group_id=ADMIN_GROUP_ID,
    )
    calls = []

    async def delete_messages(chat_id, message_ids):
        calls.append(list(message_ids))
        if len(calls) == 2:
            raise bot_api.BadRequest("cannot delete")
        if len(calls) == 3:
            raise bot_api.RateLimited(0.001)
        return True

    bot.delete_messages = delete_messages
    await dispatcher.dispatch(
        models.parse_update(
            _raw_message(
                user_id=1,
                chat_id=ADMIN_GROUP_ID,
                chat_type="supergroup",
                text="/clear",
                message_id=501,
                thread_id=314,
            )
        )
    )

    assert [len(chunk) for chunk in calls] == [100, 100, 50, 50]
    assert calls[2] == calls[3]
    assert sorted(repository.get_message_ids_for_user(77)) == list(range(101, 201))


@pytest.mark.asyncio
async def test_broadcast_authorization_and_retry(monkeypatch):
    legacy._reset_database()
    users = [SimpleNamespace(user_id=user_id) for user_id in (101, 102, 103)]
    monkeypatch.setattr(
        repository,
        "get_users_page_after",
        lambda limit, after_user_id: [
            user for user in users if user.user_id > after_user_id
        ][:limit],
    )

    bot = legacy.FakeBot()
    job_queue = legacy.FakeJobQueue()
    dispatcher = dispatcher_mod.Dispatcher(
        _context(bot, job_queue),
        bot_username=BOT_USERNAME,
        admin_group_id=ADMIN_GROUP_ID,
    )

    await dispatcher.dispatch(
        models.parse_update(
            _raw_message(
                user_id=999,
                chat_id=ADMIN_GROUP_ID,
                chat_type="supergroup",
                text="/broadcast",
                message_id=601,
                thread_id=701,
                reply_to=44,
            )
        )
    )
    denied = [call for call in bot.calls if call["method"] == "send_message"]
    assert len(denied) == 1
    denied_text = denied[0]["kwargs"].get("text") or denied[0]["args"][1]
    assert "权限" in denied_text
    assert job_queue.calls == []

    calls = []

    async def copy_message(*args, **kwargs):
        calls.append(kwargs["chat_id"])
        if len(calls) == 1:
            raise bot_api.RateLimited(0.001)
        return SimpleNamespace(message_id=1)

    bot.copy_message = copy_message
    await dispatcher.dispatch(
        models.parse_update(
            _raw_message(
                user_id=1,
                chat_id=ADMIN_GROUP_ID,
                chat_type="supergroup",
                text="/broadcast",
                message_id=602,
                thread_id=701,
                reply_to=44,
            )
        )
    )
    assert len(job_queue.calls) == 1
    job = job_queue.calls[0]
    await job["callback"](
        _context(
            bot,
            job_queue,
            job=SimpleNamespace(data=job["data"], name=job["name"], chat_id=job["chat_id"]),
        )
    )
    assert sorted(calls) == [101, 101, 102, 103]
