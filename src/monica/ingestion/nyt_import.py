"""Import an NYT Cooking recipe from the user's own account.

The recipe comes from the same JSON API the notes sync uses, with the user's own
subscription cookie, one recipe at a time and only when they ask for it. Pages
are never fetched or scraped: NYT asks AI crawlers not to, and the rendered page
was the unreliable route anyway.

The API returns ingredient lines as text, so quantities are exact characters -
no OCR, no LLM, nothing to guess. The result is staged like any other import
and written only when the human confirms it.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

from ..ingredients import infer_cuisine, infer_proteins
from ..models import Cuisine, Protein, SourceRating
from .nyt import BASE, NytCookingClient, to_plain_text
from .web import IngestionResult, _build, _first_int

#: NYT's cuisine tags that are not spelled like a Cuisine value.
_NYT_CUISINE = {
    "asian": Cuisine.ASIAN_OTHER,
    "southeast asian": Cuisine.ASIAN_OTHER,
    "chinese american": Cuisine.CHINESE,
}


def ingest_nyt(nyt: NytCookingClient, recipe_id: str) -> IngestionResult:
    """Build a staged recipe from NYT's API. Raises if the recipe cannot be read."""
    data = nyt.recipe(recipe_id)
    warnings: list[str] = []

    url = data.get("url") or f"{BASE}/recipes/{recipe_id}"
    lines = [
        # Text can carry links ("<a href=...>basil pesto</a>"); left in, the
        # markup becomes part of the ingredient key and never matches anything.
        " ".join(p for p in (to_plain_text(str(i.get("display_quantity") or "")),
                              to_plain_text(str(i.get("display_text") or ""))) if p)
        for part in data.get("parts") or []
        for i in part.get("ingredients") or []
    ]
    lines = [line for line in lines if line]
    steps = [
        text
        for group in data.get("directions") or []
        for s in group.get("steps") or []
        if (text := to_plain_text(str(s.get("description") or "")))
    ]

    # "2 to 4 servings" -> 2. The low end makes the list scale up, and an extra
    # item is cheap where a missing one is no dinner.
    servings = _first_int(str(data.get("yield") or "")) or 4
    if not data.get("yield"):
        warnings.append("no yield given - assumed 4 servings")

    recipe = _build(
        url,
        " ".join(str(data["name"]).split()),  # NYT titles can carry stray spaces
        (data.get("byline") or "").strip() or None,
        servings,
        None,  # active minutes: only ever set by a human
        _minutes(data.get("cooking_time")),
        lines,
        steps,
        _rating(data),
    )

    cover = cover_url(data)
    if cover:
        # Notion makes this the page cover when it creates the page.
        recipe = recipe.model_copy(update={"cover_image_url": cover})

    # On Rotation is the household choosing this recipe - the same signal as a
    # PDF in the recipes folder, so it clears the quality floor the same way.
    recipe = recipe.model_copy(update={"user_vetted": True})

    proteins = infer_proteins(recipe.resolved(1).ingredients)
    if proteins:
        recipe = recipe.model_copy(update={"proteins": [Protein(p) for p in proteins]})
    else:
        warnings.append("no protein recognised - it cannot be planned until one is set")

    cuisine = infer_cuisine(recipe.title, url) or _tagged_cuisine(data)
    if cuisine:
        recipe = recipe.model_copy(update={"cuisine": Cuisine(cuisine)})

    notes = nyt.private_notes(str(recipe_id))
    if notes.fetched:
        recipe = recipe.model_copy(update={"modifications": notes.notes})
    else:
        warnings.append(f"your NYT notes could not be read ({notes.error}); /nyt will add them later")

    needs_review = not lines or not steps
    if not lines:
        warnings.append("no ingredients came back")
    if not steps:
        warnings.append("no steps came back")
    return IngestionResult(recipe=recipe, method="nyt-api", needs_review=needs_review, warnings=warnings)


#: Notion covers are wide banners; past this the image is only heavier.
COVER_MAX_WIDTH = 1600


def cover_url(data: dict) -> str | None:
    """The widest landscape crop up to COVER_MAX_WIDTH (1500x1000 in practice).

    NYT offers a dozen crops, from 50px thumbnails to a portrait one for
    Pinterest; a portrait or tiny crop makes a poor banner.
    """
    crops = [
        c for c in ((data.get("image") or {}).get("crops") or [])
        if c.get("url") and isinstance(c.get("width"), int) and isinstance(c.get("height"), int)
        and c["width"] > c["height"]
    ]
    if not crops:
        return None
    fitting = [c for c in crops if c["width"] <= COVER_MAX_WIDTH] or crops
    return max(fitting, key=lambda c: c["width"])["url"]


def _minutes(cooking_time) -> int | None:
    try:
        return round(float((cooking_time or {}).get("minutes"))) or None
    except (TypeError, ValueError):
        return None


def _rating(data: dict) -> SourceRating:
    # `rating.value` is the real average (4.4); `avg_rating` is it rounded (5),
    # which would pass a 4.5 quality floor the recipe does not meet.
    rating = data.get("rating") or {}
    value, count = rating.get("value"), rating.get("total")
    try:
        stars = Decimal(str(value)) if value is not None else None
    except InvalidOperation:
        stars = None
    return SourceRating(
        stars=stars,
        review_count=int(count) if isinstance(count, int) else None,
        checked_on=date.today(),
    )


def _tagged_cuisine(data: dict) -> str | None:
    for category in data.get("tag_categories") or []:
        if category.get("key") != "cuisine":
            continue
        for tag in category.get("tags") or []:
            name = str(tag).strip().lower()
            if name in _NYT_CUISINE:
                return _NYT_CUISINE[name].value
            if name in {c.value for c in Cuisine}:
                return name
    return None
