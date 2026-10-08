"""Notion property <-> Pydantic mapping.

Notion's API returns deeply nested property payloads. Keeping every accessor in
this one module means a Notion schema change breaks in exactly one place, and
`RecipeMapper.to_properties` / `from_page` stay readable as a pair.

The Household Modifications callout is deliberately NOT a property - it is page
*content*. Properties get overwritten wholesale on update; blocks do not. That
is what protects your notes from a re-ingest.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from ...models import (
    Cuisine,
    Ingredient,
    Protein,
    Quantity,
    Recipe,
    ReheatQuality,
    Season,
    SourceRating,
    SourceType,
    Unit,
    Vessel,
)
from ...models.recipe import HouseholdModification

MODIFICATIONS_HEADING = "Household Modifications"


# -- primitive accessors -------------------------------------------------


def rich_text(value: str | None) -> list[dict]:
    return [{"type": "text", "text": {"content": value or ""}}]


def read_rich_text(prop: dict | None) -> str:
    if not prop:
        return ""
    items = prop.get("rich_text") or prop.get("title") or []
    return "".join(item.get("plain_text", "") for item in items)


def read_select(prop: dict | None) -> str | None:
    if not prop:
        return None
    sel = prop.get("select")
    return sel.get("name") if sel else None


def read_multi_select(prop: dict | None) -> list[str]:
    if not prop:
        return []
    return [opt["name"] for opt in prop.get("multi_select", [])]


def read_number(prop: dict | None) -> float | None:
    return prop.get("number") if prop else None


def read_checkbox(prop: dict | None) -> bool:
    return bool(prop.get("checkbox")) if prop else False


def read_url(prop: dict | None) -> str | None:
    return prop.get("url") if prop else None


# -- recipe --------------------------------------------------------------


class RecipeMapper:
    """Bidirectional map for the Recipes database."""

    @staticmethod
    def to_properties(recipe: Recipe) -> dict[str, Any]:
        return {
            "Name": {"title": rich_text(recipe.title)},
            "Slug": {"rich_text": rich_text(recipe.id)},
            "Source URL": {"url": str(recipe.source_url) if recipe.source_url else None},
            "Author": {"rich_text": rich_text(recipe.author)},
            "Servings": {"number": recipe.servings},
            "Active Minutes": {"number": recipe.active_minutes},
            "Total Minutes": {"number": recipe.total_minutes},
            "Vessel": {"select": {"name": recipe.vessel.value}},
            "Cuisine": {"select": {"name": recipe.cuisine.value}},
            "Proteins": {"multi_select": [{"name": p.value} for p in recipe.proteins]},
            "Seasons": {"multi_select": [{"name": s.value} for s in recipe.seasons]},
            "Reheats": {"select": {"name": recipe.reheat_quality.value}},
            "User Vetted": {"checkbox": recipe.user_vetted},
            "User Rating": {"number": recipe.user_rating},
            "Times Cooked": {"number": recipe.times_cooked},
            "Source Stars": {"number": float(recipe.source_rating.stars or 0) or None},
            "Source Reviews": {"number": recipe.source_rating.review_count},
            "Tags": {"multi_select": [{"name": t} for t in recipe.tags]},
            # Short free text; the 2000-char rich_text cap is not a concern here.
            "Baby Notes": {"rich_text": rich_text(recipe.baby_notes)},
            # Comma-separated; what turns this dish into a dinner.
            "Serve With": {"rich_text": rich_text(", ".join(recipe.serve_with))},
        }

    @staticmethod
    def from_page(page: dict, *, ingredients: list[Ingredient], mods: list[HouseholdModification]) -> Recipe:
        props = page.get("properties", {})
        cover = (page.get("cover") or {}).get("external", {}).get("url")

        return Recipe(
            id=read_rich_text(props.get("Slug")) or page["id"],
            title=read_rich_text(props.get("Name")) or "Untitled",
            source_type=SourceType.WEB if read_url(props.get("Source URL")) else SourceType.MANUAL,
            source_url=read_url(props.get("Source URL")),
            author=read_rich_text(props.get("Author")) or None,
            servings=int(read_number(props.get("Servings")) or 4),
            active_minutes=_opt_int(read_number(props.get("Active Minutes"))),
            total_minutes=_opt_int(read_number(props.get("Total Minutes"))),
            vessel=_enum(Vessel, read_select(props.get("Vessel")), Vessel.MULTI),
            cuisine=_enum(Cuisine, read_select(props.get("Cuisine")), Cuisine.OTHER),
            proteins=[_enum(Protein, n, Protein.NONE) for n in read_multi_select(props.get("Proteins"))],
            seasons=[_enum(Season, n, Season.YEAR_ROUND) for n in read_multi_select(props.get("Seasons"))]
            or [Season.YEAR_ROUND],
            reheat_quality=_enum(
                ReheatQuality, read_select(props.get("Reheats")), ReheatQuality.ACCEPTABLE
            ),
            user_vetted=read_checkbox(props.get("User Vetted")),
            user_rating=_opt_int(read_number(props.get("User Rating"))),
            times_cooked=int(read_number(props.get("Times Cooked")) or 0),
            source_rating=SourceRating(
                stars=read_number(props.get("Source Stars")),
                review_count=_opt_int(read_number(props.get("Source Reviews"))),
            ),
            tags=read_multi_select(props.get("Tags")),
            baby_notes=read_rich_text(props.get("Baby Notes")) or None,
            serve_with=[
                item.strip()
                for item in read_rich_text(props.get("Serve With")).split(",")
                if item.strip()
            ],
            ingredients=ingredients,
            modifications=mods,
            notion_page_id=page["id"],
            cover_image_url=cover,
        )


def _enum(cls, value, default):
    try:
        return cls(value)
    except (ValueError, TypeError):
        return default


def _opt_int(value) -> int | None:
    return int(value) if value is not None else None


# -- page content --------------------------------------------------------


def ingredients_to_blocks(recipe: Recipe) -> list[dict]:
    """The base ingredient list, rendered as a bulleted list block."""
    return [
        {
            "object": "block",
            "type": "bulleted_list_item",
            "bulleted_list_item": {"rich_text": rich_text(i.raw_text)},
        }
        for i in recipe.ingredients
    ]


def modifications_callout(mods: list[HouseholdModification]) -> dict:
    """The dedicated Household Modifications callout block.

    One callout containing one paragraph per modification, so the whole block can
    be replaced atomically without touching the base recipe blocks around it.
    """
    children = [
        {
            "object": "block",
            "type": "paragraph",
            "paragraph": {
                "rich_text": rich_text(
                    f"{mod.note}" + (f"  ({mod.recorded_at})" if mod.recorded_at else "")
                )
            },
        }
        for mod in mods
    ] or [
        {
            "object": "block",
            "type": "paragraph",
            "paragraph": {"rich_text": rich_text("No household modifications yet.")},
        }
    ]

    return {
        "object": "block",
        "type": "callout",
        "callout": {
            "icon": {"type": "emoji", "emoji": "\N{MEMO}"},
            "color": "yellow_background",
            "rich_text": rich_text(MODIFICATIONS_HEADING),
            "children": children,
        },
    }


def parse_modifications_callout(blocks: list[dict]) -> list[HouseholdModification]:
    """Read the callout back into models.

    Free text only - structural edits (added ingredients) are round-tripped via
    the Notion Ingredients relation, not parsed out of prose.
    """
    mods: list[HouseholdModification] = []
    for block in blocks:
        if block.get("type") != "callout":
            continue
        heading = "".join(t.get("plain_text", "") for t in block["callout"].get("rich_text", []))
        if MODIFICATIONS_HEADING not in heading:
            continue
        for child in block.get("children", []):
            if child.get("type") != "paragraph":
                continue
            text = "".join(
                t.get("plain_text", "") for t in child["paragraph"].get("rich_text", [])
            ).strip()
            if text and not text.startswith("No household modifications"):
                body, recorded = _split_trailing_date(text)
                mods.append(
                    HouseholdModification(note=body, recorded_at=recorded, source="notion")
                )
    return mods


#: The callout renders a note as "<text>  (YYYY-MM-DD)". Reading that back as
#: part of the note makes the same note from another source look different, so
#: the date has to come off again - otherwise every sync re-adds what it has.
_TRAILING_DATE = re.compile(r"^(?P<body>.*?)\s*\((?P<when>\d{4}-\d{2}-\d{2})\)\s*$", re.S)


def _split_trailing_date(text: str) -> tuple[str, date | None]:
    match = _TRAILING_DATE.match(text)
    if not match:
        return text, None
    try:
        return match.group("body").strip(), date.fromisoformat(match.group("when"))
    except ValueError:
        return text, None


def parse_ingredient_blocks(blocks: list[dict]) -> list[Ingredient]:
    """Turn bulleted list items back into Ingredients via the text normalizer."""
    from ...ingestion.normalize import parse_ingredient_line

    lines: list[str] = []
    for block in blocks:
        if block.get("type") == "bulleted_list_item":
            text = "".join(
                t.get("plain_text", "")
                for t in block["bulleted_list_item"].get("rich_text", [])
            ).strip()
            if text:
                lines.append(text)
    return [parse_ingredient_line(line) for line in lines]
