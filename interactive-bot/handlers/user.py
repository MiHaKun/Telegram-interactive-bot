"""Business handlers shared by the legacy PTB entry and the new runtime.

Handlers take :class:`~interactive_bot.runtime.models.UpdateEvent` and
:class:`~interactive_bot.runtime.context.BotContext`.  Nothing in this module
imports ``telegram`` or ``telegram.ext``; the legacy entry supplies adapters.
"""

from __future__ import annotations

import asyncio
import html
import os
import random
import time
from pathlib import Path
from string import ascii_letters as letters
from typing import Any

from db import repository
from db.executor import run_db

from .. import (
    admin_group_id,
    admin_user_ids,
    app_name,
    disable_captcha,
    is_delete_topic_as_ban_forever,
    is_delete_user_messages,
    logger,
    message_interval,
    welcome_message,
)
from ..observability import stage_timer
from ..runtime import bot_api
from ..runtime.context import BotContext, InlineKeyboardButton, InlineKeyboardMarkup
from ..runtime.models import MessageEvent, UpdateEvent, UserIdentity
from ..services.captcha import image_choices
from ..services.cleanup import cleanup_old_message_maps
from ..services.memory_cache import avatar_cache, captcha_image_cache, rate_limit_ok
from ..services.update_processor import TokenBucket, user_lock
from ..utils import delete_message_later

BROADCAST_MAX_PARALLEL = 5
BROADCAST_PAGE_SIZE = 500
BROADCAST_RATE_PER_SECOND = 20
DELETE_MESSAGES_CHUNK = 100


def mention_html(user_id: int, name: str | None) -> str:
    """Return Telegram's HTML mention markup without importing PTB helpers."""
    safe_name = html.escape(str(name or ""), quote=False)
    return f'<a href="tg://user?id={int(user_id)}">{safe_name}</a>'


def _html_text(value: object) -> str:
    """Escape dynamic text interpolated into a Telegram HTML message."""
    return html.escape(str(value or ""), quote=False)


def _coerce_event(event):
    """Accept either the new model or a legacy PTB Update."""
    if isinstance(event, UpdateEvent):
        return event
    from .. import __main__ as legacy_entry

    return legacy_entry.event_from_ptb(event)


def _coerce_context(context):
    """Accept either BotContext or a legacy PTB Context-like object."""
    if isinstance(context, BotContext):
        return context
    from .. import __main__ as legacy_entry

    return legacy_entry._context_from_ptb(context)


def _message(event: UpdateEvent) -> MessageEvent:
    message = event.message
    if message is None:
        raise RuntimeError("message event has no message")
    return message


async def send_contact_card(
    ctx: BotContext,
    chat_id: int,
    message_thread_id: int | None,
    user: UserIdentity,
) -> None:
    buttons = [
        [
            InlineKeyboardButton(
                f"{'🏆 高级会员' if user.is_premium else '✈️ 普通会员'}",
                url="https://github.com/MiHaKun/Telegram-interactive-bot",
            )
        ]
    ]
    if user.username:
        buttons.append(
            [InlineKeyboardButton("👤 直接联络", url=f"https://t.me/{user.username}")]
        )

    caption = (
        f"👤 {mention_html(user.id, user.first_name)}\n\n"
        f"📱 {user.id}\n\n"
        f"🔗 @{user.username if user.username else '无'}"
    )
    photo_id = avatar_cache.get(user.id)
    if not photo_id:
        user_photo = await ctx.bot.get_user_profile_photos(user.id)
        if user_photo.total_count:
            photo_id = user_photo.photos[0][-1].file_id
            avatar_cache.set(user.id, photo_id)
    markup = InlineKeyboardMarkup.from_rows(buttons)
    if photo_id:
        await ctx.bot.send_photo(
            chat_id,
            photo_id,
            caption=caption,
            message_thread_id=message_thread_id,
            reply_markup=markup,
            parse_mode="HTML",
        )
    else:
        await ctx.bot.send_contact(
            chat_id,
            phone_number="11111",
            first_name=user.first_name or "",
            last_name=user.last_name,
            message_thread_id=message_thread_id,
            reply_markup=markup,
        )


