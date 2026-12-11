import json
import logging
import os
import random
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, Message
from asyncpg import Pool

from app.image_compose import ASSETS_DIR, LOCAL_SPRITE_PREFIX, render_item_on_background
from app.images import get_item_effects, get_item_image
from app.llm_flavor import generate_flavor_line

logger = logging.getLogger(__name__)

MSK_TZ = ZoneInfo("Europe/Moscow")

CAPTION_LIMIT = 1024


def _as_photo_input(image_url: str) -> str | BufferedInputFile:
    if image_url.startswith(LOCAL_SPRITE_PREFIX):
        filename = image_url[len(LOCAL_SPRITE_PREFIX):]
        return BufferedInputFile.from_file(str(ASSETS_DIR / filename))
    return image_url


async def send_with_image_preview(
    bot: Bot,
    chat_id: int,
    text: str,
    image_url: str,
    background_key: str,
    message_thread_id: int | None = None,
) -> Message:
    photo: str | BufferedInputFile = _as_photo_input(image_url)
    try:
        composed = await render_item_on_background(image_url, background_key)
        photo = BufferedInputFile(composed, filename="auction.png")
    except Exception:
        logger.exception(
            "send_with_image_preview: failed to compose background, falling back to raw sprite URL"
        )

    if len(text) <= CAPTION_LIMIT:
        return await bot.send_photo(
            chat_id,
            photo=photo,
            caption=text,
            show_caption_above_media=True,
            message_thread_id=message_thread_id,
        )

    await bot.send_message(chat_id, text, message_thread_id=message_thread_id)
    return await bot.send_photo(chat_id, photo=photo, message_thread_id=message_thread_id)


def _notify_chat_id() -> int | None:
    raw = os.getenv("NOTIFY_CHAT_ID")
    return int(raw) if raw else None


def _notify_topic_id() -> int | None:
    raw = os.getenv("NOTIFY_TOPIC_ID")
    return int(raw) if raw else None


def format_msk_time(dt: datetime) -> str:
    return dt.astimezone(MSK_TZ).strftime("%d.%m %H:%M МСК")


def format_item_hashtag(item_name: str) -> str:
    """Turn an item name into a Telegram hashtag, e.g. "Rice Shirt" -> "#RiceShirt"."""
    words = re.findall(r"[\wа-яА-ЯёЁ]+", item_name)
    return "#" + "".join(word.capitalize() for word in words)


RESULTS_HEADLINES = [
    "🔨 Удар молотка! Лот ушёл с торгов",
    "🔨 Готово! Молоток опустился в последний раз",
    "🏆 Торги завершены — победитель определён",
    "🎉 Аукцион закрыт, лот нашёл нового хозяина",
    "🔔 Финальный удар молотка — сделка заключена",
    "✨ Ставки сделаны, аукцион завершён",
]


def random_results_headline() -> str:
    return random.choice(RESULTS_HEADLINES)


