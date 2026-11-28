"""Characterization tests for the legacy PTB dispatcher.

The fixtures under ``tests/fixtures/telegram_updates/`` are sanitized Bot API
JSON updates.  This module feeds them through the real PTB ``Update`` parser and
the handlers that the legacy application registers in
``interactive-bot/__main__.py`` (see the bottom of that file).  Outbound calls go
to an in-memory fake Bot API; database assertions read the real test SQLite
database.

These tests intentionally describe *current* behaviour, including known
defects.  Defects are recorded in ``docs/perf/dispatcher-baseline.md`` instead
of being asserted as desired behaviour.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

telegram = pytest.importorskip("telegram")
from telegram import Update  # noqa: E402

from db import database, repository  # noqa: E402

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "telegram_updates"
ADMIN_GROUP_ID = -1001234567890
BOT_USERNAME = "unit_test_bot"

main_mod = importlib.import_module("interactive-bot.__main__")


class FakeBot:
    """Records every outbound Bot API call in order."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.username = BOT_USERNAME
        self.id = 9000
        self.first_name = "UnitTestBot"
        self._message_id = 900

    def _next_message_id(self) -> int:
        self._message_id += 1
        return self._message_id

    def _record(self, method: str, *args, **kwargs) -> None:
        self.calls.append({"method": method, "args": args, "kwargs": kwargs})

    async def send_message(self, *args, **kwargs):
        self._record("send_message", *args, **kwargs)
        return SimpleNamespace(message_id=self._next_message_id(), chat=SimpleNamespace(id=kwargs.get("chat_id")))

    async def send_photo(self, *args, **kwargs):
        self._record("send_photo", *args, **kwargs)
        return SimpleNamespace(
            message_id=self._next_message_id(),
            chat=SimpleNamespace(id=kwargs.get("chat_id")),
            photo=[SimpleNamespace(file_size=10, file_id="file-id-photo")],
        )

    async def send_contact(self, *args, **kwargs):
        self._record("send_contact", *args, **kwargs)
        return SimpleNamespace(message_id=self._next_message_id())

    async def copy_message(self, *args, **kwargs):
        self._record("copy_message", *args, **kwargs)
        return SimpleNamespace(message_id=self._next_message_id(), message_thread_id=kwargs.get("message_thread_id"))

    async def copy_messages(self, *args, **kwargs):
        self._record("copy_messages", *args, **kwargs)
        message_ids = kwargs.get("message_ids") or ()
        return [SimpleNamespace(message_id=self._next_message_id()) for _ in message_ids]

    async def create_forum_topic(self, *args, **kwargs):
        self._record("create_forum_topic", *args, **kwargs)
        return SimpleNamespace(message_thread_id=777, name=kwargs.get("name"))

    async def delete_forum_topic(self, *args, **kwargs):
        self._record("delete_forum_topic", *args, **kwargs)
        return True

    async def delete_messages(self, *args, **kwargs):
        self._record("delete_messages", *args, **kwargs)
        return True

    async def delete_message(self, *args, **kwargs):
        self._record("delete_message", *args, **kwargs)
        return True

    async def get_user_profile_photos(self, *args, **kwargs):
        self._record("get_user_profile_photos", *args, **kwargs)
        return SimpleNamespace(total_count=0, photos=[])

    async def answer_callback_query(self, *args, **kwargs):
        self._record("answer_callback_query", *args, **kwargs)
        return True

    async def ban_chat_member(self, *args, **kwargs):
        self._record("ban_chat_member", *args, **kwargs)
        return True

    async def get_chat(self, *args, **kwargs):
        self._record("get_chat", *args, **kwargs)
        return SimpleNamespace(type="supergroup", title="Admin Group")


class FakeJobQueue:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run_once(self, callback, when, *, chat_id=None, name=None, data=None):
        # PTB's JobQueue replaces a job with the same name; mirror that here so
        # the characterization captures the baseline's duplicate-name defect.
        self.calls = [job for job in self.calls if job.get("name") != name]
        self.calls.append(
            {
                "callback": callback,
                "when": when,
                "chat_id": chat_id,
                "name": name,
                "data": data,
            }
        )
        return SimpleNamespace(
            callback=callback, when=when, chat_id=chat_id, name=name, data=data,
            schedule_removal=lambda: None, cancelled=False,
        )

    def get_jobs_by_name(self, name):
        return [job for job in self.calls if job["name"] == name]

    def run_daily(self, callback, time, **kwargs):
        self.calls.append({"callback": callback, "time": time, "daily": True, **kwargs})
        return SimpleNamespace()


