"""Near-duplicate recipes: asked about, never refused."""

from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace

import pytest

from monica.ingestion.duplicates import find_similar, title_words
from monica.ingestion.web import IngestionResult
from monica.integrations.memory import InMemoryRecipeRepository
from monica.integrations.telegram.bot import MonicaBot
from monica.models import RecipeSummary
from monica.seed import loader

#: The household library's titles on 2026-12-03 - the data the thresholds were tuned on.
LIBRARY = [
    '10-Minute Broccoli Tofu Bowls',
    '15-Minute Lazy Noodles',
    'Bacon and Egg Fried Rice',
    'Black Pepper Beef and Cabbage Stir-Fry',
    'Black Pepper Chicken',
    'Brussels Sprout Salad With Pomegranate and Pistachios',
    'Butternut Squash + Spinach Pasta',
    'Caramelized Shallot Pasta',
    'Cashew Chicken',
    'Chicken With Peas and Mint',
    'Chicken and Broccoli',
    'Chicken and Pesto Rice With Peas',
    'Chicken with Mixed Vegetables',
    'Chicken, Eggplant and Basil Stir-Fry',
    'Chile-Garlic Steak and Zucchini',
    'Chimichurri Chicken',
    'Chinese Takeout Chicken & Broccoli with White Sauce',
    'Chinese Tomato Egg Stir-fry',
    'Citrus-Soy Chicken Ramen',
    'Creamy Butternut Squash Pasta',
    'Crisp Gnocchi With Brussels Sprouts and Brown Butter',
    'Curry Chicken Fried Rice',
    'Dan Dan Noodles',
    'Fall Harvest Salad With Roasted Sweet Potato, Quinoa and Pomegranate',
    'Fragrant Coconut Chicken and Sweet Potato',
    'Fresh Corn and Black Bean Salad With Corn Chips',
    'Garlicky Chicken Thighs With Scallion and Lime',
    'Garlicky Shrimp With Zucchini and Beans',
    'Ginger-Scallion Steamed Fish',
    'Ground Turkey Butternut Squash Skillet',
    "Ina Garten's Butternut Squash Salad",
    'Japanese Ground Beef Curry',
    'Little Gem Salad With Tamarind Dressing',
    'Maple Harissa Chicken With Butternut Squash',
    'Mapo Tofu',
    'Mediterranean Lentil Soup',
    'One-Pot Beans, Greens and Grains',
    'One-Pot Creamy Pasta With Carrots and Peas',
    'One-Pot Orzo and Meatballs',
    'Oven Pork Tenderloin',
    'Oven-Seared Salmon With Corn and Tomatoes',
    'Pad Prik King (Red Curry Chicken and Green Beans)',
    'Pesto White Fish With Greens and Beans',
    'Pesto-Roasted Salmon With Tomatoes and White Beans',
    'Pork Tenderloin with Corn, Peaches and Lime',
    'Quick Pasta e Fagioli',
    'Quick Turkey Chili',
    'Roasted Salmon With Peas and Radishes',
    'Roasted Sausages With Chickpeas and Spinach',
    'Salmon With Olive Oil-Braised Zucchini and Chickpeas',
    'Salmon and Tomatoes in Foil',
    'Seared Orange Chicken and Broccoli',
    'Sesame-Soy Tofu Bowls',
    'Sheet Pan Lemon Herb Chicken and Potatoes',
    'Sheet Pan Maple Glazed Chicken with Butternut Squash and Brussels Sprouts',
    'Sheet-Pan Chicken With Potatoes, Arugula and Garlic Yogurt',
    'Sheet-Pan Chicken and Tomatoes With Balsamic Tahini',
    'Sheet-Pan Chile Crisp Salmon and Asparagus',
    'Sheet-Pan Harissa Salmon With Potatoes and Citrus',
    'Sheet-Pan Herby Roast Chicken With Peas and Carrots',
    'Sheet-Pan Japchae',
    'Sheet-Pan Roasted Salmon With Pea Pesto',
    'Skillet Tortellini With Sausage and Kale',
    'Spicy and Creamy Cashew Chicken Salad',
    'Steamed Chicken with Black Bean Sauce',
    'Stir-Fried Cabbage and Pork in Fish Sauce Butter',
    'Stir-Fried Cumin Green Beans and Chicken',
    'Supreme Soy Sauce Fried Rice',
    'Thai Basil Chicken (Easy Gai Pad Krapow)',
    'Tofu and Broccoli',
    'Turkey Fried Rice',
    'Turmeric-Black Pepper Chicken With Asparagus',
    'Zha Cai Rousi Mian',
]


def _index(titles=LIBRARY, urls=None):
    urls = urls or {}
    return [RecipeSummary(id=f"r{i}", title=t, source_url=urls.get(t)) for i, t in enumerate(titles)]


def _new(title, url=None):
    return SimpleNamespace(id="new", title=title, source_url=url)


def test_the_real_library_has_one_near_pair_and_it_sounds_alike():
    index = _index()
    flagged = {
        frozenset((r.title, s.title))
        for r in index for s in find_similar(r, index)
    }
    assert flagged == {frozenset(("Tofu and Broccoli", "10-Minute Broccoli Tofu Bowls"))}


