"""Replace: re-import over a saved recipe without undoing the household's edits."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

from monica.ingestion import web
from monica.ingestion.web import IngestionResult
from monica.integrations.notion.repository import NotionRecipeRepository
from monica.integrations.telegram import keyboards as kb
from monica.models import (
    Cuisine,
    HouseholdModification,
    Ingredient,
    SourceRating,
    SourceType,
)
from monica.seed import loader
from tests.test_bot_ingest import CoveringRepo, _bot, _tap, _update
from tests.test_notion_repository import FakeNotion

URL = "https://example.com/takeout-chicken"


def _saved():
    """As the household left it: retitled, relabelled, cooked, rated, noted."""
    return loader.load_recipes()[0].model_copy(update={
        "id": "takeout-chicken", "title": "Takeout Chicken (ours)",
        "cuisine": Cuisine.CHINESE, "tags": ["weeknight"], "active_minutes": 25,
        "times_cooked": 4, "user_rating": 5, "source_url": URL, "source_type": SourceType.WEB,
        "source_rating": SourceRating(stars=Decimal("4.8"), review_count=300),
        "servings": 4, "total_minutes": 40,
        "ingredients": [Ingredient(raw_text="4cupsbroccoli florets", name="4cupsbroccoli florets")],
        "modifications": [HouseholdModification(note="Double the sauce")],
    })


def _parsed(**over):
    """A fresh parse: right ingredients, and the source's own guesses for the rest."""
    return _saved().model_copy(update={
        "title": "Chinese Takeout Chicken & Broccoli", "cuisine": Cuisine.OTHER, "tags": [],
        "active_minutes": None, "times_cooked": 0, "user_rating": None, "modifications": [],
        "servings": 6, "total_minutes": 35,
        "ingredients": [Ingredient(raw_text="4 cups broccoli florets", name="broccoli florets"),
                        Ingredient(raw_text="1 lb chicken breast", name="chicken breast")],
        **over,
    })


def _kept(recipe):
    assert recipe.title == "Takeout Chicken (ours)"
    assert recipe.cuisine is Cuisine.CHINESE and recipe.tags == ["weeknight"]
    assert (recipe.active_minutes, recipe.times_cooked, recipe.user_rating) == (25, 4, 5)
    assert [m.note for m in recipe.modifications] == ["Double the sauce"]


def test_only_what_the_source_owns_is_taken():
    merged = _saved().refreshed_from(_parsed())
    _kept(merged)
    assert [i.raw_text for i in merged.ingredients] == ["4 cups broccoli florets", "1 lb chicken breast"]
    assert (merged.servings, merged.total_minutes) == (6, 35)


def test_what_the_new_copy_lacks_is_not_wiped():
    # A PDF or photo of a recipe saved by link: no link, no stars, no time.
    photo = _parsed(source_url=None, source_type=SourceType.IMAGE, total_minutes=None,
                    source_rating=SourceRating())
    merged = _saved().refreshed_from(photo)
    assert merged.source_url == URL and merged.source_type is SourceType.WEB
    assert merged.source_rating.stars == Decimal("4.8")      # still over the quality floor
    assert merged.total_minutes == 40
    assert len(merged.ingredients) == 2


# -- the bot ---------------------------------------------------------------


def _offer(repo, monkeypatch):
    monkeypatch.setattr(web, "ingest_url", lambda url, llm=None: IngestionResult(
        recipe=_parsed(), method="test", needs_review=False, warnings=[]))
    bot = _bot(repo)
    update, ctx, sent, kwargs = _update(text=URL)
    asyncio.run(bot.on_url(update, ctx))
    return bot, sent, kwargs


def test_a_saved_recipe_is_offered_as_replace_and_keeps_the_households_edits(monkeypatch):
    repo = CoveringRepo([_saved()])
    bot, sent, kwargs = _offer(repo, monkeypatch)

    assert "already in your library" in sent[-1]
    [[replace, _discard]] = kwargs[-1]["reply_markup"].inline_keyboard
    assert replace.text == "Replace" and replace.callback_data.startswith(kb.ACTION_REPLACE_INGEST)
    assert repo.get_recipe("takeout-chicken").ingredients[0].raw_text == "4cupsbroccoli florets"

    edits, _ = _tap(bot, replace.callback_data)
    updated = repo.get_recipe("takeout-chicken")
    _kept(updated)
    assert updated.ingredients[0].raw_text == "4 cups broccoli florets"
    assert "Updated" in edits[-1]
    assert repo.covers == []                       # the household's cover stays


def test_a_stale_save_button_for_that_recipe_replaces_rather_than_overwrites(monkeypatch):
    repo = CoveringRepo([_saved()])
    bot, _, kwargs = _offer(repo, monkeypatch)
    token = kwargs[-1]["reply_markup"].inline_keyboard[0][0].callback_data.partition(kb.SEP)[2]
    _tap(bot, kb.encode(kb.ACTION_CONFIRM_INGEST, token))
    _kept(repo.get_recipe("takeout-chicken"))


def test_discard_leaves_the_saved_recipe_alone(monkeypatch):
    repo = CoveringRepo([_saved()])
    bot, _, kwargs = _offer(repo, monkeypatch)
    _tap(bot, kwargs[-1]["reply_markup"].inline_keyboard[0][1].callback_data)
    assert repo.get_recipe("takeout-chicken") == _saved()
    assert bot._staging == {} and bot._replacing == set()


