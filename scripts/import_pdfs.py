"""Import every recipe PDF in a folder, with its photo.

    .venv/bin/python scripts/import_pdfs.py recipes/ --dry-run
    .venv/bin/python scripts/import_pdfs.py recipes/ [--limit 5] [--force]

For each PDF: pulls the original article URL out of the printed header/footer,
parses the recipe from the text layer, uploads the dish photo as the Notion page
cover, and upserts. Already-imported recipes are skipped unless --force.

The cover matters more than it sounds: a gallery view of 30 recipes is only
useful if each card carries its picture.

Each PDF costs one LLM call, so --dry-run first and --limit while trying things.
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
    skip = {arg_after("--limit")}
    positional = [a for a in positional if a not in skip]
    folder = Path(positional[0]) if positional else Path("recipes")
    dry = "--dry-run" in sys.argv
    force = "--force" in sys.argv
    limit = int(arg_after("--limit")) if arg_after("--limit") else None

    pdfs = sorted(folder.glob("*.pdf"))
    if not pdfs:
        print(f"No PDFs in {folder}/", file=sys.stderr)
        return 1
    if limit:
        pdfs = pdfs[:limit]

    if not settings.anthropic_api_key:
        print("MONICA_ANTHROPIC_API_KEY is not set.", file=sys.stderr)
        return 1
    if not settings.has_notion and not dry:
        print("Notion is not configured.", file=sys.stderr)
        return 1

    from monica.ingestion.llm_import import import_pdf_folder

    results = import_pdf_folder(pdfs, dry_run=dry, force=force)

    imported = sum(1 for r in results if r.status == "imported")
    skipped = sum(1 for r in results if r.status == "skipped")
    failed = sum(1 for r in results if r.status == "failed")
    covered = sum(1 for r in results if r.cover_set)

    print(f"\n{imported} imported, {skipped} already present, {failed} failed")
    print(f"{covered} covers set")
    if failed:
        print("\nFailed:")
        for r in results:
            if r.status == "failed":
                print(f"  {r.source.name}: {r.detail}")
    if dry:
        print("\nDry run. Nothing was written.")
    else:
        print("\nSet the Recipes database to the Gallery view to see the photos.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
