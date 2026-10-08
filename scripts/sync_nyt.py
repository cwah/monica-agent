"""Sync private notes from NYT Cooking into Notion.

    .venv/bin/python scripts/sync_nyt.py --dry-run
    .venv/bin/python scripts/sync_nyt.py

Reads every recipe in Notion that has a cooking.nytimes.com source URL, fetches
its private notes from the app's JSON endpoint, and merges them in. Safe to run
on a schedule.

Two guarantees worth knowing:

- **Nothing is ever deleted.** Notes are merged, deduplicated on text. A recipe
  that fails to fetch is reported and skipped, never treated as "no notes".
- **Notes written in Notion survive.** You write notes for NYT recipes in the
  Cooking app and for everything else in Notion; both are real, so both are kept.

Needs MONICA_NYT_COOKIE in .env - your own NYT-S session cookie. It expires
every few weeks; a 401 means re-paste it.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from notion_client import Client  # noqa: E402

from monica.config import settings  # noqa: E402
from monica.ingestion.nyt import (  # noqa: E402
    NotAuthenticated,
    NytCookingClient,
    recipe_id_from_url,
)
from monica.integrations.notion.repository import (  # noqa: E402
    NotionRecipeRepository,
    _merge_modifications,
)

DRY = "--dry-run" in sys.argv


def main() -> int:
    if not settings.has_nyt:
        print("MONICA_NYT_COOKIE is not set in .env.", file=sys.stderr)
        print("\nTo get it: open cooking.nytimes.com signed in, DevTools ->", file=sys.stderr)
        print("Application -> Cookies -> copy the NYT-S value. Add it without", file=sys.stderr)
        print("it passing through your shell history:", file=sys.stderr)
        print('\n  read -s -p "NYT-S: " V && echo "MONICA_NYT_COOKIE=$V" >> .env && unset V',
              file=sys.stderr)
        return 1
    if not settings.has_notion:
        print("Notion is not configured.", file=sys.stderr)
        return 1

    notion = Client(auth=settings.notion_token)
    recipes = NotionRecipeRepository(notion, settings.notion_recipes_db)
    library = recipes.list_recipes()

    targets = [(r, recipe_id_from_url(r.source_url)) for r in library]
    targets = [(r, rid) for r, rid in targets if rid]
    print(f"{len(targets)} of {len(library)} recipes have an NYT source URL\n")

    added = unchanged = failed = 0
    try:
        with NytCookingClient(settings.nyt_cookie) as nyt:
            for recipe, nyt_id in targets:
                result = nyt.private_notes(nyt_id)

                if not result.fetched:
                    failed += 1
                    print(f"  ! {recipe.title[:46]:<48} {result.error} (left untouched)")
                    continue

                merged = _merge_modifications(recipe.modifications, result.notes)
                new = len(merged) - len(recipe.modifications)
                if new == 0:
                    unchanged += 1
                    print(f"  = {recipe.title[:46]:<48} {len(result.notes)} note(s), nothing new")
                    continue

                added += new
                print(f"  + {recipe.title[:46]:<48} {new} new note(s)")
                for mod in merged[len(recipe.modifications):]:
                    print(f"      {mod.note[:88]}")
                if not DRY:
                    recipes.upsert_recipe(recipe.model_copy(update={"modifications": merged}))
    except NotAuthenticated as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 1

    print(f"\n{added} notes added, {unchanged} recipes unchanged, {failed} failed")
    if failed:
        print("Failed recipes keep whatever they already had - nothing was removed.")
    if DRY:
        print("Dry run. Re-run without --dry-run to write.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
