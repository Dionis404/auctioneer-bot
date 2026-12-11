from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile

from app.jobs.notifications import (
    _as_photo_input,
    delete_notification,
    format_bid,
    format_item_effects,
    format_item_hashtag,
    format_msk_time,
    send_admin_alert,
    send_reminder,
    send_results_notification,
    send_started,
)


@pytest.fixture(autouse=True)
def _mock_background_compose(monkeypatch):
    async def fake_render(image_url, background_key):
        return b"fake-png-bytes"

    monkeypatch.setattr(
        "app.jobs.notifications.render_item_on_background", fake_render
    )


def test_as_photo_input_passes_through_http_url():
    assert _as_photo_input("https://example.com/sprite.png") == "https://example.com/sprite.png"


def test_as_photo_input_loads_local_sprite_as_buffered_file():
    result = _as_photo_input("local:fallback.png")
    assert isinstance(result, BufferedInputFile)


def test_format_msk_time_converts_utc_to_moscow():
    dt = datetime(2026, 8, 2, 10, 0, tzinfo=timezone.utc)

    result = format_msk_time(dt)

    assert result == "02.08 13:00 МСК"


def test_format_bid_uses_flower_when_sfl_price_flag_is_true():
    assert format_bid(1, None) == "Ставка: Flower"


def test_format_bid_lists_enabled_ingredients_when_sfl_flag_is_false():
    assert format_bid(0, {"Gem": 1, "Wood": 0}) == "Ставка: Gem"


def test_format_bid_dash_when_no_price_or_ingredients():
    assert format_bid(0, None) == "Ставка: —"


def test_format_bid_parses_double_encoded_json_string():
    import json

    ingredients_str = json.dumps({"Gem": 1, "Wood": 0})

    assert format_bid(0, ingredients_str) == "Ставка: Gem"


def test_format_item_hashtag_strips_spaces():
    assert format_item_hashtag("Rice Shirt") == "#RiceShirt"


def test_format_item_hashtag_single_word():
    assert format_item_hashtag("Floater") == "#Floater"


def test_format_item_hashtag_strips_punctuation():
    assert format_item_hashtag("Genie's Lamp!") == "#GenieSLamp"


def test_format_item_effects_joins_multiple_buffs():
    assert format_item_effects("Chef Apron", "wearable", ["+20% к прибыли", "+0.1 урожая"], []) == (
        "⚡ Бонус: +20% к прибыли; +0.1 урожая"
    )


def test_format_item_effects_shows_debuffs_on_separate_line():
    assert format_item_effects(
        "Devil Wings", "wearable", ["+20% к прибыли"], ["-50% к скорости"]
    ) == "⚡ Бонус: +20% к прибыли\n⛔ Штраф: -50% к скорости"


def test_format_item_effects_marks_decor_when_empty():
    assert format_item_effects("Corn Onesie", "wearable", [], []) == (
        "🎀 Декор — бонусов нет"
    )


def test_format_item_effects_skips_pets_and_buds():
    assert format_item_effects("Pet", "nft", [], []) == ""
    assert format_item_effects("Pet", "nft", ["+10% к удаче"], []) == ""
    assert format_item_effects("Bud", "nft", [], []) == ""


class FakeAuctionPool:
    """Fake pool for send_reminder / send_started, backed by an auctions row."""

    def __init__(self, row, sprite_row=None, buff_rows=None):
        self._row = row
        self._sprite_row = sprite_row
        self._buff_rows = buff_rows or []
        self.executed = []

    async def fetchrow(self, query, *args):
        if "sfl_items" in query:
            return self._sprite_row
        return self._row

    async def fetch(self, query, *args):
        return self._buff_rows

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "INSERT 0 1"


def _patch_notify_chat_id(monkeypatch, value):
    import app.jobs.notifications as notifications

    monkeypatch.setattr(notifications, "_notify_chat_id", lambda: value)


async def test_send_reminder_zero_price_uses_ingredients(monkeypatch):
    _patch_notify_chat_id(monkeypatch, 555)

    bot = AsyncMock()
    bot.send_photo.return_value.message_id = 111
    start_at = datetime.now(timezone.utc) + timedelta(hours=1)
    row = {
        "item_name": "Goblin Mask",
        "item_type": "wearable",
        "supply": 200,
        "sfl_price": 0,
        "ingredients": {"Gem": 1, "Wood": 0},
        "start_at": start_at,
    }
    pool = FakeAuctionPool(row)

    await send_reminder(bot, pool, "auction-1")

    bot.send_photo.assert_awaited_once()
    _, kwargs = bot.send_photo.await_args
    assert kwargs["show_caption_above_media"] is True
    assert isinstance(kwargs["photo"], BufferedInputFile)
    text = kwargs["caption"]
    assert "Goblin Mask" in text
    assert "Ставка: Gem" in text
    assert "Wood" not in text

    insert_calls = [c for c in pool.executed if "reminder_1h" in c[0]]
    assert len(insert_calls) == 1
    args = insert_calls[0][1]
    assert args == ("auction-1", 555, 111, start_at)


