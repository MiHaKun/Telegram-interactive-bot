"""Pure routing and update dispatch for the PTB-free runtime."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .context import BotContext
from .models import UpdateEvent, first_bot_command

logger = logging.getLogger(__name__)

Handler = Callable[[UpdateEvent, BotContext], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Route:
    name: str
    handler: Handler


def _matches_command(command: str | None, name: str, bot_username: str | None) -> bool:
    if not command:
        return False
    head, _, target = command.partition("@")
    if head.lower() != f"/{name.lower()}":
        return False
    if not target:
        return True
    return bool(bot_username) and target.lower() == bot_username.lower()


def select_route(
    event: UpdateEvent,
    *,
    bot_username: str | None,
    admin_group_id: int,
) -> Route | None:
    """Return the handler for an update, mirroring the legacy PTB filters.

    Private chats accept only ``/start`` (with an optional mention of this
    bot) or non-command messages.  The admin group accepts ``/clear`` and
    ``/broadcast`` commands or non-command messages.  Everything else is
    ignored rather than guessed at.
    """
    from ..handlers import user as handlers

    if event.kind == "callback_query":
        query = event.callback_query
        if query is not None and (query.data or "").startswith("vcode_"):
            return Route("captcha", handlers.callback_query_vcode)
        return None
    if event.kind != "message":
        return None

    message = event.message
    chat = event.effective_chat
    if message is None or chat is None:
        return None

    command = first_bot_command(message)
    if chat.type == "private":
        if _matches_command(command, "start", bot_username):
            return Route("start", handlers.start)
        if command is None:
            return Route("u2a", handlers.forwarding_message_u2a)
        return None

    if chat.id == admin_group_id and chat.type in {"group", "supergroup"}:
        if _matches_command(command, "clear", bot_username):
            return Route("clear", handlers.clear)
        if _matches_command(command, "broadcast", bot_username):
            return Route("broadcast", handlers.broadcast)
        if command is None:
            return Route("a2u", handlers.forwarding_message_a2u)
        return None

    return None


class Dispatcher:
    """Route updates to business handlers with a terminal error boundary."""

    def __init__(
        self,
        context: BotContext,
        *,
        bot_username: str | None,
        admin_group_id: int,
    ) -> None:
        self.context = context
        self.bot_username = bot_username
        self.admin_group_id = admin_group_id

    async def dispatch(self, event: UpdateEvent) -> None:
        route = select_route(
            event,
            bot_username=self.bot_username,
            admin_group_id=self.admin_group_id,
        )
        if route is None:
            logger.debug("ignoring update id=%s kind=%s", event.update_id, event.kind)
            return
        try:
            await route.handler(event, self.context)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Business failures are recorded once and are terminal for the
            # acknowledgement policy: do not retry a message that may already
            # have produced side effects.
            logger.exception(
                "business handler failed: route=%s update_id=%s",
                route.name,
                event.update_id,
            )
