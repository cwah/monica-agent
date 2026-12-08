"""Web recipe ingestion: `recipe-scrapers` first, LLM fallback second.

The two-tier design matters. `recipe-scrapers` reads a site's structured data
(JSON-LD / microdata) and is exact when it works. The LLM fallback reads the
rendered page and guesses, which is useful but fallible - so anything it
produces is marked `needs_review` for a human to confirm.

NYT Cooking is paywalled. For a subscriber, pass cookies via `session`; without
them the scraper sees a teaser page and the fallback will produce a partial
recipe. That is detected and reported rather than silently stored.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from decimal import Decimal

from ..integrations.protocols import LLMPort
from ..models import Cuisine, Recipe, ReheatQuality, SourceRating, SourceType, Vessel
from .normalize import parse_ingredient_line

log = logging.getLogger(__name__)


def parse_json(raw: str) -> dict:
    """A model's JSON answer. Models wrap JSON in ``` fences often enough to be
    worth handling, and every importer must, or one path fails on the first
    backtick while the others work."""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return json.loads(text)


EXTRACTION_SCHEMA = {
    "type": "object",
    "required": ["title", "servings", "ingredients", "instructions"],
    "properties": {
        "title": {"type": "string"},
        "author": {"type": "string"},
        "servings": {"type": "integer"},
        "active_minutes": {"type": "integer"},
        "total_minutes": {"type": "integer"},
        "ingredients": {"type": "array", "items": {"type": "string"}},
        "instructions": {"type": "array", "items": {"type": "string"}},
        "cuisine": {"type": "string"},
        "vessel": {"type": "string"},
    },
}

EXTRACTION_PROMPT = """You extract recipes from web page text.
Return ONLY JSON matching the provided schema.
Copy ingredient lines VERBATIM, including quantities - do not normalize, convert
or round them. If a field is genuinely absent, omit it rather than inventing it.
"""


@dataclass
class IngestionResult:
    recipe: Recipe
    method: str
    needs_review: bool
    warnings: list[str]


def _slug(url: str, title: str) -> str:
    tail = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return tail[:60] or re.sub(r"[^a-z0-9]+", "-", url.lower())[-60:]


def _guess_vessel(text: str) -> Vessel:
    lowered = text.lower()
    if "sheet pan" in lowered or "sheet-pan" in lowered:
        return Vessel.SHEET_PAN
    if any(t in lowered for t in ("one pot", "one-pot", "dutch oven", "clay pot", "braise")):
        return Vessel.ONE_POT
    if "skillet" in lowered or "one pan" in lowered or "wok" in lowered:
        return Vessel.SKILLET
    if "air fryer" in lowered:
        return Vessel.AIR_FRYER
    if "no-cook" in lowered or "no cook" in lowered:
        return Vessel.NO_COOK
    return Vessel.MULTI


def ingest_url(url: str, *, llm: LLMPort | None = None, session=None) -> IngestionResult:
    warnings: list[str] = []
    try:
        from recipe_scrapers import scrape_me

        scraper = scrape_me(url) if session is None else scrape_me(url, session=session)
        title = scraper.title()
        ingredient_lines = scraper.ingredients()
        instructions = [s for s in (scraper.instructions() or "").split("\n") if s.strip()]

        if not ingredient_lines:
            raise ValueError("scraper returned no ingredients")

        total = _safe(scraper.total_time)
        yields = _safe(scraper.yields) or "4"
        servings = _first_int(str(yields)) or 4
        rating = SourceRating(
            stars=_safe_decimal(scraper.ratings),
            review_count=_first_int(str(_safe(scraper.ratings_count) or "")),
        )
        author = _safe(scraper.author)

        # active_minutes stays None: scrapers expose prep time, which is not
        # hands-on time. Better empty than wrong.
        return IngestionResult(
            recipe=_build(
                url, title, author, servings, None, total, ingredient_lines, instructions, rating
            ),
            method="recipe-scrapers",
            needs_review=False,
            warnings=warnings,
        )

    except Exception as exc:  # noqa: BLE001 - fall through to the LLM
        warnings.append(f"recipe-scrapers failed: {exc}")
        log.info("scraper failed for %s, falling back to LLM: %s", url, exc)

    if llm is None:
        raise RuntimeError(f"could not parse {url} and no LLM fallback configured")

    page_text = _fetch_text(url, session)
    if len(page_text) < 500:
        warnings.append("page body was very short - possible paywall or bot wall")

    raw = llm.complete(system=EXTRACTION_PROMPT, user=page_text[:60_000], json_schema=EXTRACTION_SCHEMA)
    data = parse_json(raw)

    recipe = _build(
        url,
        data["title"],
        data.get("author"),
        int(data.get("servings") or 4),
        data.get("active_minutes"),
        data.get("total_minutes"),
        data["ingredients"],
        data.get("instructions", []),
        SourceRating(),
    )
    return IngestionResult(recipe=recipe, method="llm", needs_review=True, warnings=warnings)


def _build(url, title, author, servings, active, total, lines, instructions, rating) -> Recipe:
    blob = " ".join([title or "", *instructions])
    return Recipe(
        id=_slug(url, title or ""),
        title=title or "Untitled",
        source_type=SourceType.WEB,
        source_url=url,
        author=author,
        servings=max(1, servings),
        active_minutes=active,
        total_minutes=total,
        vessel=_guess_vessel(blob),
        cuisine=Cuisine.OTHER,
        ingredients=[parse_ingredient_line(line) for line in lines],
        instructions=instructions,
        source_rating=rating,
        # Conservative default: the planner will not put an unknown-reheating
        # dish on a leftover night until a human confirms it holds.
        reheat_quality=ReheatQuality.ACCEPTABLE,
    )


def _fetch_text(url: str, session=None) -> str:
    import httpx

    client = session or httpx.Client(follow_redirects=True, timeout=20)
    html = client.get(url).text
    text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", html)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()


def _safe(fn):
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return None


def _safe_decimal(fn):
    value = _safe(fn)
    try:
        return Decimal(str(value)) if value is not None else None
    except Exception:  # noqa: BLE001
        return None


def _first_int(text: str) -> int | None:
    match = re.search(r"\d+", text.replace(",", ""))
    return int(match.group()) if match else None