def test_a_failed_replace_can_be_tapped_again(monkeypatch):
    class Flaky(CoveringRepo):
        fail = True

        def refresh_from_source(self, recipe):
            if self.fail:
                self.fail = False
                raise TimeoutError("notion timed out")
            return super().refresh_from_source(recipe)

    repo = Flaky([_saved()])
    bot, _, kwargs = _offer(repo, monkeypatch)
    replace = kwargs[-1]["reply_markup"].inline_keyboard[0][0].callback_data
    edits, markups = _tap(bot, replace)
    assert "notion timed out" in edits[-1] and markups[-1] is not None
    edits, _ = _tap(bot, replace)
    assert "Updated" in edits[-1]


# -- Notion ----------------------------------------------------------------


def test_notion_writes_source_properties_only_and_swaps_the_ingredient_bullets():
    client = FakeNotion()
    written = []
    update = client.pages.update
    client.pages.update = lambda **kw: (written.append(set(kw["properties"])), update(**kw))[1]
    client.store["page-1"] = {"id": "page-1", "_ds": "ds-recipes-db", "properties": {}, "archived": False}
    client.blocks_by_page["page-1"] = [
        {"type": "bulleted_list_item", "bulleted_list_item": {
            "rich_text": [{"plain_text": "4cupsbroccoli florets"}]}},
        {"type": "callout", "callout": {"rich_text": [{"plain_text": "Household Modifications"}]}},
    ]
    repo = NotionRecipeRepository(client, "recipes-db")
    repo.get_recipe = lambda rid: _saved().model_copy(update={"notion_page_id": "page-1"})

    merged = repo.refresh_from_source(_parsed())

    _kept(merged)
    assert written == [{"Source URL", "Author", "Servings", "Total Minutes", "Source Stars",
                        "Source Reviews"}]       # no Name, Cuisine, Times Cooked, Tags...
    live = [b for b in client.blocks_by_page["page-1"] if b["type"] != "__deleted__"]
    assert [b["type"] for b in live] == ["bulleted_list_item", "bulleted_list_item", "callout"]
    assert live[0]["bulleted_list_item"]["rich_text"][0]["text"]["content"] == "4 cups broccoli florets"


def test_notion_refresh_of_a_missing_recipe_writes_nothing():
    client = FakeNotion()
    repo = NotionRecipeRepository(client, "recipes-db")
    repo.get_recipe = lambda rid: None
    assert repo.refresh_from_source(_parsed()) is None
    assert client.blocks_by_page == {}


# -- Replace from the near-duplicate warning -------------------------------


def test_a_reimport_whose_title_reads_differently_can_replace_the_match(monkeypatch):
    repo = CoveringRepo([_saved()])
    reread = _parsed(id="takeout-chicken-and-broccoli", title="Chinese Takeout Chicken & Broccoli")
    monkeypatch.setattr(web, "ingest_url", lambda url, llm=None: IngestionResult(
        recipe=reread, method="test", needs_review=False, warnings=[]))
    bot = _bot(repo)
    update, ctx, sent, kwargs = _update(text=URL)
    asyncio.run(bot.on_url(update, ctx))

    assert "Already in your library?" in sent[-1]       # same source link, different id
    rows = kwargs[-1]["reply_markup"].inline_keyboard
    assert [b.text for b in rows[0]] == ["Save anyway", "Discard"]
    replace = rows[1][0]
    assert replace.text == "Replace Takeout Chicken (ours)"

    edits, _ = _tap(bot, replace.callback_data)
    assert [r.id for r in repo.list_recipes()] == ["takeout-chicken"]   # no second copy
    _kept(repo.get_recipe("takeout-chicken"))
    assert repo.get_recipe("takeout-chicken").ingredients[0].raw_text == "4 cups broccoli florets"
    assert "Updated" in edits[-1]
    assert bot._staging == {} and bot._similar == {}


def test_a_failed_replace_of_a_match_keeps_every_button(monkeypatch):
    class Flaky(CoveringRepo):
        fail = True

        def refresh_from_source(self, recipe):
            if self.fail:
                self.fail = False
                raise TimeoutError("notion timed out")
            return super().refresh_from_source(recipe)

    repo = Flaky([_saved()])
    monkeypatch.setattr(web, "ingest_url", lambda url, llm=None: IngestionResult(
        recipe=_parsed(id="other-id"), method="test", needs_review=False, warnings=[]))
    bot = _bot(repo)
    update, ctx, _, kwargs = _update(text=URL)
    asyncio.run(bot.on_url(update, ctx))
    replace = kwargs[-1]["reply_markup"].inline_keyboard[1][0].callback_data

    edits, markups = _tap(bot, replace)
    assert "notion timed out" in edits[-1]
    assert len(markups[-1].inline_keyboard) == 2       # Save anyway / Discard, and Replace
    edits, _ = _tap(bot, replace)
    assert "Updated" in edits[-1]


def test_replace_from_a_photo_swaps_the_original_photo(monkeypatch):
    from monica.ingestion import vision

    repo = CoveringRepo([_saved()])
    monkeypatch.setattr(vision, "ingest_image", lambda *a, **k: IngestionResult(
        recipe=_parsed(), method="vision", needs_review=True, warnings=[]))
    bot = _bot(repo)
    update, ctx, _, kwargs = _update(photo=[SimpleNamespace(file_id="p")], file_bytes=b"page")
    bot._llm = object()
    asyncio.run(bot.on_photo(update, ctx))
    _tap(bot, kwargs[-1]["reply_markup"].inline_keyboard[0][0].callback_data)
    assert repo.originals == [("page-takeout-chicken", b"page", "image/jpeg")]
