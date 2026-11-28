"""Tests for the bounded long-poll loop (Task 2)."""

from __future__ import annotations

import asyncio
import importlib

import pytest

polling = importlib.import_module("interactive-bot.runtime.polling")
bot_api = importlib.import_module("interactive-bot.runtime.bot_api")
models = importlib.import_module("interactive-bot.runtime.models")

Poller = polling.Poller


def raw(update_id, *, text="hello", user_id=100):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1732800000,
            "chat": {"id": user_id, "type": "private", "first_name": "Alice"},
            "from": {"id": user_id, "is_bot": False, "first_name": "Alice"},
            "text": text,
        },
    }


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


async def _noop_sleep(delay):
    return None


def make_poller(api, dispatch=None, **kwargs):
    calls = []

    async def default_dispatch(event):
        calls.append(event)

    poller = Poller(
        api,
        dispatch if dispatch is not None else default_dispatch,
        sleep=kwargs.pop("sleep", _noop_sleep),
        jitter=kwargs.pop("jitter", lambda: 0.0),
        **kwargs,
    )
    return poller, calls


@pytest.mark.asyncio
async def test_offset_advances_only_after_batch():
    started = asyncio.Event()
    release = asyncio.Event()
    dispatched = []

    async def dispatch(event):
        dispatched.append(event.update_id)
        if event.update_id == 55:
            started.set()
            await release.wait()

    api = ScriptedAPI([[raw(51), raw(55)], []])
    poller, _ = make_poller(api, dispatch)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))

    await started.wait()
    await asyncio.sleep(0.02)
    assert len(api.calls) == 1
    assert dispatched == [51, 55]

    release.set()
    while len(api.calls) < 2:
        await asyncio.sleep(0)
    assert api.calls[1]["offset"] == 56
    stop.set()
    await task


@pytest.mark.asyncio
async def test_empty_poll_clears_confirmed_offset():
    api = ScriptedAPI([[raw(10)], [], [raw(5)], []])
    poller, calls = make_poller(api)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))

    while len(calls) < 2:
        await asyncio.sleep(0)
    assert [call["offset"] for call in api.calls[:3]] == [None, 11, None]
    stop.set()
    await task


@pytest.mark.asyncio
async def test_invalid_id_rejects_entire_batch():
    bad_batch = [{"update_id": None, "message": raw(51)["message"]}, raw(52)]
    api = ScriptedAPI([bad_batch, []])
    poller, calls = make_poller(api)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))

    while len(api.calls) < 2:
        await asyncio.sleep(0)
    assert calls == []
    assert api.calls[1]["offset"] is None
    stop.set()
    await task


@pytest.mark.asyncio
async def test_unknown_kind_with_valid_id_is_terminal():
    api = ScriptedAPI([[{"update_id": 60, "edited_message": {"message_id": 1}}], []])
    poller, calls = make_poller(api)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))

    while len(calls) < 1:
        await asyncio.sleep(0)
    assert calls[0].kind == "unknown"
    while len(api.calls) < 2:
        await asyncio.sleep(0)
    assert api.calls[1]["offset"] == 61
    stop.set()
    await task


@pytest.mark.asyncio
async def test_retry_after_backoff_reset_and_fatal_conflict():
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    api = ScriptedAPI(
        [
            bot_api.RateLimited(2.0),
            bot_api.TransientError("temporary"),
            bot_api.TransientError("temporary"),
            [raw(70)],
            [],
        ]
    )
    poller, calls = make_poller(api, sleep=record_sleep)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))

    while len(calls) < 1:
        await asyncio.sleep(0)
    assert sleeps == [2.0, 1.0, 2.0]
    while len(api.calls) < 5:
        await asyncio.sleep(0)
    stop.set()
    await task

    conflict_api = ScriptedAPI([bot_api.Conflict("other poller")])
    conflict_poller, _ = make_poller(conflict_api)
    with pytest.raises(bot_api.Conflict):
        await conflict_poller.run(asyncio.Event())


@pytest.mark.asyncio
async def test_stop_during_poll_never_acknowledges_unhandled_updates():
    release = asyncio.Event()
    entered = asyncio.Event()

    async def slow_updates():
        entered.set()
        await release.wait()
        return [raw(80)]

    api = ScriptedAPI([slow_updates])
    poller, calls = make_poller(api)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))

    await entered.wait()
    stop.set()
    release.set()
    await task

    assert calls == []
    assert len(api.calls) == 1


@pytest.mark.asyncio
async def test_batch_size_is_capped_at_twenty():
    api = ScriptedAPI([[], []])
    poller, _ = make_poller(api)
    stop = asyncio.Event()
    task = asyncio.create_task(poller.run(stop))
    while len(api.calls) < 1:
        await asyncio.sleep(0)
    assert api.calls[0]["limit"] == 20
    stop.set()
    await task
