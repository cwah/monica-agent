"""Image recipe ingestion.

A photo of a cookbook page or a handwritten card. The Vision model returns the
same JSON shape as the web fallback, so downstream handling is identical.

Everything from here is `needs_review=True`. OCR of a handwritten "1/2 tsp" is
exactly the kind of thing that is wrong 5% of the time and silently poisons a
shopping list.
"""

from __future__ import annotations

import base64
import json

from ..integrations.protocols import LLMPort
from ..models import Cuisine, Recipe, ReheatQuality, SourceType
from .normalize import parse_ingredient_line
from .web import EXTRACTION_SCHEMA, IngestionResult, _guess_vessel, _slug, parse_json

VISION_PROMPT = """You read recipes from photographs.
Return ONLY JSON matching the provided schema.
Transcribe ingredient lines VERBATIM including fractions and units.
If text is illegible, use the string "ILLEGIBLE" in place of the uncertain part
rather than guessing a plausible value.
"""


def ingest_image(
    image_bytes: bytes,
    *,
    llm: LLMPort,
    media_type: str = "image/jpeg",
    title_hint: str | None = None,
) -> IngestionResult:
    raw = llm.vision(
        system=VISION_PROMPT,
        user=json.dumps(
            {
                "schema": EXTRACTION_SCHEMA,
                "hint": title_hint or "",
            }
        ),
        image_bytes=image_bytes,
        media_type=media_type,
    )
    data = parse_json(raw)

    lines = data.get("ingredients", [])
    warnings = []
    if any("ILLEGIBLE" in line for line in lines):
        warnings.append("some ingredient text was illegible and is marked ILLEGIBLE")

    title = data.get("title") or title_hint or "Untitled photographed recipe"
    recipe = Recipe(
        id=_slug("image", title),
        title=title,
        source_type=SourceType.IMAGE,
        author=data.get("author"),
        servings=int(data.get("servings") or 4),
        active_minutes=data.get("active_minutes"),
        total_minutes=data.get("total_minutes"),
        vessel=_guess_vessel(" ".join(data.get("instructions", []))),
        cuisine=Cuisine.OTHER,
        ingredients=[parse_ingredient_line(line) for line in lines],
        instructions=data.get("instructions", []),
        reheat_quality=ReheatQuality.ACCEPTABLE,
    )
    return IngestionResult(recipe=recipe, method="vision", needs_review=True, warnings=warnings)


def encode_image(image_bytes: bytes) -> str:
    """Base64 for the Anthropic messages API image block."""
    return base64.standard_b64encode(image_bytes).decode()
