"""Give every recipe page a photo, and repair source URLs.

    .venv/bin/python scripts/backfill_covers.py --dry-run
    .venv/bin/python scripts/backfill_covers.py [--force]

Two passes, neither of which costs an LLM call:

1. **Source URLs** - re-derives the article URL from each PDF in recipes/ and
   corrects the Notion property where it differs. Earlier imports captured URLs
   broken across line wraps, and print-plugin endpoints rather than articles.
2. **Covers** - any recipe without one gets the social preview image from its
   source page. PDF-sourced recipes already have the photo embedded in the file;
   this is mainly for recipes imported from a URL, NYT included.

Sites that refuse automated requests simply get skipped and reported - several
recipe sites return 403 to anything that is not a browser, and Monica does not
work around that.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx  # noqa: E402
from notion_client import Client  # noqa: E402

from monica.config import settings  # noqa: E402
from monica.ingestion.pdf import extract_source_url  # noqa: E402
from monica.integrations.notion import mappers  # noqa: E402
from monica.integrations.notion.repository import NotionRecipeRepository  # noqa: E402

DRY = "--dry-run" in sys.argv
FORCE = "--force" in sys.argv

OG_IMAGE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)',
    re.I,
)
OG_IMAGE_REVERSED = re.compile(
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:image|twitter:image)',
    re.I,
)


def fetch_preview_image(url: str) -> tuple[str | None, str]:
    """(image url, note). A site that refuses us is a note, not an error."""
    headers = {
        "User-Agent": "Monica/0.1 (personal meal planner)",
        "Referer": "https://" + httpx.URL(url).host + "/",
        "Accept": "text/html",
    }
    if "nytimes.com" in url and settings.nyt_cookie:
        from monica.ingestion.nyt import cookie_header

        headers["Cookie"] = cookie_header(settings.nyt_cookie)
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
