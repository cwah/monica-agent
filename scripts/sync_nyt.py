"""Sync private notes from NYT Cooking into Notion.

    .venv/bin/python scripts/sync_nyt.py --dry-run
    .venv/bin/python scripts/sync_nyt.py

Reads every recipe in Notion that has a cooking.nytimes.com source URL, fetches
its private notes from the app's JSON endpoint, and merges them in. Safe to run
on a schedule.

With MONICA_NYT_COLLECTION_ID set, it then lists the recipes in that Recipe Box
folder ("On Rotation") that are not in Notion yet. It only lists them; import
one by tapping its button after /nyt in Telegram, or pasting its link to the bot.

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

from notion_client import Client

from monica.config import settings
from monica.ingestion.nyt import NytCookingClient
from monica.ingestion.nyt_sync import sync_notes
from monica.integrations.notion.repository import NotionRecipeRepository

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
    with NytCookingClient(settings.nyt_cookie) as nyt:
        report = sync_notes(recipes, nyt, dry_run=DRY, collection_id=settings.nyt_collection_id)

    print(f"{len(report.outcomes)} of {report.library_size} recipes have an NYT source URL\n")
    for o in report.outcomes:
        if o.status == "failed":
            print(f"  ! {o.title[:46]:<48} {o.error} (left untouched)")
        elif o.status == "unchanged":
            print(f"  = {o.title[:46]:<48} {o.total_notes} note(s), nothing new")
        else:
            print(f"  + {o.title[:46]:<48} {len(o.new_notes)} new note(s)")
            for mod in o.new_notes:
                print(f"      {mod.note[:88]}")
    if report.auth_error:
        print(f"\n{report.auth_error}", file=sys.stderr)
        return 1

    added, unchanged, failed = report.notes_added, report.count("unchanged"), report.count("failed")
    print(f"\n{added} notes added, {unchanged} recipes unchanged, {failed} failed")
    if failed:
        print("Failed recipes keep whatever they already had - nothing was removed.")

    folder = report.collection
    if folder is not None and not folder.fetched:
        print(f"\nCould not read Recipe Box folder {folder.collection_id}: {folder.error}")
    elif folder is not None:
        print(f"\n{folder.name}: {len(report.missing)} of {len(folder.recipes)} not in Monica yet")
        for s in report.missing:
            print(f"  - {s.title[:56]:<58} {s.url}")
    if DRY:
        print("Dry run. Re-run without --dry-run to write.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
