"""Push the YAML seed into the Notion databases.

    .venv/bin/python scripts/push_seed.py [--dry-run]

Run after `bootstrap_notion.py`, once the four database ids are in `.env`.
Idempotent: recipes are matched on their Slug, so re-running updates rather than
duplicates, and an existing recipe's Household Modifications callout is carried
forward untouched.

Household config is deliberately NOT pushed. It stays in `household.yaml` under
version control, where a dietary rule change is reviewable in a diff.
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from notion_client import Client

from monica.config import settings
from monica.integrations.notion import mappers
from monica.integrations.notion.repository import (
    NotionRecipeRepository,
    resolve_data_source,
)
from monica.seed import loader

DRY = "--dry-run" in sys.argv


def pantry_rows(client: Client, db: str, snapshot) -> int:
    """Write staples and on-hand items as rows in the Pantry database."""
    ds = resolve_data_source(client, db)
    parent = {"type": "data_source_id", "data_source_id": ds}
    existing = set()
    for page in client.data_sources.query(data_source_id=ds, page_size=100).get("results", []):
        existing.add(mappers.read_rich_text(page["properties"].get("Name")))

    written = 0
    for staple in snapshot.staples:
        if staple.name in existing:
            print(f"  = {staple.name}")
            continue
        props = {
            "Name": {"title": mappers.rich_text(staple.name)},
            "Product": {"rich_text": mappers.rich_text(staple.product)},
            "Category": {"select": {"name": staple.category.value}},
            "Recurring": {"checkbox": True},
            "Cadence Days": {"number": staple.cadence_days},
            "Assumed On Hand": {"checkbox": False},
        }
        if staple.quantity_per_purchase.amount is not None:
            props["Quantity"] = {"number": float(staple.quantity_per_purchase.amount)}
            props["Unit"] = {"select": {"name": staple.quantity_per_purchase.unit.value}}
        if staple.last_purchased:
            props["Last Purchased"] = {"date": {"start": staple.last_purchased.isoformat()}}
        if not DRY:
            client.pages.create(parent=parent, properties=props)
        print(f"  + {staple.name}  (every {staple.cadence_days}d)")
        written += 1

    for item in snapshot.items:
        if item.name in existing:
            print(f"  = {item.name}")
            continue
        props = {
            "Name": {"title": mappers.rich_text(item.name)},
            "Category": {"select": {"name": item.category.value}},
            "Recurring": {"checkbox": False},
            "Assumed On Hand": {"checkbox": item.is_staple},
        }
        if item.quantity.amount is not None:
            props["Quantity"] = {"number": float(item.quantity.amount)}
            props["Unit"] = {"select": {"name": item.quantity.unit.value}}
        if item.verified_on:
            props["Verified On"] = {"date": {"start": item.verified_on.isoformat()}}
        if not DRY:
            client.pages.create(parent=parent, properties=props)
        print(f"  + {item.name}" + ("  (assumed on hand)" if item.is_staple else ""))
        written += 1
    return written


def main() -> int:
    missing = [
        k for k, v in {
            "MONICA_NOTION_TOKEN": settings.notion_token,
            "MONICA_NOTION_RECIPES_DB": settings.notion_recipes_db,
            "MONICA_NOTION_PANTRY_DB": settings.notion_pantry_db,
        }.items() if not v
    ]
    if missing:
        print("Missing in .env: " + ", ".join(missing), file=sys.stderr)
        print("Run scripts/bootstrap_notion.py first.", file=sys.stderr)
        return 1

    client = Client(auth=settings.notion_token)
    recipes = NotionRecipeRepository(client, settings.notion_recipes_db)

    print(("DRY RUN - " if DRY else "") + "Recipes")
    n_mods = 0
    for recipe in loader.load_recipes():
        n_mods += len(recipe.modifications)
        if not DRY:
            recipes.upsert_recipe(recipe)
        mark = f"  ({len(recipe.modifications)} note(s))" if recipe.modifications else ""
        print(f"  + {recipe.title}{mark}")

    print("\n" + ("DRY RUN - " if DRY else "") + "Pantry")
    written = pantry_rows(client, settings.notion_pantry_db, loader.load_pantry(date.today()))

    print(f"\n{len(loader.load_recipes())} recipes ({n_mods} modifications), {written} pantry rows.")
    if DRY:
        print("Nothing was written. Re-run without --dry-run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
