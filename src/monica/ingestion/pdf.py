"""Recipe ingestion from a PDF.

The route for anything that cannot be fetched: print the page to PDF from your
own browser, or scan a cookbook. A printed web page keeps its text layer, which
makes this *better* than a photo - the ingredient lines are exact characters
rather than an OCR guess, so quantities can be trusted.

Two paths, chosen by how much text the file actually contains:

- **Text layer present** (printed from a browser): pull the text with pypdf and
  hand it to the LLM to structure. Deterministic extraction, model only decides
  which lines are ingredients and which are prose.
- **No text layer** (a scan or photo saved as PDF): send the file to the model
  as a document and let it read the page. Flagged `needs_review`, because
  reading "1/2 tsp" off an image is exactly the thing that is wrong 5% of the
  time and silently poisons a shopping list.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from ..integrations.protocols import LLMPort
from ..models import Cuisine, Recipe, ReheatQuality, SourceType
from .normalize import parse_ingredient_line
from .web import EXTRACTION_SCHEMA, IngestionResult, _guess_vessel, _slug

log = logging.getLogger(__name__)

#: Below this many characters per page, assume there is no usable text layer.
TEXT_PER_PAGE_FLOOR = 200

PDF_PROMPT = """You extract recipes from the text of a printed page.

Return ONLY JSON matching the provided schema.
Copy ingredient lines VERBATIM, including quantities and fractions - do not
normalize, convert, scale or round them.
The text may include navigation, comments, adverts and the author's preamble;
ignore all of it and extract only the recipe itself.
If the page holds more than one recipe, extract the main one.
If a field is genuinely absent, omit it rather than inventing it."""

VISION_PDF_PROMPT = """You read recipes from scanned or photographed pages.

Return ONLY JSON matching the provided schema.
Transcribe ingredient lines VERBATIM including fractions and units.
Where text is illegible, write "ILLEGIBLE" in place of the uncertain part rather
than guessing a plausible value."""


def extract_text(path: Path) -> tuple[str, int]:
    """Return (text, page_count). Empty text means no usable layer."""
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    pages = [(page.extract_text() or "") for page in reader.pages]
    text = "\n".join(pages)
    return re.sub(r"\n{3,}", "\n\n", text).strip(), len(reader.pages)


def ingest_pdf(
    path: str | Path,
    *,
    llm: LLMPort,
    title_hint: str | None = None,
    source_url: str | None = None,
) -> IngestionResult:
    pdf = Path(path)
    if not pdf.exists():
        raise FileNotFoundError(pdf)

    text, page_count = extract_text(pdf)
    warnings: list[str] = []
    has_text_layer = len(text) >= TEXT_PER_PAGE_FLOOR * max(1, page_count)

    if has_text_layer:
        raw = llm.complete(
            system=PDF_PROMPT,
            user=text[:60_000],
            json_schema=EXTRACTION_SCHEMA,
        )
        method, needs_review = "pdf-text", False
    else:
        warnings.append(
            f"no text layer ({len(text)} chars over {page_count} page(s)) - read as images, "
            "so quantities should be checked"
        )
        raw = llm.vision(
            system=VISION_PDF_PROMPT,
            user=json.dumps({"schema": EXTRACTION_SCHEMA, "hint": title_hint or ""}),
            image_bytes=pdf.read_bytes(),
            media_type="application/pdf",
        )
        method, needs_review = "pdf-vision", True

    data = json.loads(_strip_fences(raw))
    lines = data.get("ingredients", [])
    if any("ILLEGIBLE" in line for line in lines):
        warnings.append("some ingredient text was illegible and is marked ILLEGIBLE")
        needs_review = True
    if not lines:
        warnings.append("no ingredients were found - is this a recipe page?")
        needs_review = True

    title = data.get("title") or title_hint or pdf.stem.replace("-", " ").title()
    recipe = Recipe(
        id=_slug(source_url or pdf.stem, title),
        title=title,
        source_type=SourceType.WEB if source_url else SourceType.IMAGE,
        source_url=source_url,
        author=data.get("author"),
        servings=max(1, int(data.get("servings") or 4)),
        active_minutes=data.get("active_minutes"),
        total_minutes=data.get("total_minutes"),
        vessel=_guess_vessel(" ".join(data.get("instructions", []))),
        cuisine=Cuisine.OTHER,
        ingredients=[parse_ingredient_line(line) for line in lines],
        instructions=data.get("instructions", []),
        # Unknown until a human says otherwise; the planner will not put an
        # unproven dish on a leftover night.
        reheat_quality=ReheatQuality.ACCEPTABLE,
    )
    return IngestionResult(recipe=recipe, method=method, needs_review=needs_review, warnings=warnings)


def _strip_fences(raw: str) -> str:
    """Models wrap JSON in ``` fences often enough to be worth handling."""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text