def _context(bot: FakeBot, job_queue: FakeJobQueue) -> Any:
    return SimpleNamespace(
        bot=bot,
        job_queue=job_queue,
        job=None,
        user_data={},
        chat_data={},
        bot_data={},
        application=SimpleNamespace(bot=bot, user_data={}, chat_data={}, bot_data={}),
    )


def _reset_database() -> None:
    with database.transaction() as connection:
        for table in (
            "message_map",
            "media_group_message",
            "formn_status",
            "user_state",
            "user",
        ):
            connection.execute(f"DELETE FROM {table}")


def _seed_for_fixture(name: str, payload: dict[str, Any]) -> None:
    seed = payload.get("seed") or {}
    if name == "reply":
        repository.get_or_create_user(104, "Reply")
        repository.set_user_thread(104, 20)
        repository.create_message_map(99, 801, 104)
    elif name in {"topic_closed", "topic_reopened"}:
        repository.get_or_create_user(201, "TopicUser")
        repository.set_user_thread(201, 501)
    elif name == "topic_created":
        repository.get_or_create_user(202, "TopicUser2")
        repository.set_user_thread(202, 502)
    elif name.startswith("clear_"):
        repository.get_or_create_user(201, "ClearUser")
        repository.set_user_thread(201, seed.get("thread_id", 601))
        count = int(seed.get("clear_count", 0))
        if count:
            repository.create_message_maps_batch(
                [(message_id, message_id + 1000, 201) for message_id in range(1, count + 1)]
            )
    elif name == "broadcast_allowed":
        for user_id in seed.get("broadcast_users", []):
            repository.get_or_create_user(user_id, f"User{user_id}")
    elif name in {"vcode_accept", "vcode_wrong"}:
        user_ids = {"vcode_accept": 106, "vcode_wrong": 107}
        repository.set_user_vcode(user_ids[name], "ABCDE")


def _first_command(update) -> str | None:
    message = update.message
    if message is None:
        return None
    entities = message.entities or message.caption_entities or ()
    text = message.text or message.caption or ""
    for entity in entities:
        if entity.type == "bot_command":
            # PTB entities use UTF-16 offsets; these fixtures are ASCII.
            return text[entity.offset : entity.offset + entity.length]
    return None


def _matches_command(command: str | None, name: str) -> bool:
    if not command:
        return False
    head, _, target = command.partition("@")
    if head.lower() != f"/{name}":
        return False
    return not target or target.lower() == BOT_USERNAME.lower()


def _route(update) -> Any:
    if update.callback_query is not None:
        data = update.callback_query.data or ""
        if data.startswith("vcode_"):
            return main_mod.callback_query_vcode
        return None
    message = update.message
    if message is None:
        return None
    command = _first_command(update)
    chat_type = message.chat.type
    if chat_type == "private":
        if _matches_command(command, "start"):
            return main_mod.start
        if command is None:
            return main_mod.forwarding_message_u2a
        return None
    if message.chat.id == ADMIN_GROUP_ID:
        if _matches_command(command, "clear"):
            return main_mod.clear
        if _matches_command(command, "broadcast"):
            return main_mod.broadcast
        if command is None:
            return main_mod.forwarding_message_a2u
    return None