async def test_send_reminder_sfl_flag_true(monkeypatch):
    _patch_notify_chat_id(monkeypatch, 555)

    bot = AsyncMock()
    bot.send_photo.return_value.message_id = 222
    row = {
        "item_name": "Genie Lamp",
        "item_type": "nft",
        "supply": 50,
        "sfl_price": 1,
        "ingredients": None,
        "start_at": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    pool = FakeAuctionPool(row)

    await send_reminder(bot, pool, "auction-2")

    text = bot.send_photo.await_args.kwargs["caption"]
    assert "Ставка: Flower" in text


def _buff_row(ru, en=None, is_debuff=False):
    return {"short_description_ru": ru, "short_description": en, "is_debuff": is_debuff}


async def test_send_reminder_includes_buff_line(monkeypatch):
    _patch_notify_chat_id(monkeypatch, 555)

    bot = AsyncMock()
    bot.send_photo.return_value.message_id = 112
    row = {
        "item_name": "Chef Apron",
        "item_type": "wearable",
        "supply": 100,
        "sfl_price": 1,
        "ingredients": None,
        "start_at": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    pool = FakeAuctionPool(row, buff_rows=[_buff_row("+20% к прибыли", "+20% profit")])

    await send_reminder(bot, pool, "auction-3")

    text = bot.send_photo.await_args.kwargs["caption"]
    assert "⚡ Бонус: +20% к прибыли" in text


async def test_send_reminder_includes_debuff_line(monkeypatch):
    _patch_notify_chat_id(monkeypatch, 555)

    bot = AsyncMock()
    bot.send_photo.return_value.message_id = 114
    row = {
        "item_name": "Devil Wings",
        "item_type": "wearable",
        "supply": 100,
        "sfl_price": 1,
        "ingredients": None,
        "start_at": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    pool = FakeAuctionPool(
        row,
        buff_rows=[_buff_row("-50% к скорости", "-50% speed", is_debuff=True)],
    )

    await send_reminder(bot, pool, "auction-5")

    text = bot.send_photo.await_args.kwargs["caption"]
    assert "⛔ Штраф: -50% к скорости" in text


async def test_send_reminder_skips_effects_for_pets(monkeypatch):
    _patch_notify_chat_id(monkeypatch, 555)

    bot = AsyncMock()
    bot.send_photo.return_value.message_id = 115
    row = {
        "item_name": "Pet",
        "item_type": "nft",
        "supply": 50,
        "sfl_price": 1,
        "ingredients": None,
        "start_at": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    pool = FakeAuctionPool(row)

    await send_reminder(bot, pool, "auction-6")

    text = bot.send_photo.await_args.kwargs["caption"]
    assert "Бонус" not in text
    assert "Штраф" not in text
    assert "Декор" not in text


async def test_send_reminder_marks_decor_when_no_buffs(monkeypatch):
    _patch_notify_chat_id(monkeypatch, 555)

    bot = AsyncMock()
    bot.send_photo.return_value.message_id = 113
    row = {
        "item_name": "Corn Onesie",
        "item_type": "wearable",
        "supply": 100,
        "sfl_price": 1,
        "ingredients": None,
        "start_at": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    pool = FakeAuctionPool(row)

    await send_reminder(bot, pool, "auction-4")

    text = bot.send_photo.await_args.kwargs["caption"]
    assert "🎀 Декор — бонусов нет" in text


async def test_send_reminder_appends_flavor_line_when_available(monkeypatch):
    _patch_notify_chat_id(monkeypatch, 555)

    async def fake_flavor(api_key, context):
        assert api_key == "router-key"
        return "Азарт зашкаливает!"

    monkeypatch.setattr(
        "app.jobs.notifications.generate_flavor_line", fake_flavor
    )

    bot = AsyncMock()
    bot.send_photo.return_value.message_id = 444
    row = {
        "item_name": "Goblin Mask",
        "item_type": "wearable",
        "supply": 200,
        "sfl_price": 1,
        "ingredients": None,
        "start_at": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    pool = FakeAuctionPool(row)

    await send_reminder(bot, pool, "auction-1", routerai_api_key="router-key")

    text = bot.send_photo.await_args.kwargs["caption"]
    assert "Азарт зашкаливает!" in text


async def test_send_reminder_falls_back_to_plain_text_when_flavor_unavailable(monkeypatch):
    _patch_notify_chat_id(monkeypatch, 555)

    async def fake_flavor(api_key, context):
        return None

    monkeypatch.setattr(
        "app.jobs.notifications.generate_flavor_line", fake_flavor
    )

    bot = AsyncMock()
    bot.send_photo.return_value.message_id = 445
    row = {
        "item_name": "Goblin Mask",
        "item_type": "wearable",
        "supply": 200,
        "sfl_price": 1,
        "ingredients": None,
        "start_at": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    pool = FakeAuctionPool(row)

    await send_reminder(bot, pool, "auction-1", routerai_api_key="router-key")

    text = bot.send_photo.await_args.kwargs["caption"]
    assert "Goblin Mask" in text
    assert "<i>" not in text


async def test_send_reminder_noop_without_notify_chat_id(monkeypatch):
    _patch_notify_chat_id(monkeypatch, None)

    bot = AsyncMock()
    pool = FakeAuctionPool({"item_name": "x", "item_type": "nft"})

    await send_reminder(bot, pool, "auction-1")

    bot.send_photo.assert_not_called()


async def test_send_started_sends_photo_and_records(monkeypatch):
    _patch_notify_chat_id(monkeypatch, 555)

    bot = AsyncMock()
    bot.send_photo.return_value.message_id = 333
    end_at = datetime.now(timezone.utc) + timedelta(hours=1)
    row = {"item_name": "Goblin Mask", "item_type": "wearable", "end_at": end_at}
    pool = FakeAuctionPool(row)

    await send_started(bot, pool, "auction-1")

    text = bot.send_photo.await_args.kwargs["caption"]
    assert "Goblin Mask" in text
    assert "🔨" in text

    insert_calls = [c for c in pool.executed if "'started'" in c[0]]
    assert len(insert_calls) == 1
    assert insert_calls[0][1] == ("auction-1", 555, 333, end_at)


class FakeResultsPool:
    def __init__(self, row, sprite_row=None, buff_rows=None):
        self._row = row
        self._sprite_row = sprite_row
        self._buff_rows = buff_rows or []
        self.executed = []

    async def fetchrow(self, query, *args):
        if "sfl_items" in query:
            return self._sprite_row
        return self._row

    async def fetch(self, query, *args):
        return self._buff_rows

    async def execute(self, query, *args):
        self.executed.append((query, args))


async def test_send_results_notification_shows_top_and_last(monkeypatch):
    _patch_notify_chat_id(monkeypatch, 555)

    bot = AsyncMock()
    bot.send_photo.return_value.message_id = 777
    row = {
        "item_name": "Genie Lamp",
        "item_type": "nft",
        "participant_count": 136,
        "leaderboard": [
            {"rank": 1, "username": "AVF", "sfl": 0, "items": {"Floater": 13448}},
            {"rank": 2, "username": "SypusM", "sfl": 0, "items": {"Floater": 6419}},
            {"rank": 3, "username": "nekodesu", "sfl": 0, "items": {"Floater": 5800}},
            {"rank": 15, "username": "Amadeus444", "sfl": 0, "items": {"Floater": 4711}},
        ],
    }
    pool = FakeResultsPool(row)

    await send_results_notification(bot, pool, "auction-1")

    text = bot.send_photo.await_args.kwargs["caption"]
    assert "Genie Lamp" in text
    assert "136" in text
    assert "AVF" in text
    assert "Amadeus444" in text
    assert "Статус" not in text
    assert "Победа" not in text
    assert "#GenieLamp" in text
    assert text.strip().endswith("#GenieLamp")

    insert_calls = [c for c in pool.executed if "results" in c[0]]
    assert len(insert_calls) == 1
    assert insert_calls[0][1] == ("auction-1", 555, 777)


def test_random_results_headline_picks_from_list():
    from app.jobs.notifications import RESULTS_HEADLINES, random_results_headline

    for _ in range(20):
        assert random_results_headline() in RESULTS_HEADLINES


async def test_send_results_notification_noop_without_notify_chat_id(monkeypatch):
    _patch_notify_chat_id(monkeypatch, None)

    bot = AsyncMock()
    pool = FakeResultsPool({"item_name": "x", "item_type": "nft"})

    await send_results_notification(bot, pool, "auction-1")

    bot.send_photo.assert_not_called()


async def test_send_admin_alert_messages_every_admin():
    bot = AsyncMock()

    await send_admin_alert(bot, [111, 222], "test alert")

    assert bot.send_message.await_args_list[0].args == (111, "test alert")
    assert bot.send_message.await_args_list[1].args == (222, "test alert")


async def test_send_admin_alert_noop_without_admins():
    bot = AsyncMock()

    await send_admin_alert(bot, [], "test alert")

    bot.send_message.assert_not_called()


class FakeDeletePool:
    def __init__(self, row):
        self._row = row
        self.executed = []

    async def fetchrow(self, query, *args):
        return self._row

    async def execute(self, query, *args):
        self.executed.append((query, args))


async def test_delete_notification_deletes_and_marks():
    bot = AsyncMock()
    pool = FakeDeletePool({"chat_id": 555, "message_id": 111})

    await delete_notification(bot, pool, "auction-1", "reminder_1h")

    bot.delete_message.assert_awaited_once_with(555, 111)
    assert len(pool.executed) == 1
    assert pool.executed[0][1] == ("auction-1", "reminder_1h")


async def test_delete_notification_returns_if_not_found():
    bot = AsyncMock()
    pool = FakeDeletePool(None)

    await delete_notification(bot, pool, "auction-1", "reminder_1h")

    bot.delete_message.assert_not_called()
    assert pool.executed == []


async def test_delete_notification_handles_already_deleted_message():
    bot = AsyncMock()
    bot.delete_message.side_effect = TelegramBadRequest(
        method=AsyncMock(), message="message to delete not found"
    )
    pool = FakeDeletePool({"chat_id": 555, "message_id": 111})

    await delete_notification(bot, pool, "auction-1", "started")

    assert len(pool.executed) == 1
