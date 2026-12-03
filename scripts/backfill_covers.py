"""Give every recipe page a photo, and repair source URLs.

    .venv/bin/python scripts/backfill_covers.py --dry-run
    .venv/bin/python scripts/backfill_covers.py [--force]

Two passes, neither of which costs an LLM call:

1. **Source URLs** - re-derives the article URL from each PDF in recipes/ and
   corrects the Notion property where it differs. Earlier imports captured URLs
   broken across line wraps, and print-plugin endpoints rather than articles.
2. **Covers** - any recipe without one gets the social preview image from its
   source page. PDF-sourced recipes already have the photo embedded in the file;
   this is mainly for recipes imported from a URL. NYT recipes get theirs from
   the user's own account API, never the page (see CLAUDE.md) - NYT imports now
   arrive with a cover, so this only matters for older ones.

Sites that refuse automated requests simply get skipped and reported - several
recipe sites return 403 to anything that is not a browser, and Monica does not
work around that.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx
from notion_client import Client

from monica.config import settings
from monica.ingestion.pdf import extract_source_url
from monica.integrations.notion.repository import NotionRecipeRepository

DRY = "--dry-run" in sys.argv
FORCE = "--force" in sys.argv

OG_IMAGE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)',
    re.IGNORECASE,
)
OG_IMAGE_REVERSED = re.compile(
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:image|twitter:image)',
    re.IGNORECASE,
)


def fetch_preview_image(url: str) -> tuple[str | None, str]:
    """(image url, note). A site that refuses us is a note, not an error."""
    from monica.ingestion.nyt import recipe_id_from_url

    nyt_id = recipe_id_from_url(url) if "cooking.nytimes.com" in url else None
    if nyt_id:
        return _nyt_cover(nyt_id)
    headers = {
        "User-Agent": "Monica/0.1 (personal meal planner)",
        "Referer": "https://" + httpx.URL(url).host + "/",
        "Accept": "text/html",
    }
    try:
        response = httpx.get(url, headers=headers, timeout=20, follow_redirects=True)
    except httpx.HTTPError as exc:
        return None, f"request failed: {type(exc).__name__}"
    if response.status_code != 200:
        return None, f"HTTP {response.status_code}"
    for pattern in (OG_IMAGE, OG_IMAGE_REVERSED):
        match = pattern.search(response.text)
        if match:
            return match.group(1), "ok"
    return None, "no preview image on the page"


def _nyt_cover(recipe_id: str) -> tuple[str | None, str]:
    """From the account API, as the import does - NYT pages are never fetched."""
    from monica.ingestion.nyt import NotAuthenticated, NytCookingClient, RecipeUnavailable
    from monica.ingestion.nyt_import import cover_url

    if not settings.nyt_cookie:
        return None, "MONICA_NYT_COOKIE not set"
    try:
        with NytCookingClient(settings.nyt_cookie) as nyt:
            image = cover_url(nyt.recipe(recipe_id))
    except (NotAuthenticated, RecipeUnavailable) as exc:
        return None, str(exc)
    return (image, "ok") if image else (None, "NYT has no landscape image for it")


def main() -> int:
    if not settings.has_notion:
        print("Notion is not configured.", file=sys.stderr)
        return 1

    client = Client(auth=settings.notion_token)
    repo = NotionRecipeRepository(client, settings.notion_recipes_db)
    recipes = repo.list_recipes()

    # -- pass 1: repair source URLs from the PDFs --------------------------
    by_title = {r.title.lower(): r for r in recipes}
    fixed = 0
    print("Source URLs")
    for pdf in sorted(Path("recipes").glob("*.pdf")):
        correct = extract_source_url(pdf)
        if not correct:
            continue
        stem = pdf.stem.split(" - ")[0].strip().lower()
        recipe = by_title.get(stem) or next(
            (r for r in recipes if stem[:24] in r.title.lower()), None
        )
        if recipe is None or not recipe.notion_page_id:
            continue
        if str(recipe.source_url or "") == correct:
            continue
        print(f"  {recipe.title[:44]:<46}")
        print(f"     was {recipe.source_url}")
        print(f"     now {correct}")
        if not DRY:
            client.pages.update(page_id=recipe.notion_page_id,
                                properties={"Source URL": {"url": correct}})
        fixed += 1
    print(f"  {fixed} corrected\n")

    # -- pass 2: covers ----------------------------------------------------
    print("Covers")
    recipes = repo.list_recipes()
    set_count = skipped = failed = 0
    for recipe in recipes:
        if not recipe.notion_page_id:
            continue
        if not FORCE and repo.has_cover(recipe.notion_page_id):
            skipped += 1
            continue
        if not recipe.source_url:
            print(f"  - {recipe.title[:44]:<46} no source URL")
            failed += 1
            continue
        image_url, note = fetch_preview_image(str(recipe.source_url))
        if not image_url:
            print(f"  - {recipe.title[:44]:<46} {note}")
            failed += 1
            continue
        if DRY:
            print(f"  + {recipe.title[:44]:<46} {image_url[:46]}")
            set_count += 1
            continue
        if repo.set_cover_from_url(recipe.notion_page_id, image_url):
            print(f"  + {recipe.title[:44]:<46} cover set")
            set_count += 1
        else:
            failed += 1

    print(f"\n{set_count} covers set, {skipped} already had one, {failed} could not")
    if DRY:
        print("Dry run. Nothing was written.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