async def start(event: UpdateEvent, ctx: BotContext) -> None:
    event = _coerce_event(event)
    ctx = _coerce_context(ctx)
    user = event.effective_user
    chat = event.effective_chat
    if user is None or chat is None:
        return
    await run_db(
        repository.get_or_create_user,
        user.id,
        user.first_name,
        user.last_name,
        user.username,
        user.is_premium,
    )
    if user.id in admin_user_ids:
        logger.info("%s(%s) is admin", user.first_name, user.id)
        try:
            bg = await ctx.bot.get_chat(admin_group_id)
            if bg.type in ("supergroup", "group"):
                logger.info("admin group is %s", bg.title)
        except Exception as error:  # noqa: BLE001 - configuration diagnostics
            logger.error("admin group error %s", error)
            await ctx.bot.send_message(
                chat_id=chat.id,
                text="⚠️⚠️后台管理群组设置错误，请检查配置。⚠️⚠️\n"
                f"你需要确保已经将机器人 @{ctx.bot.username} 邀请入管理群组并且给与了管理员权限。\n"
                f"错误细节：{_html_text(error)}\n",
                parse_mode="HTML",
            )
            return
        await ctx.bot.send_message(
            chat_id=chat.id,
            text=f"你好管理员 {_html_text(user.first_name)}({user.id})\n\n"
            f"欢迎使用 {app_name} 机器人。\n\n 目前你的配置完全正确。"
            f"可以在群组 <b> {_html_text(bg.title)} </b> 中使用机器人。",
            parse_mode="HTML",
        )
    else:
        await ctx.bot.send_message(
            chat_id=chat.id,
            text=f"{mention_html(user.id, user.full_name)} 同学：\n\n{welcome_message}",
            parse_mode="HTML",
        )


async def check_human(event: UpdateEvent, ctx: BotContext, user_state) -> bool:
    event = _coerce_event(event)
    ctx = _coerce_context(ctx)
    user = event.effective_user
    chat = event.effective_chat
    if user is None or chat is None:
        return True
    if not user_state.is_human:
        if (user_state.is_human_error_time or 0) > time.time() - 120:
            await ctx.bot.send_message(chat.id, "你已经被禁言,请稍后再尝试。")
            return False
        file_name = random.choice(image_choices())
        code = file_name.replace("image_", "").replace(".png", "")
        file = Path("./assets/imgs") / file_name
        codes = ["".join(random.sample(letters, 5)) for _ in range(7)]
        codes.append(code)
        random.shuffle(codes)

        photo = captcha_image_cache.get(code) or file
        buttons = [
            InlineKeyboardButton(text, callback_data=f"vcode_{text}_{user.id}")
            for text in codes
        ]
        button_matrix = [buttons[i : i + 4] for i in range(0, len(buttons), 4)]
        sent = await ctx.bot.send_photo(
            chat.id,
            photo,
            caption=f"{mention_html(user.id, user.first_name)}请选择图片中的文字。回答错误将无法联系客服。",
            reply_markup=InlineKeyboardMarkup.from_rows(button_matrix),
            parse_mode="HTML",
        )
        if sent.photo:
            biggest_photo = max(sent.photo, key=lambda item: item.file_size)
            captcha_image_cache.set(code, biggest_photo.file_id)
        await run_db(repository.set_user_vcode, user.id, code)
        await delete_message_later(60, chat.id, sent.message_id, ctx)
        return False
    return True