@pytest.mark.parametrize("title, original", [
    ("Black Pepper Beef Stir-Fry", "Black Pepper Beef and Cabbage Stir-Fry"),
    ("Chicken & Broccoli", "Chicken and Broccoli"),
    ("Mapo Tofu (Spicy)", "Mapo Tofu"),
    ("Japanese Beef Curry", "Japanese Ground Beef Curry"),
    ("Ginger Scallion Steamed Fish", "Ginger-Scallion Steamed Fish"),
    ("Easy Dan Dan Noodles", "Dan Dan Noodles"),
    ("Thai Basil Chicken", "Thai Basil Chicken (Easy Gai Pad Krapow)"),
    ("Sheet Pan Japchae", "Sheet-Pan Japchae"),
    ("Brussels Sprouts Salad with Pomegranate & Pistachio",
     "Brussels Sprout Salad With Pomegranate and Pistachios"),
])
def test_a_reworded_title_finds_the_original(title, original):
    assert original in [s.title for s in find_similar(_new(title), _index())]


@pytest.mark.parametrize("title", ["Pesto Salmon", "Beef and Broccoli", "Shrimp Tacos"])
def test_different_dishes_sharing_an_ingredient_are_left_alone(title):
    assert find_similar(_new(title), _index()) == []


def test_the_same_link_matches_whatever_the_title():
    index = _index(urls={"Mapo Tofu": "https://www.example.com/mapo-tofu/"})
    [match] = find_similar(_new("Totally Different", "https://example.com/mapo-tofu"), index)
    assert (match.title, match.reason) == ("Mapo Tofu", "same source link")


def test_an_nyt_recipe_retitled_by_nyt_is_still_the_same_recipe():
    index = _index(urls={"Mapo Tofu": "https://cooking.nytimes.com/recipes/1021-mapo-tofu"})
    [match] = find_similar(_new("Spicy Tofu", "https://cooking.nytimes.com/recipes/1021-spicy-tofu"), index)
    assert match.reason == "same source link"


def test_the_recipe_itself_is_not_its_own_duplicate():
    index = _index(["Mapo Tofu"])
    assert find_similar(SimpleNamespace(id="r0", title="Mapo Tofu", source_url=None), index) == []


def test_filler_and_plurals_do_not_count():
    assert title_words("The Best Easy One-Pot Brussels Sprouts") == title_words("brussel sprout")


def test_pairs_in_the_library_are_not_all_compared_by_accident():
    # Guards the fixture: the assertion above means nothing on a tiny list.
    assert len(LIBRARY) == 73
    assert sum(1 for _ in itertools.combinations(LIBRARY, 2)) == 2628


# -- in the bot --------------------------------------------------------------


def _bot(library):
    return MonicaBot(token="t", allowed_chat_ids=[42], orchestrator=None, recipes=library)


def _stage(bot, title, url=None):
    sent, kwargs = [], []

    async def reply(text, **kw):
        sent.append(text)
        kwargs.append(kw)

    recipe = loader.load_recipes()[0].model_copy(update={"id": "new-one", "title": title, "source_url": url})
    asyncio.run(bot._stage(reply, IngestionResult(recipe, "test", False, [])))
    return sent, kwargs


def _library(*titles):
    base = loader.load_recipes()[0]
    return InMemoryRecipeRepository(
        [base.model_copy(update={"id": f"r{i}", "title": t}) for i, t in enumerate(titles)]
    )


def test_a_similar_recipe_is_named_and_saving_needs_save_anyway():
    bot = _bot(_library("Chicken and Broccoli"))
    sent, kwargs = _stage(bot, "Chicken & Broccoli")
    assert "Already in your library?" in sent[-1] and "Chicken and Broccoli" in sent[-1]
    assert kwargs[-1]["reply_markup"].inline_keyboard[0][0].text == "Save anyway"
    assert "new-one" in bot._staging            # offered, not refused


def test_a_distinct_recipe_gets_the_plain_save_button():
    sent, kwargs = _stage(_bot(_library("Chicken and Broccoli")), "Pesto Salmon")
    assert "Already in your library?" not in sent[-1]
    assert kwargs[-1]["reply_markup"].inline_keyboard[0][0].text == "Save"


def test_staging_and_note_never_read_the_full_library():
    class IndexOnly(InMemoryRecipeRepository):
        def list_recipes(self, *, only_active=True):
            raise AssertionError("the full library was read - half a minute in Notion")

    base = loader.load_recipes()[0]
    repo = IndexOnly([base.model_copy(update={"id": "r0", "title": "Mapo Tofu"})])
    bot = _bot(repo)
    _stage(bot, "Pesto Salmon")

    sent = []

    async def reply_text(text, **kw):
        sent.append(text)

    update = SimpleNamespace(effective_chat=SimpleNamespace(id=42),
                             message=SimpleNamespace(text="/note mapo: more chili", reply_text=reply_text))
    asyncio.run(bot.cmd_note(update, None))
    assert "Mapo Tofu" in sent[-1]


def test_the_notion_index_reads_rows_only_and_pages_through():
    from monica.integrations.notion.repository import NotionRecipeRepository
    from tests.test_notion_repository import FakeNotion

    client = FakeNotion()
    client.page_size_cap = 2  # force paging
    repo = NotionRecipeRepository(client, "recipes-db")
    for i, title in enumerate(["Mapo Tofu", "Dan Dan Noodles", "Turkey Fried Rice"]):
        client.pages.create(
            parent={"data_source_id": "ds-recipes-db"},
            properties={
                "Name": {"title": [{"text": {"content": title}}]},
                "Slug": {"rich_text": [{"text": {"content": f"slug-{i}"}}]},
                "Source URL": {"url": f"https://example.com/{i}"},
            },
        )
    client.blocks.children.list = None  # any block read would crash

    index = repo.recipe_index()
    assert [(r.id, r.title, r.source_url) for r in index] == [
        ("slug-0", "Mapo Tofu", "https://example.com/0"),
        ("slug-1", "Dan Dan Noodles", "https://example.com/1"),
        ("slug-2", "Turkey Fried Rice", "https://example.com/2"),
    ]
