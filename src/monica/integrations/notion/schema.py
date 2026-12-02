"""The Notion schema Monica reads and writes - the single definition of it.

`bootstrap_notion.py` applies it and the health check compares the live
workspace against it. Writing a property Notion does not have is an error, so a
schema that has drifted fails a run outright; checking first turns that into a
message naming the property and the fix.

Select options are generated from the enums, so a new Protein or Vessel can
never silently miss its Notion option.
"""

from __future__ import annotations

from ...models import (
    Cuisine,
    GroceryCategory,
    PlanStatus,
    Protein,
    ReheatQuality,
    Season,
    Unit,
    Vessel,
)


def opts(enum) -> dict:
    return {"options": [{"name": m.value} for m in enum]}


SCHEMAS: dict[str, dict] = {
    "Recipes": {
        "Name": {"title": {}},
        "Slug": {"rich_text": {}},
        "Source URL": {"url": {}},
        "Author": {"rich_text": {}},
        "Servings": {"number": {}},
        "Active Minutes": {"number": {}},
        "Total Minutes": {"number": {}},
        "Vessel": {"select": opts(Vessel)},
        "Cuisine": {"select": opts(Cuisine)},
        "Proteins": {"multi_select": opts(Protein)},
        "Seasons": {"multi_select": opts(Season)},
        "Reheats": {"select": opts(ReheatQuality)},
        "User Vetted": {"checkbox": {}},
        "User Rating": {"number": {}},
        "Times Cooked": {"number": {}},
        "Source Stars": {"number": {}},
        "Source Reviews": {"number": {}},
        "Tags": {"multi_select": {"options": []}},
        "Baby Notes": {"rich_text": {}},
        "Serve With": {"rich_text": {}},
        # Notion's own page-creation time: set automatically, read-only, and
        # already correct for every existing recipe. Monica never writes it.
        "Added": {"created_time": {}},
    },
    "Pantry": {
        "Name": {"title": {}},
        "Product": {"rich_text": {}},
        "Category": {"select": opts(GroceryCategory)},
        "Quantity": {"number": {}},
        "Unit": {"select": opts(Unit)},
        "Recurring": {"checkbox": {}},
        "Cadence Days": {"number": {}},
        "Last Purchased": {"date": {}},
        "Assumed On Hand": {"checkbox": {}},
        "Verified On": {"date": {}},
        "Used For Week": {"date": {}},
    },
    "Meal Plans": {
        "Name": {"title": {}},
        "Week Start": {"date": {}},
        "Status": {"select": opts(PlanStatus)},
        "Revision": {"number": {}},
        "Rationale": {"rich_text": {}},
        "Recipe Ids": {"rich_text": {}},
        "Cook Days": {"rich_text": {}},
        "Cooked Ids": {"rich_text": {}},
    },
    "Grocery List": {
        "Name": {"title": {}},
        "Week Start": {"date": {}},
        "Quantity": {"rich_text": {}},
        "Category": {"select": opts(GroceryCategory)},
        "Order": {"number": {}},
        "Place On": {"date": {}},
        "Needed For": {"rich_text": {}},
        "Needs Review": {"checkbox": {}},
        "Note": {"rich_text": {}},
    },
}

ENV_KEY = {
    "Recipes": "MONICA_NOTION_RECIPES_DB",
    "Pantry": "MONICA_NOTION_PANTRY_DB",
    "Meal Plans": "MONICA_NOTION_PLANS_DB",
    "Grocery List": "MONICA_NOTION_GROCERY_DB",
}