async def callback_query_vcode(event: UpdateEvent, ctx: BotContext) -> None:
    event = _coerce_event(event)
    ctx = _coerce_context(ctx)
    query = event.callback_query
    if query is None:
        return
    user = query.from_user
    data = query.data or ""
    if ctx.legacy_ptb:
        code = data.split("_")[1]
        user_id = data.split("_")[2]
    else:
        parts = data.split("_")
        if len(parts) < 3 or parts[0] != "vcode" or not parts[1] or not parts[2]:
            logger.warning("ignoring malformed captcha callback")
            return
        code = parts[1]
        user_id = parts[2]
    if user is None:
        logger.warning("ignoring captcha callback without sender")
        return
    if user_id == str(user.id):
        state = await run_db(repository.get_user_state, user.id)
        if code == state.vcode:
            await ctx.bot.answer_callback_query(query.id, "正确，欢迎。")
            chat = event.effective_chat
            if chat is not None:
                await ctx.bot.send_message(
                    chat.id,
                    f"{mention_html(user.id, user.first_name)} , 欢迎。",
                    parse_mode="HTML",
                )
            await run_db(repository.mark_user_human, user.id)
        else:
            await ctx.bot.answer_callback_query(query.id, "~错误~，禁言2分钟")
            await run_db(repository.set_user_captcha_error, user.id, time.time())
    if query.message is not None:
        try:
            await ctx.bot.delete_message(query.message.chat.id, query.message.message_id)
        except bot_api.BotAPIError:
            logger.debug("captcha callback message already gone", exc_info=True)


async def _send_media_group_later(ctx: BotContext) -> None:
    ctx = _coerce_context(ctx)
    job = ctx.job
    data = job.data
    if isinstance(data, dict):
        media_group_id = data["media_group_id"]
        from_chat_id = int(data["from_chat_id"])
        target_id = int(data["target_id"])
        direction = data["direction"]
    else:  # pragma: no cover - compatibility with the pre-refactor job format
        media_group_id = data
        _, from_chat_id, target_id, direction = job.name.split("_")[:4]
        from_chat_id = int(from_chat_id)
        target_id = int(target_id)

    media_group_msgs = await run_db(
        repository.get_media_group_messages, media_group_id, from_chat_id
    )
    if not media_group_msgs:
        return
    media_group_msgs = sorted(media_group_msgs, key=lambda message: message.message_id)

    if direction == "u2a":
        user = await run_db(repository.get_user_by_user_id, from_chat_id)
        message_thread_id = user.message_thread_id if user else None
    else:
        message_thread_id = None

    try:
        sents = await ctx.bot.copy_messages(
            chat_id=target_id,
            from_chat_id=from_chat_id,
            message_ids=[message.message_id for message in media_group_msgs],
            message_thread_id=message_thread_id,
        )
    except Exception:  # noqa: BLE001 - copy failure is terminal here
        logger.exception(
            "media group copy failed: group=%s direction=%s", media_group_id, direction
        )
        return

    expected = len(media_group_msgs)
    if not ctx.legacy_ptb and (
        len(sents) != expected
        or any(not isinstance(getattr(sent, "message_id", None), int) for sent in sents)
    ):
        logger.warning(
            "media group partial copy: group=%s direction=%s expected=%s got=%s; "
            "keeping staged rows for manual handling",
            media_group_id,
            direction,
            expected,
            len(sents),
        )
        return

    rows = []
    for sent, message in zip(sents, media_group_msgs):
        if direction == "u2a":
            rows.append((message.message_id, sent.message_id, from_chat_id))
        else:
            rows.append((sent.message_id, message.message_id, target_id))
    await run_db(repository.create_message_maps_batch, rows)
    await run_db(repository.delete_media_group_messages, media_group_id, from_chat_id)


async def send_media_group_later(
    ctx: BotContext,
    delay: float,
    chat_id: int,
    target_id: int,
    media_group_id: str,
    direction: str,
) -> str:
    if ctx.legacy_ptb:
        name = f"sendmediagroup_{chat_id}_{target_id}_{direction}"
    else:
        name = f"sendmediagroup_{chat_id}_{target_id}_{direction}_{media_group_id}"
    ctx.job_queue.run_once(
        _send_media_group_later,
        delay,
        chat_id=chat_id,
        name=name,
        data={
            "media_group_id": media_group_id,
            "from_chat_id": chat_id,
            "target_id": target_id,
            "direction": direction,
        },
    )
    return name


