"""Small delayed-job helpers shared by the handlers."""

from __future__ import annotations

import datetime
from typing import Any

from .runtime.context import BotContext


async def _delete_message_cb(context: BotContext) -> None:
    job = context.job
    try:
        await context.bot.delete_message(job.chat_id, job.data)
    except Exception:  # noqa: BLE001, S110 - deletion is best-effort
        pass


async def delete_message_later(
    delay: float, chat_id: int, msg_id: int, context: BotContext
) -> str:
    name = f"deljob_{chat_id}_{msg_id}"
    context.job_queue.run_once(
        _delete_message_cb, delay, chat_id=chat_id, name=name, data=msg_id
    )
    return name


async def _ban_user_cb(context: BotContext) -> None:
    job = context.job
    user_id, minutes = job.data.split("-")
    ban_time = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(  # noqa: UP017
        minutes=int(minutes)
    )
    await context.bot.ban_chat_member(job.chat_id, int(user_id), ban_time)


async def ban_user_later(
    delay: float, chat_id: int, user_id: int, time: Any, context: BotContext
) -> str:
    name = f"banjob_{chat_id}_{user_id}"
    context.job_queue.run_once(
        _ban_user_cb, delay, chat_id=chat_id, name=name, data=f"{user_id}-{time}"
    )
    return name


def remove_job_if_exists(name: str, context: BotContext) -> bool:
    """Remove jobs with the given name.  Returns whether any were removed."""
    current_jobs = context.job_queue.get_jobs_by_name(name)
    if not current_jobs:
        return False
    for job in current_jobs:
        job.schedule_removal()
    return True
