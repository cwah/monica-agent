"""Importing an NYT recipe from the user's own account, against a fake API.

The fixture mirrors a real response, including the traps found in it: HTML
links inside ingredient and step text, a rounded `avg_rating` next to the real
`rating.value`, named ingredient parts, and a yield given as a range.
"""

from __future__ import annotations

import httpx
import pytest

from monica.ingestion.nyt import NotAuthenticated, NytCookingClient, RecipeUnavailable
from monica.ingestion.nyt_import import ingest_nyt
from monica.models import Cuisine, Protein

RECIPE = {
    "id": 768942440,
    "name": "Pesto White Fish With Greens and Beans",
    "url": "https://cooking.nytimes.com/recipes/768942440-pesto-white-fish-with-greens-and-beans",
    "byline": "Nargisse Benkabbou",
    "yield": "2 to 4 servings",
    "cooking_time": {"display": "30 minutes", "minutes": "30.0"},
    "avg_rating": 5,
    "rating": {"value": 4.4, "total": 320},
    "tag_categories": [{"key": "cuisine", "tags": ["Mediterranean"]}],
    "parts": [
        {"name": "FOR THE FISH:", "ingredients": [
            {"display_quantity": "⅓", "display_text":
                'cup <a href="https://cooking.nytimes.com/recipes/2653-basil-pesto">basil pesto</a>'},
            {"display_quantity": "4", "display_text": "(5- to 7-ounce) white fish fillets"},
            {"display_quantity": "", "display_text": "Kosher salt"},
        ]},
        {"name": "FOR THE BREAD CRUMBS:", "ingredients": [
            {"display_quantity": "1", "display_text": "cup panko"},
        ]},
    ],
    "directions": [{"name": "", "steps": [
        {"number": 1, "description": 'Heat the oven to 400. Spread the <a href="x">pesto</a> on a sheet pan.'},
        {"number": 2, "description": "Roast 12 minutes."},
    ]}],
}


def _client(recipe=RECIPE, *, status=200, notes=None, notes_status=200):
    def handler(request):
        if request.url.path.endswith("/private_notes"):
            if notes_status != 200:
                return httpx.Response(notes_status)
            return httpx.Response(200, json=[{"body": n, "created_at": 1786218451303}
                                             for n in (notes or [])])
        if status != 200:
            return httpx.Response(status)
        return httpx.Response(200, json=recipe)

    inner = httpx.Client(base_url="https://cooking.nytimes.com", transport=httpx.MockTransport(handler))
    return NytCookingClient("c", client=inner)


def test_a_recipe_comes_through_exactly():
    result = ingest_nyt(_client(), "768942440")
    r = result.recipe
    assert r.title == "Pesto White Fish With Greens and Beans"
    assert str(r.source_url).endswith("768942440-pesto-white-fish-with-greens-and-beans")
    assert [i.raw_text for i in r.ingredients] == [
        "⅓ cup basil pesto", "4 (5- to 7-ounce) white fish fillets", "Kosher salt", "1 cup panko",
    ]
    assert len(r.instructions) == 2
    assert result.method == "nyt-api" and not result.needs_review


def test_markup_never_reaches_ingredients_or_steps():
    r = ingest_nyt(_client(), "1").recipe
    assert r.ingredients[0].key == "basil pesto"
    assert not any("<" in t for t in [*r.instructions, *(i.raw_text for i in r.ingredients)])


def test_the_real_average_is_stored_not_the_rounded_one():
    r = ingest_nyt(_client(), "1").recipe
    assert float(r.source_rating.stars) == 4.4
    assert r.source_rating.review_count == 320


def test_a_yield_range_takes_the_low_end_so_the_list_errs_toward_buying():
    assert ingest_nyt(_client(), "1").recipe.servings == 2


def test_tags_needed_for_planning_are_filled_in():
    r = ingest_nyt(_client(), "1").recipe
    assert Protein.FISH in r.proteins
    assert r.cuisine is not Cuisine.OTHER
    assert r.user_vetted
    assert r.total_minutes == 30
    assert r.active_minutes is None        # only ever set by a human


def test_private_notes_come_in_with_the_recipe():
    r = ingest_nyt(_client(notes=["Use cod"]), "1").recipe
    assert [m.note for m in r.modifications] == ["Use cod"]


def test_unreadable_notes_are_a_warning_not_a_failure():
    result = ingest_nyt(_client(notes_status=500), "1")
    assert result.recipe.modifications == []
    assert any("notes" in w for w in result.warnings)


def test_no_protein_is_flagged():
    veg = {**RECIPE, "parts": [{"name": "", "ingredients": [
        {"display_quantity": "2", "display_text": "zucchini"}]}]}
    result = ingest_nyt(_client(veg), "1")
    assert any("protein" in w for w in result.warnings)


def test_missing_ingredients_need_review():
    result = ingest_nyt(_client({**RECIPE, "parts": []}), "1")
    assert result.needs_review


@pytest.mark.parametrize("status", [401, 403])
def test_an_expired_cookie_raises(status):
    with pytest.raises(NotAuthenticated):
        ingest_nyt(_client(status=status), "1")


@pytest.mark.parametrize("status", [404, 500])
def test_an_unreadable_recipe_raises_rather_than_importing_half(status):
    with pytest.raises(RecipeUnavailable):
        ingest_nyt(_client(status=status), "1")


def test_a_response_with_no_recipe_in_it_raises():
    with pytest.raises(RecipeUnavailable):
        ingest_nyt(_client({"error": "nope"}), "1")


def test_nyt_cuisine_tags_fill_in_what_the_name_does_not():
    tagged = {**RECIPE, "name": "Tofu and Broccoli",
              "tag_categories": [{"key": "cuisine", "tags": ["Chinese American"]}]}
    assert ingest_nyt(_client(tagged), "1").recipe.cuisine is Cuisine.CHINESE


def test_stray_whitespace_in_the_title_is_dropped():
    """Seen live: "Fragrant Coconut Chicken and Sweet Potato " with a trailing space."""
    spaced = {**RECIPE, "name": "Fragrant Coconut  Chicken and Sweet Potato "}
    assert ingest_nyt(_client(spaced), "1").recipe.title == "Fragrant Coconut Chicken and Sweet Potato"


def _crop(name, w, h):
    return {"name": name, "width": w, "height": h, "url": f"https://static01.nyt.com/{name}.jpg"}


def test_the_cover_is_the_widest_landscape_crop_that_fits_a_banner():
    """Seen live: crops from 50px to 2048px, plus a portrait one for Pinterest."""
    image = {"crops": [_crop("autocomplete", 50, 50), _crop("pinterest", 735, 1103),
                       _crop("recipe_detail", 600, 423), _crop("rotd", 1500, 1000),
                       _crop("ipad_jumbo_retina", 2048, 1443)]}
    r = ingest_nyt(_client({**RECIPE, "image": image}), "1").recipe
    assert str(r.cover_image_url) == "https://static01.nyt.com/rotd.jpg"


def test_no_usable_image_means_no_cover_not_a_failure():
    r = ingest_nyt(_client({**RECIPE, "image": {"crops": [_crop("pinterest", 735, 1103)]}}), "1").recipe
    assert r.cover_image_url is None
    assert ingest_nyt(_client(RECIPE), "1").recipe.cover_image_url is None
