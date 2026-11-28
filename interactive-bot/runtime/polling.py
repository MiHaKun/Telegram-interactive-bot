"""Bounded long-poll loop and update acknowledgement policy.

The loop deliberately separates "received" from "acknowledged": Telegram
confirms an offset as soon as a later request carries it, so the next request
may only advance after every update in the current batch has reached a
terminal state (completed, explicitly ignored, or logged as a business error
that will not be retried).
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from collections.abc import Awaitable, Callable, Mapping

from . import bot_api
from .models import InvalidUpdate, UpdateEvent, parse_update

logger = logging.getLogger(__name__)

Dispatch = Callable[[UpdateEvent], Awaitable[None]]
_STOPPED = object()


class InvalidBatch(ValueError):
    """A batch cannot be dispatched because at least one update lacks a valid id."""


def concurrency_limit() -> int:
    """Return PERF_CONCURRENT_UPDATES with the production default of zero."""
    try:
        return max(0, int(os.getenv("PERF_CONCURRENT_UPDATES", "0")))
    except ValueError:
        return 0


class Poller:
    def __init__(
        self,
        api: bot_api.BotAPI,
        dispatch: Dispatch,
        *,
        limit: int = 20,
        concurrency: int | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        jitter: Callable[[], float] | None = None,
    ) -> None:
        self._api = api
        self._dispatch = dispatch
        self.limit = max(1, min(int(limit), 20))
        self.concurrency = concurrency_limit() if concurrency is None else max(0, int(concurrency))
        self._sleep = sleep or asyncio.sleep
        self._jitter = jitter or (lambda: random.random() * 0.1)

    async def run(self, stop: asyncio.Event) -> None:
        offset: int | None = None
        backoff = 1.0
        while not stop.is_set():
            try:
                updates = await self._get_updates_or_stop(offset, stop)
                if updates is _STOPPED:
                    break
            except bot_api.RateLimited as error:
                logger.warning("getUpdates rate limited; retry_after=%s", error.retry_after)
                await self._wait_or_stop(error.retry_after, stop)
                continue
            except (bot_api.Conflict, bot_api.AuthError):
                raise
            except (bot_api.TransientError, bot_api.BadRequest) as error:
                logger.warning("getUpdates failed (%s); retrying in %.1fs", type(error).__name__, backoff)
                await self._wait_or_stop(self._delay(backoff), stop)
                backoff = min(backoff * 2, 30.0)
                continue
            except Exception:
                logger.exception("unexpected getUpdates failure")
                await self._wait_or_stop(self._delay(backoff), stop)
                backoff = min(backoff * 2, 30.0)
                continue

            backoff = 1.0
            if stop.is_set():
                break
            if not updates:
                # A valid empty batch confirms everything we had already sent;
                # drop the local offset so the next request starts from the
                # server's current pointer (matching the baseline behaviour).
                offset = None
                await asyncio.sleep(0)
                continue

            try:
                events = self._parse_batch(updates)
            except InvalidBatch as error:
                logger.error("rejected update batch: %s", error)
                await self._wait_or_stop(self._delay(backoff), stop)
                backoff = min(backoff * 2, 30.0)
                continue

            completed = await self._dispatch_batch(events, stop)
            if stop.is_set() or not completed:
                break
            offset = max(event.update_id for event in events) + 1
            await asyncio.sleep(0)

    async def _get_updates_or_stop(self, offset: int | None, stop: asyncio.Event):
        """Await one long poll, but abort the HTTP wait when shutdown starts.

        The request task is separate from the poller task so cancellation does
        not touch a handler that is already running.
        """
        getter = asyncio.create_task(
            self._api.get_updates(offset, timeout=25, limit=self.limit)
        )
        stopper = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait(
                {getter, stopper}, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            getter.cancel()
            stopper.cancel()
            await asyncio.gather(getter, stopper, return_exceptions=True)
            raise
        if getter in done:
            stopper.cancel()
            await asyncio.gather(stopper, return_exceptions=True)
            return await getter
        getter.cancel()
        await asyncio.gather(getter, return_exceptions=True)
        return _STOPPED

    def _delay(self, base: float) -> float:
        return max(0.0, base * (1.0 + self._jitter()))

    async def _wait_or_stop(self, delay: float, stop: asyncio.Event) -> None:
        waiter = asyncio.create_task(self._sleep(delay))
        stopper = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait({waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (waiter, stopper):
                if not task.done():
                    task.cancel()
            await asyncio.gather(waiter, stopper, return_exceptions=True)

    def _parse_batch(self, updates: list[dict[str, object]]) -> list[UpdateEvent]:
        seen: set[int] = set()
        events: list[UpdateEvent] = []
        # Validate the whole batch before dispatching anything; a batch with a
        # missing/non-integer id must not acknowledge its valid neighbours.
        for raw in updates:
            if not isinstance(raw, Mapping):
                raise InvalidBatch("update is not an object")
            update_id = raw.get("update_id")
            if not isinstance(update_id, int) or isinstance(update_id, bool):
                raise InvalidBatch("update_id is missing or not an integer")
            if update_id in seen:
                continue
            seen.add(update_id)
            try:
                events.append(parse_update(raw))
            except InvalidUpdate as error:
                logger.warning("ignoring malformed update id=%s: %s", update_id, error)
                events.append(UpdateEvent(update_id=update_id, kind="invalid"))
        return events

    async def _dispatch_batch(self, events: list[UpdateEvent], stop: asyncio.Event) -> bool:
        """Dispatch all events; return True only when every one is terminal."""
        if self.concurrency <= 0 or len(events) == 1:
            for event in events:
                if stop.is_set():
                    return False
                try:
                    await self._dispatch(event)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("update dispatch failed id=%s", event.update_id)
                    return False
            return True

        semaphore = asyncio.Semaphore(min(self.concurrency, len(events)))
        tails: dict[object, asyncio.Task] = {}
        tasks: list[asyncio.Task] = []

        async def run_one(event: UpdateEvent, previous: asyncio.Task | None) -> None:
            if previous is not None:
                await asyncio.gather(previous, return_exceptions=True)
            async with semaphore:
                if stop.is_set():
                    return
                await self._dispatch(event)

        for event in events:
            key = self._event_key(event)
            previous = tails.get(key)
            task = asyncio.create_task(run_one(event, previous))
            tails[key] = task
            tasks.append(task)

        results = await asyncio.gather(*tasks, return_exceptions=True)
        failures = [
            result
            for result in results
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError)
        ]
        for failure in failures:
            logger.error("update dispatch failed: %s", failure)
        return not failures

    @staticmethod
    def _event_key(event: UpdateEvent) -> object:
        message = event.effective_message
        chat = event.effective_chat
        if message is not None and chat is not None and chat.type in {"group", "supergroup"}:
            return ("topic", chat.id, message.message_thread_id or 0)
        user = event.effective_user
        return ("user", user.id if user is not None else event.update_id)
