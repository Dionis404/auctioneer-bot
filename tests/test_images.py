from app.images import (
    DEFAULT_IMAGES,
    LOCAL_FALLBACK_SPRITE,
    SITE_IMAGE_BASE_URL,
    get_item_effects,
    get_item_image,
)


class FakePool:
    def __init__(self, row):
        self._row = row

    async def fetchrow(self, query, *args):
        return self._row


class FakeBuffPool:
    def __init__(self, buff_rows):
        self._buff_rows = buff_rows
        self.queries = []

    async def fetch(self, query, *args):
        self.queries.append((query, args))
        return self._buff_rows


def _buff_row(ru, en=None, is_debuff=False):
    return {"short_description_ru": ru, "short_description": en, "is_debuff": is_debuff}


async def test_get_item_effects_prefers_russian_description():
    pool = FakeBuffPool([_buff_row("+20% к прибыли", "+20% profit")])

    buffs, debuffs = await get_item_effects(pool, "Chef Apron", "wearable")

    assert buffs == ["+20% к прибыли"]
    assert debuffs == []
    assert pool.queries[0][1] == ("Chef Apron", "wearable")


async def test_get_item_effects_falls_back_to_english_when_ru_missing():
    pool = FakeBuffPool([_buff_row(None, "+0.1 yield")])

    buffs, _ = await get_item_effects(pool, "Fruit Picker Apron", "wearable")

    assert buffs == ["+0.1 yield"]


async def test_get_item_effects_splits_buffs_and_debuffs():
    pool = FakeBuffPool(
        [
            _buff_row("+20% к прибыли"),
            _buff_row("-50% к скорости", "-50% speed", is_debuff=True),
            _buff_row(" instantly crops"),
        ]
    )

    buffs, debuffs = await get_item_effects(pool, "Devil Wings", "wearable")

    assert buffs == ["+20% к прибыли", "instantly crops"]
    assert debuffs == ["-50% к скорости"]


async def test_get_item_effects_skips_empty_descriptions():
    pool = FakeBuffPool([_buff_row("", ""), _buff_row(None, None)])

    assert await get_item_effects(pool, "Acorn", "collectible") == ([], [])


async def test_get_item_image_uses_sprite_when_present():
    pool = FakePool({"sprite": "wearables/255.webp"})

    url = await get_item_image(pool, "Goblin Mask", "wearable")

    assert url == f"{SITE_IMAGE_BASE_URL}wearables/255.webp"


async def test_get_item_image_falls_back_when_no_row():
    pool = FakePool(None)

    url = await get_item_image(pool, "Unknown Pet Drop", "nft")

    assert url == DEFAULT_IMAGES["nft"]


async def test_get_item_image_falls_back_when_sprite_empty():
    pool = FakePool({"sprite": None})

    url = await get_item_image(pool, "Something", "collectible")

    assert url == DEFAULT_IMAGES["collectible"]


def test_all_default_images_use_local_fallback_sprite():
    assert all(value == LOCAL_FALLBACK_SPRITE for value in DEFAULT_IMAGES.values())


async def test_pet_nft_uses_egg_sprite_override_without_db_lookup():
    pool = FakePool(None)  # sfl_items has no "Pet"/nft row — override must win

    url = await get_item_image(pool, "Pet", "nft")

    assert url == f"{SITE_IMAGE_BASE_URL}icons/pet_egg.png"


async def test_override_does_not_apply_to_unrelated_nft():
    pool = FakePool(None)

    url = await get_item_image(pool, "Genie Lamp", "nft")

    assert url == DEFAULT_IMAGES["nft"]
