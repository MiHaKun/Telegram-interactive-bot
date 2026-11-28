"""Long-running entry point for the PTB-free runtime.

The runner owns the process lifecycle: startup checks, scheduler startup,
polling, signal-driven shutdown, and the ordering of database/client cleanup.
Business code stays in :mod:`interactive_bot.handlers.user`; this module only
wires the transport, dispatcher and bounded resources together.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Mapping
from datetime import time as time_of_day
from types import SimpleNamespace

from db import database
from db.executor import executor

from .. import admin_group_id, bot_token
from ..handlers import user as handlers
from ..services.cleanup import enabled as cleanup_enabled
from ..services.task_scheduler import TaskScheduler
from ..services.update_processor import concurrency_limit
from . import bot_api
from .context import BotContext, HTTPBotPort
from .dispatcher import Dispatcher
from .polling import Poller

logger = logging.getLogger(__name__)

CLEANUP_HOUR = 3
CLEANUP_MINUTE = 0
SHUTDOWN_BUDGET_SECONDS = 20.0


def _install_signal_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, stop.set)
        except (NotImplementedError, RuntimeError):
            # Non-main thread or a platform without signal handlers: the
            # caller's explicit stop event remains the only shutdown source.
            logger.debug("signal handler unavailable for %s", signum)


async def _startup_checks(api: bot_api.BotAPI) -> tuple[str, int]:
    """Validate bot identity and confirm that no webhook is configured."""
    me = await api.call("getMe", {})
    if not isinstance(me, Mapping) or not me.get("username"):
        logger.error("getMe did not return a usable bot identity")
        return "", 2
    webhook = await api.call("getWebhookInfo", {})
    if not isinstance(webhook, Mapping):
        logger.error("getWebhookInfo did not return an object")
        return "", 2
    if webhook.get("url"):
        logger.error("a webhook is configured for this bot; refusing to poll")
        return "", 3
    return str(me["username"]), 0


async def run_bot_async(
    *,
    api: bot_api.BotAPI | None = None,
    scheduler: TaskScheduler | None = None,
    dispatcher: Dispatcher | None = None,
    stop_event: asyncio.Event | None = None,
    install_signals: bool = True,
    shutdown_budget: float = SHUTDOWN_BUDGET_SECONDS,
) -> int:
    """Run one bot process and return a process exit code.

    Dependency injection is for lifecycle tests and the transition A/B; the
    production ``run_bot`` path uses the real HTTPX client and scheduler.
    """
    api = api or bot_api.BotAPI(bot_token)
    scheduler = scheduler or TaskScheduler()
    stop = stop_event or asyncio.Event()
    poller_task: asyncio.Task | None = None
    stop_task: asyncio.Task | None = None
    result = 0
    try:
        try:
            username, startup_code = await _startup_checks(api)
        except bot_api.BotAPIError:
            logger.exception("bot startup check failed")
            return 2
        if startup_code:
            return startup_code

        bot = HTTPBotPort(api, username=username)
        application = SimpleNamespace(
            bot=bot, user_data={}, chat_data={}, bot_data={}
        )
        scheduler.set_application(application)
        scheduler.set_context_factory(
            lambda job: BotContext(
                bot=bot,
                job_queue=scheduler,
                job=job,
                application=application,
            )
        )
        if cleanup_enabled():
            scheduler.run_daily(
                handlers._cleanup_job,
                time=time_of_day(hour=CLEANUP_HOUR, minute=CLEANUP_MINUTE),
            )
        await scheduler.start()

        context = BotContext(bot=bot, job_queue=scheduler, application=application)
        active_dispatcher = dispatcher or Dispatcher(
            context,
            bot_username=username,
            admin_group_id=admin_group_id,
        )
        poller = Poller(
            api,
            active_dispatcher.dispatch,
            concurrency=concurrency_limit(),
        )
        if install_signals:
            _install_signal_handlers(stop)

        poller_task = asyncio.create_task(poller.run(stop))
        stop_task = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait(
            {poller_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if poller_task in done:
            error = poller_task.exception()
            if error is not None:
                raise error

        stop.set()
        try:
            await asyncio.wait_for(poller_task, timeout=shutdown_budget)
        except TimeoutError:
            logger.warning(
                "shutdown budget exhausted after %.1fs; cancelling remaining work",
                shutdown_budget,
            )
            poller_task.cancel()
            await asyncio.gather(poller_task, return_exceptions=True)
            result = 1
        except (bot_api.Conflict, bot_api.AuthError):
            logger.exception("fatal polling error")
            result = 1
        except Exception:
            logger.exception("poller failed during shutdown")
            result = 1
    except (bot_api.Conflict, bot_api.AuthError):
        logger.exception("fatal startup or polling error")
        result = 1
    except Exception:
        logger.exception("runtime failed")
        result = 1
    finally:
        stop.set()
        if stop_task is not None and not stop_task.done():
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
        try:
            await scheduler.stop(wait=True)
        except Exception:
            logger.exception("scheduler shutdown failed")
        try:
            await asyncio.to_thread(executor.shutdown, wait=True)
        except Exception:
            logger.exception("database executor shutdown failed")
        try:
            await asyncio.to_thread(database.close)
        except Exception:
            logger.exception("database close failed")
        try:
            await api.close()
        except Exception:
            logger.exception("HTTP client close failed")
    return result


def run_bot() -> int:
    """Synchronous process entry point used by ``BOT_RUNTIME=lite``."""
    return asyncio.run(run_bot_async())