async def forwarding_message_u2a(event: UpdateEvent, ctx: BotContext) -> None:
    event = _coerce_event(event)
    ctx = _coerce_context(ctx)
    user = event.effective_user
    if user is None:
        return
    async with user_lock(None, user.id):
        await _forwarding_message_u2a(event, ctx)


async def _forwarding_message_u2a(event: UpdateEvent, ctx: BotContext) -> None:
    with stage_timer("handler", handler="u2a"):
        user = event.effective_user
        chat = event.effective_chat
        message = event.message
        if user is None or chat is None or message is None:
            return
        user_state = await run_db(repository.get_user_state, user.id)
        if not disable_captcha and not await check_human(event, ctx, user_state):
            return
        if message_interval and not rate_limit_ok(user.id, message_interval):
            await ctx.bot.send_message(chat.id, "请不要频繁发送消息。")
            return

        u = await run_db(
            repository.get_or_create_user,
            user.id,
            user.first_name,
            user.last_name,
            user.username,
            user.is_premium,
        )
        target_chat_id = admin_group_id
        message_thread_id = u.message_thread_id
        if message_thread_id:
            status = await run_db(repository.get_formn_status, message_thread_id)
            if status == "closed":
                await ctx.bot.send_message(
                    chat.id,
                    "客服已经关闭对话。如需联系，请利用其他途径联络客服回复和你的对话。",
                )
                return

        first_message_new_thread = False
        if not message_thread_id:
            formn = await ctx.bot.create_forum_topic(
                target_chat_id, name=f"{user.full_name}|{user.id}"
            )
            message_thread_id = formn.message_thread_id
            first_message_new_thread = True
            if message.media_group_id:
                await run_db(repository.set_user_thread, user.id, message_thread_id)
            await ctx.bot.send_message(
                target_chat_id,
                f"新的用户 {mention_html(user.id, user.full_name)} 开始了一个新的会话。",
                message_thread_id=message_thread_id,
                parse_mode="HTML",
            )
            await send_contact_card(ctx, target_chat_id, message_thread_id, user)

        params: dict[str, Any] = {"message_thread_id": message_thread_id}
        if message.reply_to_message_id is not None:
            group_message_id = await run_db(
                repository.find_message_map_by_user_chat,
                user.id,
                message.reply_to_message_id,
            )
            if group_message_id:
                params["reply_to_message_id"] = group_message_id

        try:
            if message.media_group_id:
                first = await run_db(
                    repository.add_media_group_message,
                    chat.id,
                    message.message_id,
                    message.media_group_id,
                    message.caption_html,
                )
                if first:
                    await send_media_group_later(
                        ctx,
                        5,
                        user.id,
                        target_chat_id,
                        message.media_group_id,
                        "u2a",
                    )
                return

            sent_msg = await ctx.bot.copy_message(
                chat_id=target_chat_id,
                from_chat_id=chat.id,
                message_id=message.message_id,
                **params,
            )
            if first_message_new_thread:
                await run_db(
                    repository.set_user_thread_and_create_map,
                    user.id,
                    message_thread_id,
                    message.message_id,
                    sent_msg.message_id,
                )
            else:
                await run_db(
                    repository.create_message_map,
                    message.message_id,
                    sent_msg.message_id,
                    user.id,
                )
        except bot_api.BadRequest:
            if is_delete_topic_as_ban_forever:
                await ctx.bot.send_message(
                    chat.id,
                    "发送失败，你的对话已经被客服删除。请联系客服重新打开对话。",
                )
            else:
                await run_db(repository.set_user_thread, user.id, 0)
                await ctx.bot.send_message(
                    chat.id,
                    "发送失败，你的对话已经被客服删除。请再发送一条消息用来激活对话。",
                )
        except Exception:  # noqa: BLE001 - business boundary replies to the user
            logger.exception("u2a forwarding failed for user %s", user.id)
            await ctx.bot.send_message(chat.id, "发送失败，请稍后重试。")


