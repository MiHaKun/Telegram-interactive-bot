"""Lifecycle, shutdown and scheduler tests for the PTB-free runtime."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
from datetime import datetime, timedelta
from datetime import time as datetime_time
from types import SimpleNamespace

import pytest

polling = importlib.import_module("interactive-bot.runtime.polling")
context_mod = importlib.import_module("interactive-bot.runtime.context")
handlers = importlib.import_module("interactive-bot.handlers.user")
runner = importlib.import_module("interactive-bot.runtime.runner")
scheduler_mod = importlib.import_module("interactive-bot.services.task_scheduler")


def raw(update_id, *, user_id=None, chat_id=None, chat_type="private", thread_id=None):
    user_id = user_id if user_id is not None else update_id
    chat_id = chat_id if chat_id is not None else user_id
    message = {
        "message_id": update_id,
        "date": 1732800000,
        "chat": {"id": chat_id, "type": chat_type, "first_name": "User"},
        "from": {"id": user_id, "is_bot": False, "first_name": "User"},
        "text": "hello",
    }
    if thread_id is not None:
        message["message_thread_id"] = thread_id
    return {"update_id": update_id, "message": message}


class ScriptedAPI:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def get_updates(self, offset, *, timeout=25, limit=20):
        self.calls.append({"offset": offset, "timeout": timeout, "limit": limit})
        if not self.responses:
            return []
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return await item()
        return item


def make_poller(api, dispatch, **kwargs):
    return polling.Poller(
        api,
        dispatch,
        sleep=kwargs.pop("sleep", lambda delay: asyncio.sleep(0)),
        jitter=kwargs.pop("jitter", lambda: 0.0),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_two_albums_for_same_chats_are_not_replaced():
    class Queue:
        def __init__(self):
            self.calls = []

        def run_once(self, callback, when, *, chat_id=None, name=None, data=None):
            self.calls.append({"callback": callback, "name": name, "data": data})
            return SimpleNamespace(name=name, data=data)

    queue = Queue()
    ctx = context_mod.BotContext(bot=object(), job_queue=queue)
    first = await handlers.send_media_group_later(ctx, 5, 11, -1001, "album-a", "u2a")
    second = await handlers.send_media_group_later(ctx, 5, 12, -1001, "album-b", "a2u")

    assert first != second
    assert first == "sendmediagroup_11_-1001_u2a_album-a"
    assert second == "sendmediagroup_12_-1001_a2u_album-b"
    assert [call["name"] for call in queue.calls] == [first, second]

    scheduler = scheduler_mod.TaskScheduler()
    scheduler.set_application(
        SimpleNamespace(bot=object(), user_data={}, chat_data={}, bot_data={})
    )
    seen = []

    async def callback(context):
        seen.append(context.job.name)

    scheduler.run_once(callback, 0, name=first, data="a")
    scheduler.run_once(callback, 0, name=second, data="b")
    await asyncio.sleep(0.05)
    assert seen == [first, second]


@pytest.mark.asyncio
async def test_same_topic_order_and_bounded_workers():
    batch = [
        raw(1, user_id=1, chat_id=-1001, chat_type="supergroup", thread_id=10),
        raw(2, user_id=2, chat_id=-1001, chat_type="supergroup", thread_id=10),
        raw(3, user_id=3),
        raw(4, user_id=4),
    ]
    api = ScriptedAPI([batch, []])
    started = []
    active = 0
    peak = 0
    release_first = asyncio.Event()

    async def dispatch(event):
        nonlocal active, peak
        started.append(event.update_id)
        active += 1
        peak = max(peak, active)
        try:
            if event.update_id == 1:
                await release_first.wait()
            else:
                await asyncio.sleep(0)
        finally:
            active -= 1

    poller = make_poller(api, dispatch, concurrency=2)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))
    for _ in range(100):
        if 3 in started:
            break
        await asyncio.sleep(0)

    assert 1 in started
    assert 3 in started
    assert 2 not in started  # same topic waits behind the first update
    assert peak <= 2

    release_first.set()
    for _ in range(100):
        if 2 in started:
            break
        await asyncio.sleep(0)
    assert 2 in started
    stop.set()
    await task


@pytest.mark.asyncio
async def test_concurrent_batch_does_not_confirm_past_unfinished_update():
    api = ScriptedAPI([[raw(51), raw(55)], []])
    release = asyncio.Event()
    started = []

    async def dispatch(event):
        started.append(event.update_id)
        if event.update_id == 51:
            await release.wait()

    poller = make_poller(api, dispatch, concurrency=2)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))
    for _ in range(100):
        if 55 in started:
            break
        await asyncio.sleep(0)

    await asyncio.sleep(0.02)
    assert len(api.calls) == 1

    release.set()
    for _ in range(100):
        if len(api.calls) >= 2:
            break
        await asyncio.sleep(0)
    assert api.calls[1]["offset"] == 56
    stop.set()
    await task


class Clock:
    def __init__(self):
        self.current = datetime(2026, 1, 1, 2, 59, 59)

    def now(self):
        return self.current

    async def sleep(self, seconds):
        self.current += timedelta(seconds=seconds)
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_daily_cleanup_rearms_after_failure():
    clock = Clock()
    scheduler = scheduler_mod.TaskScheduler(now=clock.now, sleep=clock.sleep)
    scheduler.set_application(
        SimpleNamespace(bot=object(), user_data={}, chat_data={}, bot_data={})
    )
    calls = []

    async def cleanup(context):
        calls.append(context.job.name)
        if len(calls) == 1:
            raise RuntimeError("transient cleanup failure")

    scheduler.run_daily(cleanup, datetime_time(hour=3, minute=0), name="daily-cleanup")
    await scheduler.start()
    for _ in range(100):
        if len(calls) >= 2:
            break
        await asyncio.sleep(0)

    assert len(calls) >= 2
    await scheduler.stop()


class FakeRunnerAPI:
    def __init__(self, batch, *, webhook_url=""):
        self.batch = batch
        self.webhook_url = webhook_url
        self.calls = []
        self.closed = False
        self.updates = 0
        self.never = asyncio.Event()

    async def call(self, method, payload):
        self.calls.append(method)
        if method == "getMe":
            return {"username": "unit_test_bot"}
        if method == "getWebhookInfo":
            return {"url": self.webhook_url}
        return {}

    async def get_updates(self, offset, *, timeout=25, limit=20):
        self.updates += 1
        if self.updates == 1:
            return self.batch
        await self.never.wait()

    async def close(self):
        self.closed = True


class BlockingDispatcher:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.dispatched = []

    async def dispatch(self, event):
        self.started.set()
        await self.release.wait()
        self.dispatched.append(event.update_id)


@pytest.mark.asyncio
async def test_signal_shutdown_drains_started_work_and_closes_clients(monkeypatch):
    api = FakeRunnerAPI([raw(1)])
    dispatcher = BlockingDispatcher()
    stop = asyncio.Event()
    scheduler = scheduler_mod.TaskScheduler()
    db_closed = []
    executor_shutdown = []
    monkeypatch.setattr(runner.database, "close", lambda: db_closed.append(True))
    monkeypatch.setattr(
        runner.executor, "shutdown", lambda wait=True: executor_shutdown.append(wait)
    )

    task = asyncio.create_task(
        runner.run_bot_async(
            api=api,
            scheduler=scheduler,
            dispatcher=dispatcher,
            stop_event=stop,
            install_signals=False,
            shutdown_budget=1,
        )
    )
    await asyncio.wait_for(dispatcher.started.wait(), timeout=1)
    stop.set()
    await asyncio.sleep(0.01)
    assert not dispatcher.release.is_set()
    dispatcher.release.set()

    assert await asyncio.wait_for(task, timeout=2) == 0
    assert dispatcher.dispatched == [1]
    assert api.closed is True
    assert api.updates == 1  # no request after the stop signal
    assert db_closed == [True]
    assert executor_shutdown == [True]
    assert scheduler._started is False


@pytest.mark.asyncio
async def test_production_runtime_imports_without_ptb(monkeypatch):
    assert importlib.util.find_spec("telegram") is None
    importlib.import_module("interactive-bot.__main__")

    api = FakeRunnerAPI([])
    monkeypatch.setattr(runner.database, "close", lambda: None)
    monkeypatch.setattr(runner.executor, "shutdown", lambda wait=True: None)
    stop = asyncio.Event()
    task = asyncio.create_task(
        runner.run_bot_async(
            api=api,
            scheduler=scheduler_mod.TaskScheduler(),
            dispatcher=BlockingDispatcher(),
            stop_event=stop,
            install_signals=False,
            shutdown_budget=1,
        )
    )
    await asyncio.sleep(0.02)
    stop.set()
    assert await asyncio.wait_for(task, timeout=2) == 0
    assert api.closed is True


@pytest.mark.asyncio
async def test_startup_refuses_webhook(monkeypatch):
    api = FakeRunnerAPI([], webhook_url="https://example.test/hook")
    monkeypatch.setattr(runner.database, "close", lambda: None)
    monkeypatch.setattr(runner.executor, "shutdown", lambda wait=True: None)
    code = await runner.run_bot_async(
        api=api,
        scheduler=scheduler_mod.TaskScheduler(),
        dispatcher=BlockingDispatcher(),
        stop_event=asyncio.Event(),
        install_signals=False,
    )
    assert code == 3
    assert api.closed is True