def _snapshot() -> dict[str, Any]:
    with database.read_connection() as connection:
        users = [
            dict(row)
            for row in connection.execute(
                "SELECT user_id, message_thread_id, first_name FROM user ORDER BY user_id"
            ).fetchall()
        ]
        maps = [
            dict(row)
            for row in connection.execute(
                "SELECT user_chat_message_id, group_chat_message_id, user_id "
                "FROM message_map ORDER BY id"
            ).fetchall()
        ]
        statuses = [
            dict(row)
            for row in connection.execute(
                "SELECT message_thread_id, status FROM formn_status ORDER BY id"
            ).fetchall()
        ]
        states = [
            dict(row)
            for row in connection.execute(
                "SELECT user_id, is_human, is_error FROM ("
                "SELECT user_id, is_human, is_human_error_time IS NOT NULL AS is_error "
                "FROM user_state) ORDER BY user_id"
            ).fetchall()
        ]
        media_groups = [
            dict(row)
            for row in connection.execute(
                "SELECT message_id, media_group_id, chat_id FROM media_group_message ORDER BY id"
            ).fetchall()
        ]
    return {
        "users": users,
        "message_maps": maps,
        "formn_status": statuses,
        "user_states": states,
        "media_group_messages": media_groups,
    }


async def run_fixture(name: str) -> dict[str, Any]:
    """Run one fixture through the legacy PTB parser + handler routing."""
    payload = json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))
    _reset_database()
    _seed_for_fixture(name, payload)

    if name.startswith("clear_"):
        main_mod.is_delete_user_messages = True

    bot = FakeBot()
    job_queue = FakeJobQueue()
    context = _context(bot, job_queue)
    error = None
    for raw in payload["updates"]:
        update = Update.de_json(raw, bot)
        handler = _route(update)
        if handler is None:
            continue
        try:
            await handler(update, context)
        except Exception as exc:  # noqa: BLE001 - characterize the actual failure
            error = f"{type(exc).__name__}: {exc}"
            break

    # Run delayed jobs immediately so album/broadcast assertions are deterministic.
    for job in list(job_queue.calls):
        if job.get("daily"):
            continue
        job_context = SimpleNamespace(
            bot=bot,
            job_queue=job_queue,
            job=SimpleNamespace(data=job["data"], name=job["name"], chat_id=job["chat_id"]),
            user_data={},
            chat_data={},
            bot_data={},
            application=context.application,
        )
        try:
            await job["callback"](job_context)
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"

    return {
        "name": name,
        "api_calls": bot.calls,
        "jobs": [
            {"when": job["when"], "chat_id": job["chat_id"], "name": job["name"], "data": job["data"]}
            for job in job_queue.calls
            if not job.get("daily")
        ],
        "db": _snapshot(),
        "error": error,
    }


def _methods(result: dict[str, Any]) -> list[str]:
    return [call["method"] for call in result["api_calls"]]


def _calls(result: dict[str, Any], method: str) -> list[dict[str, Any]]:
    return [call for call in result["api_calls"] if call["method"] == method]


@pytest.mark.asyncio
async def test_start_private_welcome():
    result = await run_fixture("start")
    assert result["error"] is None
    sends = _calls(result, "send_message")
    assert len(sends) == 1
    assert sends[0]["kwargs"]["chat_id"] == 100
    assert "同学" in sends[0]["kwargs"]["text"]


@pytest.mark.asyncio
async def test_start_to_other_bot_is_ignored():
    result = await run_fixture("start_other_bot")
    assert result["error"] is None
    assert result["api_calls"] == []


@pytest.mark.asyncio
async def test_start_to_own_bot_is_case_insensitive():
    result = await run_fixture("start_own_bot")
    assert result["error"] is None
    assert len(_calls(result, "send_message")) == 1


@pytest.mark.asyncio
async def test_plain_text_creates_topic_and_copies_message():
    result = await run_fixture("text")
    assert result["error"] is None
    assert _methods(result) == [
        "create_forum_topic",
        "send_message",
        "get_user_profile_photos",
        "send_contact",
        "copy_message",
    ]
    assert _calls(result, "copy_message")[0]["kwargs"]["chat_id"] == ADMIN_GROUP_ID
    assert result["db"]["users"] == [
        {"user_id": 103, "message_thread_id": 777, "first_name": "User"}
    ]


@pytest.mark.asyncio
async def test_reply_uses_scoped_message_map():
    result = await run_fixture("reply")
    assert result["error"] is None
    copy = _calls(result, "copy_message")[0]
    assert copy["kwargs"]["reply_to_message_id"] == 801