async def forwarding_message_a2u(event: UpdateEvent, ctx: BotContext) -> None:
    event = _coerce_event(event)
    ctx = _coerce_context(ctx)
    user = event.effective_user
    if user is None:
        return
    async with user_lock(None, user.id):
        await _forwarding_message_a2u(event, ctx)


async def _forwarding_message_a2u(event: UpdateEvent, ctx: BotContext) -> None:
    with stage_timer("handler", handler="a2u"):
        user = event.effective_user
        chat = event.effective_chat
        message = event.message
        if user is None or chat is None or message is None:
            logger.debug("ignoring admin message without sender or chat")
            return
        await run_db(
            repository.get_or_create_user,
            user.id,
            user.first_name,
            user.last_name,
            user.username,
            user.is_premium,
        )
        message_thread_id = message.message_thread_id
        if not message_thread_id:
            return

        found = await run_db(repository.get_user_by_thread, message_thread_id)
        user_id = found.user_id if found else 0
        if not user_id:
            logger.debug("admin message in unknown topic %s", message_thread_id)
            return

        if message.forum_topic_created is not None:
            await run_db(repository.set_formn_status, message_thread_id, "opened")
            return
        if message.forum_topic_closed:
            await ctx.bot.send_message(
                user_id, "对话已经结束。对方已经关闭了对话。你的留言将被忽略。"
            )
            await run_db(repository.set_formn_status, message_thread_id, "closed")
            return
        if message.forum_topic_reopened:
            await ctx.bot.send_message(user_id, "对方重新打开了对话。可以继续对话了。")
            await run_db(repository.set_formn_status, message_thread_id, "opened")
            return

        status = await run_db(repository.get_formn_status, message_thread_id)
        if status == "closed":
            await ctx.bot.send_message(
                chat.id,
                "对话已经结束。希望和对方联系，需要打开对话。",
                message_thread_id=message_thread_id,
            )
            return

        params: dict[str, Any] = {}
        if message.reply_to_message_id is not None:
            user_chat_message_id = await run_db(
                repository.find_message_map_by_group_chat, message.reply_to_message_id
            )
            if user_chat_message_id:
                params["reply_to_message_id"] = user_chat_message_id

        try:
            if message.media_group_id:
                first = await run_db(
                    repository.add_media_group_message,
                    chat.id,
                    message.message_id,
                    message.media_group_id,
                    message.caption_html,
                )
                if first:
                    await send_media_group_later(
                        ctx,
                        5,
                        chat.id,
                        user_id,
                        message.media_group_id,
                        "a2u",
                    )
                return

            sent_msg = await ctx.bot.copy_message(
                chat_id=user_id,
                from_chat_id=chat.id,
                message_id=message.message_id,
                **params,
            )
            await run_db(
                repository.create_message_map,
                sent_msg.message_id,
                message.message_id,
                user_id,
            )
        except Exception:  # noqa: BLE001 - business boundary replies to the user
            logger.exception("a2u forwarding failed for user %s", user_id)
            await ctx.bot.send_message(
                chat.id,
                "发送失败，请稍后重试。",
                message_thread_id=message.message_thread_id,
            )


