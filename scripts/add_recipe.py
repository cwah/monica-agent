"""Add a recipe from a PDF or a URL.

    .venv/bin/python scripts/add_recipe.py path/to/recipe.pdf [--url <original>] [--save]
    .venv/bin/python scripts/add_recipe.py https://example.com/recipe [--save]

Prints what it parsed so you can check it before anything is written. `--save`
upserts into Notion; without it this is a dry run.

Use the PDF route for sites that block automated fetching - print the page to
PDF from your own browser. A printed page keeps its text layer, so quantities
come through as exact characters rather than an OCR guess.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from monica.config import settings  # noqa: E402


def arg_after(flag: str) -> str | None:
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return None


def main() -> int:
    positional = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    skip = {arg_after("--url")}
    positional = [a for a in positional if a not in skip]

    if not positional:
        print(__doc__)
        return 1
    target = positional[0]

    if not settings.anthropic_api_key:
        print("MONICA_ANTHROPIC_API_KEY is not set in .env - needed to parse recipes.",
              file=sys.stderr)
        return 1

    from monica.integrations.llm import AnthropicLLM

    llm = AnthropicLLM()

    if target.startswith(("http://", "https://")):
        from monica.ingestion.web import ingest_url

        result = ingest_url(target, llm=llm)
    else:
        from monica.ingestion.pdf import ingest_pdf

        result = ingest_pdf(target, llm=llm, source_url=arg_after("--url"))

    r = result.recipe
    print(f"\n{r.title}")
    print(f"  via {result.method}" + ("  [NEEDS REVIEW]" if result.needs_review else ""))
    print(f"  serves {r.servings} | {r.total_minutes or '?'} min | {r.vessel.value} | id={r.id}")
    if r.source_url:
        print(f"  source {r.source_url}")

    print("\n  Ingredients")
    for i in r.ingredients:
        print(f"    {i.quantity.humanized():>12}  {i.name:<34} {i.category.value}")
    print(f"\n  {len(r.instructions)} instruction step(s)")

    for w in result.warnings:
        print(f"\n  ! {w}")

    print("\n  Set before this is useful to the planner:")
    print("    cuisine, seasons, proteins, reheat quality, tags - edit in Notion after saving.")
    print("    Until reheat quality is confirmed it will not be used on a leftover night.")

    if "--save" not in flags:
        print("\nDry run. Re-run with --save to write it to Notion.")
        return 0

    if not settings.has_notion:
        print("\nNotion is not configured; cannot save.", file=sys.stderr)
        return 1

    from notion_client import Client

    from monica.integrations.notion.repository import NotionRecipeRepository

    repo = NotionRecipeRepository(Client(auth=settings.notion_token), settings.notion_recipes_db)
    saved = repo.upsert_recipe(r)
    print(f"\nSaved to Notion: {saved.notion_page_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
