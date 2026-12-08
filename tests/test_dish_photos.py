"""Photos of the cooked dish, for the gallery: offered on import, asked for on
cook nights, and set with /photo."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from monica.integrations.memory import InMemoryRecipeRepository
from monica.integrations.notion.repository import ORIGINAL_HEADING, NotionRecipeRepository
from monica.integrations.telegram import bot as bot_module
from monica.integrations.telegram import keyboards as kb
from tests.test_cooked import (
    CHAT,
    COOK_DAY,
    FakeBot,
    FakeOrchestrator,
    _bot,
    _buttons,
    _recipes,
    _tap,
)
from tests.test_notion_repository import FakeNotion


def _library(**covers):
    """The cook-check library, with no covers unless given."""
    return InMemoryRecipeRepository([
        r.model_copy(update={"cover_image_url": covers.get(r.id)}) for r in _recipes()
    ])


def _send_photo(bot, data=b"dinner.jpg", llm=None):
    sent = []

    async def reply_text(text, **kw):
        sent.append(text)

    async def download_as_bytearray():
        return bytearray(data)

    async def get_file(file_id):
        return SimpleNamespace(download_as_bytearray=download_as_bytearray)

    message = SimpleNamespace(photo=[SimpleNamespace(file_id="p")], caption=None, chat_id=CHAT,
                              reply_text=reply_text)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT), message=message)
    bot._llm = llm
    asyncio.run(bot.on_photo(update, SimpleNamespace(bot=SimpleNamespace(get_file=get_file))))
    return sent


# -- the reminder on a cook night ---------------------------------------------


def test_a_dish_with_no_photo_gets_a_reminder_and_the_next_photo_is_its_cover():
    recipes = _library()
    bot = _bot(recipes=recipes)
    telegram = FakeBot()
    asyncio.run(bot.send_dish_photo_reminders(telegram))
    [(chat, text, _)] = telegram.sent
    assert chat == CHAT and "Black Pepper Beef" in text and "before you eat" in text

    sent = _send_photo(bot)
    assert recipes.dish_photos == {"beef": b"dinner.jpg"}
    assert "gallery photo for" in sent[-1] and "Send it again" in sent[-1]


def test_a_dish_that_already_has_a_photo_is_not_asked_about():
    telegram = FakeBot()
    asyncio.run(_bot(recipes=_library(beef="https://example.com/beef.jpg")).send_dish_photo_reminders(telegram))
    assert telegram.sent == []


def test_no_reminder_on_a_leftover_night_or_without_an_approved_plan():
    telegram = FakeBot()
    bot = _bot(recipes=_library())
    bot._runner = SimpleNamespace(clock=lambda: COOK_DAY.replace(day=COOK_DAY.day + 1))
    asyncio.run(bot.send_dish_photo_reminders(telegram))
    asyncio.run(_bot(orch=FakeOrchestrator(status="awaiting_approval"),
                     recipes=_library()).send_dish_photo_reminders(telegram))
    assert telegram.sent == []


def test_after_the_window_a_photo_is_a_recipe_import_again(monkeypatch):
    from monica.ingestion import vision

    imported = []
    monkeypatch.setattr(vision, "ingest_image", lambda *a, **k: imported.append(1) or (_ for _ in ()).throw(
        RuntimeError("not a recipe")))
    recipes = _library()
    bot = _bot(recipes=recipes)
    bot._awaiting_dish[CHAT] = ("beef", "Beef", time.monotonic() - bot_module.DISH_PHOTO_WINDOW_SECONDS - 1)
    _send_photo(bot, llm=object())
    assert recipes.dish_photos == {} and imported == [1]


def test_only_the_next_photo_is_taken_as_the_dish():
    recipes = _library()
    bot = _bot(recipes=recipes)
    bot._await_dish_photo(CHAT, "beef", "Beef")
    _send_photo(bot, b"first")
    sent = _send_photo(bot, b"second")             # no LLM: would be an import
    assert recipes.dish_photos == {"beef": b"first"}
    assert "MONICA_ANTHROPIC_API_KEY" in sent[-1]


def test_after_dinner_asks_for_a_photo_only_when_there_is_none():
    bot = _bot(recipes=_library())
    edits, _ = _tap(bot, f"ck+|{COOK_DAY}:0")
    assert "Took a photo?" in edits[-1] and bot._awaiting_dish[CHAT][0] == "beef"

    bot = _bot(recipes=_library(beef="https://example.com/beef.jpg"))
    edits, _ = _tap(bot, f"ck+|{COOK_DAY}:0")
    assert "Took a photo?" not in edits[-1] and CHAT not in bot._awaiting_dish


# -- /photo ----------------------------------------------------------------------


def _command(bot, text):
    sent, kwargs = [], []

    async def reply_text(t, **kw):
        sent.append(t)
        kwargs.append(kw)

    update = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT),
                             message=SimpleNamespace(text=text, chat_id=CHAT, reply_text=reply_text))
    asyncio.run(bot.cmd_photo(update, None))
    return sent, kwargs


def test_photo_command_finds_the_recipe_then_takes_the_photo():
    recipes = _library()
    bot = _bot(recipes=recipes)
    sent, _ = _command(bot, "/photo pepper beef")
    assert "Black Pepper Beef" in sent[-1]
    _send_photo(bot)
    assert "beef" in recipes.dish_photos


def test_photo_command_asks_which_when_several_match_and_explains_itself():
    bot = _bot(recipes=_library())
    sent, kwargs = _command(bot, "/photo fish")
    labels = [t for t, _ in _buttons(kwargs[-1]["reply_markup"])]
    assert labels == ["Ginger-Scallion Steamed Fish", "Pesto White Fish"]
    _tap(bot, _buttons(kwargs[-1]["reply_markup"])[1][1])
    assert bot._awaiting_dish[CHAT][0] == "fish2"

    sent, _ = _command(bot, "/photo")
    assert "/photo mapo tofu" in sent[-1]
    assert "photo" in bot_module.help_text()


# -- on import ---------------------------------------------------------------------


def test_a_saved_recipe_offers_a_dish_photo(monkeypatch):
    from monica.ingestion import web
    from tests.test_bot_ingest import CoveringRepo, _result, _save_button
    from tests.test_bot_ingest import _bot as ingest_bot
    from tests.test_bot_ingest import _tap as ingest_tap
    from tests.test_bot_ingest import _update as ingest_update

    monkeypatch.setattr(web, "ingest_url", lambda url, llm=None: _result())
    repo = CoveringRepo()
    bot = ingest_bot(repo)
    update, ctx, _, kwargs = ingest_update(text="https://example.com/recipe")
    asyncio.run(bot.on_url(update, ctx))
    _, markups = ingest_tap(bot, _save_button(kwargs))
    [[button]] = markups[-1].inline_keyboard
    assert button.text in ("Add a photo of the dish", "Use my own photo of the dish")
    assert button.callback_data.startswith(kb.ACTION_DISH_PHOTO)


# -- Notion ------------------------------------------------------------------------


def _uploading(client):
    client.file_uploads = SimpleNamespace(create=lambda **kw: {"id": "up-1"}, send=lambda **kw: None)
    covers = []
    client.pages.update = lambda **kw: covers.append(kw)
    return covers


def test_notion_sets_the_dish_photo_as_the_cover_of_that_recipe():
    client = FakeNotion()
    covers = _uploading(client)
    client.store["page-9"] = {"id": "page-9", "_ds": "ds-recipes-db", "properties": {}, "archived": False}
    assert NotionRecipeRepository(client, "recipes-db").set_dish_photo("beef", b"x", "dish.jpg", "image/jpeg")
    assert covers == [{"page_id": "page-9", "cover": {"type": "file_upload", "file_upload": {"id": "up-1"}}}]


def test_notion_index_knows_which_recipes_have_a_cover():
    client = FakeNotion()
    for pid, cover in (("p1", {"type": "file"}), ("p2", None)):
        client.store[pid] = {"id": pid, "_ds": "ds-recipes-db", "archived": False, "cover": cover,
                             "properties": {"Slug": {"rich_text": [{"plain_text": pid}]}}}
    index = NotionRecipeRepository(client, "recipes-db").recipe_index()
    assert {r.id: r.has_cover for r in index} == {"p1": True, "p2": False}


def test_a_new_original_photo_replaces_the_old_one():
    client = FakeNotion()
    _uploading(client)
    heading = {"type": "heading_2", "heading_2": {"rich_text": [{"plain_text": ORIGINAL_HEADING}]}}
    other = {"type": "heading_2", "heading_2": {"rich_text": [{"plain_text": "Serving ideas"}]}}
    client.blocks_by_page["page-1"] = [
        {"type": "bulleted_list_item"}, heading, {"type": "image", "image": {}}, other, {"type": "image"},
    ]
    assert NotionRecipeRepository(client, "recipes-db").attach_original("page-1", b"j", "p.jpg", "image/jpeg")
    live = [b["type"] for b in client.blocks_by_page["page-1"]]
    # The old heading and its image are gone; someone else's heading and image stay.
    assert live == ["bulleted_list_item", "__deleted__", "__deleted__", "heading_2", "image",
                    "heading_2", "image"]