async def clear(event: UpdateEvent, ctx: BotContext) -> None:
    event = _coerce_event(event)
    ctx = _coerce_context(ctx)
    user = event.effective_user
    chat = event.effective_chat
    message = event.message
    if user is None or chat is None or message is None:
        return
    if user.id not in admin_user_ids:
        await ctx.bot.send_message(chat.id, "你没有权限执行此操作。")
        return
    thread_id = message.message_thread_id
    if thread_id is None:
        return
    await ctx.bot.delete_forum_topic(chat.id, thread_id)
    if not is_delete_user_messages:
        return
    target = await run_db(repository.get_user_by_thread, thread_id)
    if not target:
        return
    message_ids = await run_db(repository.get_message_ids_for_user, target.user_id)
    deleted_ids = []
    failed_count = 0
    for offset in range(0, len(message_ids), DELETE_MESSAGES_CHUNK):
        chunk = message_ids[offset : offset + DELETE_MESSAGES_CHUNK]
        for attempt in range(3):
            try:
                await ctx.bot.delete_messages(target.user_id, chunk)
            except bot_api.RateLimited as error:
                if attempt == 2:
                    logger.warning("clear chunk rate limited: %s", error)
                    failed_count += len(chunk)
                    break
                await asyncio.sleep(error.retry_after)
            except bot_api.BadRequest as error:
                logger.warning("clear chunk failed: %s", error)
                failed_count += len(chunk)
                break
            else:
                deleted_ids.extend(chunk)
                break
    if deleted_ids:
        await run_db(
            repository.delete_message_maps_for_user, target.user_id, deleted_ids
        )
    if failed_count:
        logger.warning(
            "clear retained %s message maps for user %s after failed deletions",
            failed_count,
            target.user_id,
        )


async def _broadcast(ctx: BotContext) -> None:
    ctx = _coerce_context(ctx)
    data = ctx.job.data
    if isinstance(data, dict):
        msg_id = int(data["message_id"])
        chat_id = int(data["chat_id"])
    else:  # pragma: no cover - compatibility with old job data
        msg_id_text, chat_id_text = str(data).split("_")
        msg_id, chat_id = int(msg_id_text), int(chat_id_text)
    bucket = TokenBucket(BROADCAST_RATE_PER_SECOND)
    semaphore = asyncio.Semaphore(BROADCAST_MAX_PARALLEL)
    results = {"success": 0, "failed": 0, "rate_limited": 0, "failures": []}

    async def send_one(user) -> None:
        async with semaphore:
            await bucket.acquire()
            for attempt in range(3):
                try:
                    await ctx.bot.copy_message(
                        chat_id=user.user_id,
                        from_chat_id=chat_id,
                        message_id=msg_id,
                    )
                    results["success"] += 1
                    return
                except bot_api.RateLimited as error:
                    results["rate_limited"] += 1
                    if attempt == 2:
                        break
                    await asyncio.sleep(error.retry_after)
                except Exception as error:  # noqa: BLE001 - per-user retry isolation
                    if len(results["failures"]) < 100:
                        results["failures"].append((user.user_id, str(error)))
                    break
            results["failed"] += 1

    last_user_id = 0
    while True:
        users = await run_db(
            repository.get_users_page_after, BROADCAST_PAGE_SIZE, last_user_id
        )
        if not users:
            break
        await asyncio.gather(*(send_one(user) for user in users))
        last_user_id = users[-1].user_id

    logger.info(
        "broadcast done: success=%s failed=%s rate_limited=%s failures=%s",
        results["success"],
        results["failed"],
        results["rate_limited"],
        results["failures"][:10],
    )


async def broadcast(event: UpdateEvent, ctx: BotContext) -> None:
    event = _coerce_event(event)
    ctx = _coerce_context(ctx)
    user = event.effective_user
    chat = event.effective_chat
    message = event.message
    if user is None or chat is None or message is None:
        return
    if user.id not in admin_user_ids:
        await ctx.bot.send_message(chat.id, "你没有权限执行此操作。")
        return
    if message.reply_to_message_id is None:
        await ctx.bot.send_message(
            chat.id, "这条指令需要回复一条消息，被回复的消息将被广播。"
        )
        return
    ctx.job_queue.run_once(
        _broadcast,
        0,
        data={"message_id": message.reply_to_message_id, "chat_id": chat.id},
    )


async def _cleanup_job(ctx: BotContext) -> None:
    ctx = _coerce_context(ctx)
    result = await run_db(
        cleanup_old_message_maps,
        int(os.getenv("MESSAGE_MAP_RETENTION_DAYS", "90")),
    )
    logger.info("data cleanup: %s", result)
