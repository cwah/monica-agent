"""Batch import of recipe PDFs, with their photos.

Kept out of the script so it is testable. The script is argument parsing and
printing; the decisions live here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

from ..config import settings
from ..ingredients import infer_cuisine, infer_proteins
from ..models import Cuisine, Protein, Recipe, SourceRating
from . import preview
from .pdf import extract_cover_image, extract_rating, extract_source_url, ingest_pdf
from .web import IngestionResult

log = logging.getLogger(__name__)


@dataclass
class PreparedPdf:
    """One recipe PDF, parsed and ready to save, with its photo if it has one."""

    result: IngestionResult
    source_url: str | None
    #: (data, filename, media type), for the Notion cover - only when the
    #: page's own preview image could not be used (`recipe.cover_image_url`).
    cover: tuple[bytes, str, str] | None
    #: Why the page's preview image was not used, if it was not.
    cover_note: str = ""


def prepare_pdf(pdf: Path, llm, *, title_hint: str | None = None) -> PreparedPdf:
    """Parse a recipe PDF the household saved. One LLM call.

    Shared by the folder import and the Telegram bot, so a PDF lands the same
    way whichever route it took.
    """
    url = extract_source_url(pdf)
    result = ingest_pdf(pdf, llm=llm, source_url=url, title_hint=title_hint or pdf.stem)
    # A PDF the household saved is a recipe they chose. That is the same
    # signal as putting one in the NYT recipe box, so it clears the quality
    # floor - which exists to filter recipes the *agent* proposes, not ones a
    # human picked.
    recipe = result.recipe.model_copy(update={"user_vetted": True})

    inferred = infer_proteins(recipe.resolved(1).ingredients)
    if inferred and all(p is Protein.NONE for p in recipe.proteins):
        recipe = recipe.model_copy(update={"proteins": [Protein(p) for p in inferred]})

    cuisine = infer_cuisine(recipe.title, url)
    if cuisine and recipe.cuisine is Cuisine.OTHER:
        recipe = recipe.model_copy(update={"cuisine": Cuisine(cuisine)})

    rating = extract_rating(pdf)
    if rating:
        stars, count = rating
        recipe = recipe.model_copy(update={
            "source_rating": SourceRating(
                stars=Decimal(str(stars)), review_count=count, checked_on=date.today()
            )
        })
    # The page's own preview image is the better cover: full size, the shot
    # the site chose. The PDF's embedded photo is the fallback.
    image_url, note = preview.preview_image(url)
    if image_url:
        recipe = recipe.model_copy(update={"cover_image_url": image_url})
        return PreparedPdf(replace(result, recipe=recipe), url, None)
    return PreparedPdf(replace(result, recipe=recipe), url, extract_cover_image(pdf), note)


@dataclass
class ImportResult:
    source: Path
    status: Literal["imported", "skipped", "failed"]
    recipe: Recipe | None = None
    cover_set: bool = False
    detail: str = ""


def import_pdf_folder(
    pdfs: list[Path], *, dry_run: bool = False, force: bool = False
) -> list[ImportResult]:
    from monica.integrations.llm import AnthropicLLM

    llm = AnthropicLLM()
    repo = None
    existing: set[str] = set()
    if not dry_run:
        from notion_client import Client

        from .notion_shim import recipe_repository  # local import keeps the dep optional

        repo = recipe_repository(Client(auth=settings.notion_token))
        try:
            existing = {r.id for r in repo.list_recipes()}
        except Exception:
            log.exception("could not list existing recipes; importing without a skip list")

    results: list[ImportResult] = []
    for pdf in pdfs:
        try:
            prepared = prepare_pdf(pdf, llm)
            result, recipe, url = prepared.result, prepared.result.recipe, prepared.source_url
        except Exception as exc:
            log.exception("could not parse %s", pdf)
            results.append(ImportResult(pdf, "failed", detail=str(exc)[:160]))
            continue

        if recipe.id in existing and not force:
            print(f"  = {recipe.title[:52]:<54} already imported")
            results.append(ImportResult(pdf, "skipped", recipe))
            continue

        warn = "  [REVIEW]" if result.needs_review else ""
        stars = recipe.source_rating.stars
        rated = f"  {stars}* ({recipe.source_rating.review_count})" if stars else ""
        print(f"  + {recipe.title[:52]:<54} {len(recipe.ingredients):>2} ingredients{rated}{warn}")
        if url:
            print(f"      from {url}")
        for w in result.warnings:
            print(f"      ! {w}")

        if dry_run:
            results.append(ImportResult(pdf, "imported", recipe))
            continue

        saved = repo.upsert_recipe(recipe)
        cover_set = False
        image = prepared.cover
        if recipe.cover_image_url:
            print(f"      cover from the page: {recipe.cover_image_url}")
            cover_set = True
        elif image and saved.notion_page_id:
            data, name, media = image
            cover_set = repo.set_cover_from_bytes(saved.notion_page_id, data, name, media)
            print(f"      cover {'set' if cover_set else 'FAILED'} ({len(data)//1024}KB)")
        else:
            print(f"      no usable photo in the PDF (page image: {prepared.cover_note})")
        results.append(ImportResult(pdf, "imported", saved, cover_set))

    return results