def _coerce_jsonb(value):
    """Legacy rows may hold a double-encoded JSON string; parse it back into a dict/list."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return value


# Pets and Buds are self-explanatory lot types — skip the effects block for them.
EFFECTS_EXEMPT_ITEM_TYPES = {"nft"}
EFFECTS_EXEMPT_ITEM_NAMES = {"pet", "bud", "buds"}


def format_item_effects(
    item_name: str, item_type: str, buffs: list[str], debuffs: list[str]
) -> str:
    """Caption lines describing the item's effects, or marking it as decor.

    Returns an empty string for exempt items (pets, buds).
    """
    if (
        item_type in EFFECTS_EXEMPT_ITEM_TYPES
        or item_name.strip().lower() in EFFECTS_EXEMPT_ITEM_NAMES
    ):
        return ""
    lines = []
    if buffs:
        lines.append("⚡ Бонус: " + "; ".join(buffs))
    if debuffs:
        lines.append("⛔ Штраф: " + "; ".join(debuffs))
    if not lines:
        lines.append("🎀 Декор — бонусов нет")
    return "\n".join(lines)


def format_bid(sfl_price, ingredients) -> str:
    ingredients = _coerce_jsonb(ingredients)
    if sfl_price:
        return "Ставка: Flower"
    if ingredients:
        names = [name for name, enabled in ingredients.items() if enabled]
        if names:
            return "Ставка: " + ", ".join(names)
    return "Ставка: —"


def _entry_bid(entry: dict) -> str:
    sfl = entry.get("sfl")
    if sfl:
        return f"{sfl} Flower"
    items = entry.get("items")
    if items:
        name, amount = next(iter(items.items()))
        return f"{amount} {name}"
    return "—"


def format_top_and_last(leaderboard: list[dict]) -> str:
    leaderboard = _coerce_jsonb(leaderboard)

    entries = sorted(
        (entry for entry in (leaderboard or []) if entry.get("rank") is not None),
        key=lambda entry: entry["rank"],
    )

    lines = [
        f"{entry['rank']}. {entry.get('username') or 'без ника'} — {_entry_bid(entry)}"
        for entry in entries
    ]
    return "\n".join(lines) if lines else "нет данных"


async def _with_flavor(text: str, api_key: str | None, context: str) -> str:
    line = await generate_flavor_line(api_key, context)
    if not line:
        return text
    return f"{text}\n\n<i>{line}</i>"


async def send_reminder(
    bot: Bot, pool: Pool, auction_id: str, routerai_api_key: str | None = None
) -> None:
    notify_chat_id = _notify_chat_id()
    if notify_chat_id is None:
        logger.warning(
            "NOTIFY_CHAT_ID is not configured, dropping reminder for auction_id=%s",
            auction_id,
        )
        return

    notify_topic_id = _notify_topic_id()

    row = await pool.fetchrow(
        """
        SELECT item_name, item_type, supply, sfl_price, ingredients, start_at
        FROM auctions WHERE auction_id = $1
        """,
        auction_id,
    )
    if row is None:
        logger.warning("send_reminder: auction not found: %s", auction_id)
        return

    item_name = row["item_name"]
    item_type = row["item_type"]
    buffs, debuffs = await get_item_effects(pool, item_name, item_type)
    effects = format_item_effects(item_name, item_type, buffs, debuffs)

    lines = [
        f"⏰ <b>{item_name}</b> ({item_type})",
        "",
        "Через час старт аукциона!",
        "",
        f"💰 {format_bid(row['sfl_price'], row['ingredients'])}",
        f"🎟 Лотов: {row['supply']}",
    ]
    if effects:
        lines.append(effects)
    lines += ["", f"🕑 Начало: {format_msk_time(row['start_at'])}"]
    text = "\n".join(lines)
    text = await _with_flavor(
        text, routerai_api_key, f"Через час стартует аукцион на {item_name}."
    )

    image_url = await get_item_image(pool, item_name, item_type)
    message = await send_with_image_preview(
        bot, notify_chat_id, text, image_url, auction_id, message_thread_id=notify_topic_id
    )

    await pool.execute(
        """
        INSERT INTO auction_notifications (auction_id, kind, chat_id, message_id, delete_at)
        VALUES ($1, 'reminder_1h', $2, $3, $4::timestamptz - interval '45 minutes')
        """,
        auction_id,
        notify_chat_id,
        message.message_id,
        row["start_at"],
    )


async def send_started(
    bot: Bot, pool: Pool, auction_id: str, routerai_api_key: str | None = None
) -> None:
    notify_chat_id = _notify_chat_id()
    if notify_chat_id is None:
        logger.warning(
            "NOTIFY_CHAT_ID is not configured, dropping started notification for auction_id=%s",
            auction_id,
        )
        return

    notify_topic_id = _notify_topic_id()

    row = await pool.fetchrow(
        "SELECT item_name, item_type, end_at FROM auctions WHERE auction_id = $1",
        auction_id,
    )
    if row is None:
        logger.warning("send_started: auction not found: %s", auction_id)
        return

    item_name = row["item_name"]
    item_type = row["item_type"]
    buffs, debuffs = await get_item_effects(pool, item_name, item_type)
    effects = format_item_effects(item_name, item_type, buffs, debuffs)

    lines = [
        f"🔨 <b>{item_name}</b>",
        "",
        "Аукцион стартовал! Успей сделать ставку.",
    ]
    if effects:
        lines += ["", effects]
    text = "\n".join(lines)
    text = await _with_flavor(
        text, routerai_api_key, f"Аукцион на {item_name} только что стартовал."
    )

    image_url = await get_item_image(pool, item_name, item_type)
    message = await send_with_image_preview(
        bot, notify_chat_id, text, image_url, auction_id, message_thread_id=notify_topic_id
    )

    await pool.execute(
        """
        INSERT INTO auction_notifications (auction_id, kind, chat_id, message_id, delete_at)
        VALUES ($1, 'started', $2, $3, $4)
        """,
        auction_id,
        notify_chat_id,
        message.message_id,
        row["end_at"],
    )


async def send_results_notification(
    bot: Bot, pool: Pool, auction_id: str, routerai_api_key: str | None = None
) -> bool:
    notify_chat_id = _notify_chat_id()
    if notify_chat_id is None:
        logger.warning(
            "NOTIFY_CHAT_ID is not configured, dropping results notification for auction_id=%s",
            auction_id,
        )
        return True

    notify_topic_id = _notify_topic_id()

    row = await pool.fetchrow(
        """
        SELECT a.item_name, a.item_type, r.participant_count, r.leaderboard
        FROM auction_results r
        JOIN auctions a ON a.auction_id = r.auction_id
        WHERE r.auction_id = $1
          AND r.participant_count IS NOT NULL
          AND r.leaderboard IS NOT NULL
        """,
        auction_id,
    )
    if row is None:
        logger.warning("send_results_notification: results not found: %s", auction_id)
        return False

    item_name = row["item_name"]
    item_type = row["item_type"]
    buffs, debuffs = await get_item_effects(pool, item_name, item_type)
    effects = format_item_effects(item_name, item_type, buffs, debuffs)

    lines = [
        random_results_headline(),
        "",
        f"<b>{item_name}</b>",
    ]
    if effects:
        lines.append(effects)
    lines += [
        "",
        f"👥 Участников: {row['participant_count']}",
        "",
        f"🏆 Результаты:\n{format_top_and_last(row['leaderboard'])}",
    ]
    text = "\n".join(lines)
    text = await _with_flavor(
        text, routerai_api_key, f"Аукцион на {item_name} завершился."
    )
    text += f"\n\n{format_item_hashtag(item_name)}"

    image_url = await get_item_image(pool, item_name, item_type)
    message = await send_with_image_preview(
        bot, notify_chat_id, text, image_url, auction_id, message_thread_id=notify_topic_id
    )

    await pool.execute(
        """
        INSERT INTO auction_notifications (auction_id, kind, chat_id, message_id, delete_at)
        VALUES ($1, 'results', $2, $3, NULL)
        """,
        auction_id,
        notify_chat_id,
        message.message_id,
    )
    return True


async def send_admin_alert(bot: Bot, admin_ids: list[int], text: str) -> None:
    if not admin_ids:
        logger.warning("ADMIN_IDS is not configured, dropping alert: %s", text)
        return

    for admin_id in admin_ids:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            logger.exception("send_admin_alert: failed to message admin_id=%s", admin_id)


async def delete_notification(bot: Bot, pool: Pool, auction_id: str, kind: str) -> None:
    row = await pool.fetchrow(
        """
        SELECT message_id, chat_id FROM auction_notifications
        WHERE auction_id = $1 AND kind = $2 AND deleted = false
        """,
        auction_id,
        kind,
    )
    if row is None:
        return

    try:
        await bot.delete_message(row["chat_id"], row["message_id"])
    except TelegramBadRequest:
        logger.debug(
            "delete_notification: message already gone auction_id=%s kind=%s",
            auction_id,
            kind,
        )

    await pool.execute(
        """
        UPDATE auction_notifications SET deleted = true
        WHERE auction_id = $1 AND kind = $2
        """,
        auction_id,
        kind,
    )
