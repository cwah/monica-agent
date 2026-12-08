"""Give every recipe page a photo, and repair source URLs.

    .venv/bin/python scripts/backfill_covers.py --dry-run
    .venv/bin/python scripts/backfill_covers.py [--force]
    .venv/bin/python scripts/backfill_covers.py --pdf [--dry-run]

Two passes, neither of which costs an LLM call:

1. **Source URLs** - re-derives the article URL from each PDF in recipes/ and
   corrects the Notion property where it differs. Earlier imports captured URLs
   broken across line wraps, and print-plugin endpoints rather than articles.
2. **Covers** - any recipe without one gets the social preview image from its
   source page. PDF-sourced recipes already have the photo embedded in the file;
   this is mainly for recipes imported from a URL. Where the page gives
   nothing (or may not be fetched), the photo embedded in the recipe's PDF in
   recipes/ is uploaded instead, if there is one. NYT recipes get theirs from
   the user's own account API, never the page (see CLAUDE.md) - NYT imports now
   arrive with a cover, so this only matters for older ones.

`--pdf` swaps the photo a PDF import pulled out of the file for the source
page's own preview image, where the site allows it. It touches only covers
that are uploaded files (where a PDF's photo goes), never a household dish
photo (uploaded as `dish.*`) or a cover that already links to an image.

Sites that refuse automated requests, or ask in robots.txt not to be fetched by
Monica or Anthropic's agents, simply get skipped and reported - Monica does not
work around either (`ingestion/preview.py`).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from notion_client import Client

from monica.config import settings
from monica.ingestion.pdf import extract_cover_image, extract_source_url
from monica.integrations.notion.repository import NotionRecipeRepository

DRY = "--dry-run" in sys.argv
FORCE = "--force" in sys.argv
PDF = "--pdf" in sys.argv


def is_pdf_photo(cover: dict | None) -> bool:
    """An uploaded cover that is not the household's own dish photo."""
    if not cover or cover.get("type") not in ("file", "file_upload"):
        return False
    url = (cover.get("file") or {}).get("url", "")
    name = url.split("?", 1)[0].rsplit("/", 1)[-1].lower()
    return not name.startswith("dish.")

def fetch_preview_image(url: str) -> tuple[str | None, str]:
    """(image url, note). A site that refuses us, or asks not to be fetched in
    robots.txt, is a note, not an error."""
    from monica.ingestion.nyt import recipe_id_from_url
    from monica.ingestion.preview import preview_image

    nyt_id = recipe_id_from_url(url) if "cooking.nytimes.com" in url else None
    if nyt_id:
        return _nyt_cover(nyt_id)
    return preview_image(url)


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


def find_pdf(recipe, pdfs: list[Path]) -> Path | None:
    """The PDF in recipes/ this recipe was imported from: by its printed
    source URL first, then by file name against the title."""
    url = str(recipe.source_url or "")
    for pdf in pdfs:
        if url and extract_source_url(pdf) == url:
            return pdf
    title = recipe.title.lower()
    for pdf in pdfs:
        stem = pdf.stem.split(" - ")[0].strip().lower()
        if stem == title or stem[:24] in title:
            return pdf
    return None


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
    for pdf in [] if PDF else sorted(Path("recipes").glob("*.pdf")):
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
    print("Covers" + (" (replacing PDF photos)" if PDF else ""))
    recipes = repo.list_recipes()
    pdfs = sorted(Path("recipes").glob("*.pdf"))
    set_count = skipped = failed = 0
    for recipe in recipes:
        if not recipe.notion_page_id:
            continue
        if PDF:
            cover = client.pages.retrieve(page_id=recipe.notion_page_id).get("cover")
            if not is_pdf_photo(cover):
                skipped += 1
                continue
        elif not FORCE and repo.has_cover(recipe.notion_page_id):
            skipped += 1
            continue
        image_url, note = (fetch_preview_image(str(recipe.source_url)) if recipe.source_url
                           else (None, "no source URL"))
        if not image_url and not PDF:
            pdf = find_pdf(recipe, pdfs)
            photo = extract_cover_image(pdf) if pdf else None
            if photo:
                data, name, media = photo
                if DRY:
                    print(f"  + {recipe.title[:44]:<46} PDF photo ({note})")
                    set_count += 1
                elif repo.set_cover_from_bytes(recipe.notion_page_id, data, name, media):
                    print(f"  + {recipe.title[:44]:<46} cover set from the PDF ({note})")
                    set_count += 1
                else:
                    failed += 1
                continue
            note += "; no PDF photo" if pdf else "; no PDF in recipes/"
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

    print(f"\n{set_count} covers set, {skipped} {'kept' if PDF else 'already had one'}, {failed} could not")
    if DRY:
        print("Dry run. Nothing was written.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
