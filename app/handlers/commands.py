import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from asyncpg import Pool

from app.config import Config
from app.images import get_item_effects, get_item_image
from app.jobs.auctions import schedule_all_pending
from app.jobs.notifications import (
    format_bid,
    format_item_effects,
    format_msk_time,
    send_with_image_preview,
)
from app.llm_flavor import generate_flavor_line

logger = logging.getLogger(__name__)

router = Router(name="commands")

JOB_PREFIXES = ("reminder_", "started_", "delete_")

TEST_NOTIFICATION_TYPES = ("reminder", "started")

def _is_admin(message: Message, config: Config) -> bool:
    return message.from_user is not None and message.from_user.id in config.admin_ids


def get_scheduler_summary(scheduler: AsyncIOScheduler) -> dict:
    jobs = scheduler.get_jobs()

    counts = {prefix: 0 for prefix in JOB_PREFIXES}
    for job in jobs:
        for prefix in JOB_PREFIXES:
            if job.id.startswith(prefix):
                counts[prefix] += 1
                break

    next_run = min(
        (job.next_run_time for job in jobs if job.next_run_time is not None),
        default=None,
    )

    return {"total": len(jobs), "counts": counts, "next_run": next_run}


@router.message(Command("ping"))
async def cmd_ping(message: Message) -> None:
    await message.answer("pong")


@router.message(Command("status"))
async def cmd_status(message: Message, scheduler: AsyncIOScheduler, config: Config) -> None:
    if not _is_admin(message, config):
        return

    summary = get_scheduler_summary(scheduler)

    lines = [f"Всего job'ов: {summary['total']}"]
    for prefix in JOB_PREFIXES:
        lines.append(f"  {prefix}*: {summary['counts'][prefix]}")
    next_run = summary["next_run"]
    lines.append(
        f"Ближайший запуск: {next_run.isoformat() if next_run else 'нет запланированных'}"
    )

    await message.answer("\n".join(lines))


@router.message(Command("update_auctions"))
async def cmd_update_auctions(
    message: Message,
    bot: Bot,
    db_pool: Pool,
    scheduler: AsyncIOScheduler,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return

    await schedule_all_pending(bot, db_pool, scheduler, config)
    summary = get_scheduler_summary(scheduler)
    await message.answer(
        "✅ Расписание обновлено по данным из БД.\n"
        f"Всего job'ов в шедулере: {summary['total']}"
    )


@router.message(Command("next_auction"))
async def cmd_next_auction(
    message: Message,
    bot: Bot,
    db_pool: Pool,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return

    row = await db_pool.fetchrow(
        """
        SELECT item_name, item_type, supply, sfl_price, ingredients, start_at
        FROM auctions
        WHERE start_at > now()
        ORDER BY start_at ASC
        LIMIT 1
        """
    )
    if row is None:
        await message.answer("Нет запланированных аукционов.")
        return

    item_name = row["item_name"]
    item_type = row["item_type"]
    buffs, debuffs = await get_item_effects(db_pool, item_name, item_type)
    effects = format_item_effects(item_name, item_type, buffs, debuffs)

    lines = [
        "Ближайший аукцион",
        "",
        f"⏰ <b>{item_name}</b> ({item_type})",
        "",
        f"💰 {format_bid(row['sfl_price'], row['ingredients'])}",
        f"🎟 Лотов: {row['supply']}",
    ]
    if effects:
        lines.append(effects)
    lines += ["", f"🕑 Начало: {format_msk_time(row['start_at'])}"]
    caption = "\n".join(lines)

    flavor_line = await generate_flavor_line(
        config.routerai_api_key, f"Ближайший аукцион на {item_name}."
    )
    if flavor_line:
        caption += f"\n\n<i>{flavor_line}</i>"

    image_url = await get_item_image(db_pool, item_name, item_type)
    chat_id = message.chat.id

    try:
        await send_with_image_preview(
            bot, chat_id, caption, image_url, item_name,
            message_thread_id=config.notify_topic_id,
        )
    except Exception:
        logger.exception("next_auction: failed to send preview, falling back to text")
        await message.answer(caption)


@router.message(Command("test_notification"))
async def cmd_test_notification(
    message: Message,
    command: CommandObject,
    bot: Bot,
    db_pool: Pool,
    config: Config,
) -> None:
    if not _is_admin(message, config):
        return

    notification_type = (command.args or "reminder").strip().lower()

    if notification_type not in TEST_NOTIFICATION_TYPES:
        await message.answer(
            "Неизвестный тип уведомления. Доступные варианты: "
            + ", ".join(TEST_NOTIFICATION_TYPES)
        )
        return

    if config.notify_chat_id is None:
        await message.answer("NOTIFY_CHAT_ID не настроен.")
        return

    row = await db_pool.fetchrow(
        """
        SELECT item_name, item_type FROM auctions
        WHERE item_name IS NOT NULL
        ORDER BY start_at ASC NULLS LAST
        LIMIT 1
        """
    )
    if row is None:
        await message.answer("В таблице auctions нет ни одной записи для теста.")
        return

    item_name = row["item_name"]
    item_type = row["item_type"]
    buffs, debuffs = await get_item_effects(db_pool, item_name, item_type)
    effects = format_item_effects(item_name, item_type, buffs, debuffs)
    image_url = await get_item_image(db_pool, item_name, item_type)

    if notification_type == "reminder":
        start_at = datetime.now(timezone.utc) + timedelta(hours=1)
        lines = [
            f"⏰ <b>{item_name}</b> ({item_type})",
            "",
            "Через час старт аукциона!",
            "",
            f"💰 {format_bid(1, None)}",
            "🎟 Лотов: 50",
        ]
        if effects:
            lines.append(effects)
        lines += ["", f"🕑 Начало: {format_msk_time(start_at)}"]
    else:
        lines = [
            f"🔨 <b>{item_name}</b>",
            "",
            "Аукцион стартовал! Успей сделать ставку.",
        ]
        if effects:
            lines += ["", effects]
    caption = "\n".join(lines)

    try:
        await send_with_image_preview(
            bot, config.notify_chat_id, caption, image_url, item_name,
            message_thread_id=config.notify_topic_id,
        )
    except Exception:
        logger.exception("test_notification: failed to send preview, falling back to text")
        await bot.send_message(
            config.notify_chat_id, caption, message_thread_id=config.notify_topic_id
        )

    await message.answer(f"Тестовое уведомление '{notification_type}' отправлено.")