@pytest.mark.asyncio
async def test_two_albums_keep_jobs_and_copy_sorted_ids():
    result = await run_fixture("albums")
    assert result["error"] is None
    jobs = result["jobs"]
    assert len(jobs) == 1  # baseline: the second album replaced the first job
    copies = _calls(result, "copy_messages")
    assert len(copies) == 1
    assert copies[0]["kwargs"]["message_ids"] == [3301, 3302]
    # baseline defect: the first album's rows are still queued and never sent;
    # only the second album (the surviving job) creates message maps.
    assert [row["user_chat_message_id"] for row in result["db"]["message_maps"]] == [3301, 3302]
    assert [row["message_id"] for row in result["db"]["media_group_messages"]] == [3201, 3202]


@pytest.mark.asyncio
async def test_captcha_accept_marks_human():
    result = await run_fixture("vcode_accept")
    assert result["error"] is None
    assert _calls(result, "answer_callback_query")[0]["kwargs"]["text"] == "正确，欢迎。"
    assert result["db"]["user_states"] == [
        {"user_id": 106, "is_human": 1, "is_error": 0}
    ]


@pytest.mark.asyncio
async def test_captcha_wrong_sets_error_time():
    result = await run_fixture("vcode_wrong")
    assert result["error"] is None
    assert _calls(result, "answer_callback_query")[0]["kwargs"]["text"] == "~错误~，禁言2分钟"
    assert result["db"]["user_states"] == [
        {"user_id": 107, "is_human": 0, "is_error": 1}
    ]


@pytest.mark.asyncio
async def test_captcha_for_other_user_changes_no_state():
    result = await run_fixture("vcode_other")
    assert result["error"] is None
    assert result["db"]["user_states"] == []
    assert _calls(result, "delete_message")


@pytest.mark.asyncio
async def test_captcha_missing_fields_raises_index_error():
    result = await run_fixture("vcode_missing_fields")
    assert result["error"] == "IndexError: list index out of range"


@pytest.mark.asyncio
async def test_topic_closed_notifies_user_and_records_status():
    result = await run_fixture("topic_closed")
    assert result["error"] is None
    assert "对话已经结束" in _calls(result, "send_message")[0]["args"][1]
    assert result["db"]["formn_status"] == [{"message_thread_id": 501, "status": "closed"}]


@pytest.mark.asyncio
async def test_topic_reopened_notifies_user_and_records_status():
    result = await run_fixture("topic_reopened")
    assert result["error"] is None
    assert "重新打开" in _calls(result, "send_message")[0]["args"][1]
    assert result["db"]["formn_status"] == [{"message_thread_id": 501, "status": "opened"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "chunks"),
    [("clear_0", []), ("clear_100", [100]), ("clear_250", [100, 100, 50])],
)
async def test_clear_chunks_and_maps(name, chunks):
    result = await run_fixture(name)
    assert result["error"] is None
    assert [len(call["args"][1]) for call in _calls(result, "delete_messages")] == chunks
    maps = result["db"]["message_maps"]
    # All-success baseline deletes every successfully deleted chunk's maps.
    assert len(maps) == 0


@pytest.mark.asyncio
async def test_clear_denied_for_non_admin():
    result = await run_fixture("clear_denied")
    assert result["error"] is None
    assert "没有权限" in _calls(result, "send_message")[0]["kwargs"].get("text", _calls(result, "send_message")[0]["args"][1] if len(_calls(result, "send_message")[0]["args"]) > 1 else "")
    assert _calls(result, "delete_forum_topic") == []


@pytest.mark.asyncio
async def test_broadcast_allowed_schedules_and_sends():
    result = await run_fixture("broadcast_allowed")
    assert result["error"] is None
    assert len(result["jobs"]) == 1
    assert len(_calls(result, "copy_message")) == 3


@pytest.mark.asyncio
async def test_broadcast_denied_for_non_admin():
    result = await run_fixture("broadcast_denied")
    assert result["error"] is None
    assert "没有权限" in _calls(result, "send_message")[0]["kwargs"].get("text", _calls(result, "send_message")[0]["args"][1] if len(_calls(result, "send_message")[0]["args"]) > 1 else "")
    assert result["jobs"] == []
