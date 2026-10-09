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


#: PDF text extraction emits typographic ligatures as single code points, so a
#: URL comes out as "thewoksoﬂife.com" and 404s. Undo them before reading URLs.
LIGATURES = {
    "\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
    "\ufb05": "st", "\ufb06": "st",
}

#: Browsers print a recipe through a plugin whose URL is not the article.
_PRINT_URL = re.compile(r"/(wprm_print|print|easyrecipe)", re.IGNORECASE)


def unligature(text: str) -> str:
    for glyph, plain in LIGATURES.items():
        text = text.replace(glyph, plain)
    return text


#: A URL continuation line: no spaces, just the characters a path uses.
_URL_TAIL = re.compile(r"^[A-Za-z0-9._~\-/%#?=&]+$")


def _rejoin_wrapped_urls(text: str) -> str:
    """Stitch URLs that a printed page broke across lines.

    A footer URL wraps mid-path, so the extracted text holds
    "https://site.com/takeout-" on one line and "chicken-broccoli/" on the next.
    Taken literally that yields a truncated, dead link.
    """
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        while (
            re.search(r"https?://\S*[-/]$", line)
            and i + 1 < len(lines)
            and _URL_TAIL.match(lines[i + 1].strip())
        ):
            line += lines[i + 1].strip()
            i += 1
        out.append(line)
        i += 1
    return "\n".join(out)


def extract_source_url(path: Path) -> str | None:
    """The original article URL, from the header or footer a browser prints.

    Printed pages carry two kinds of URL: the article and the print-plugin
    endpoint (".../wprm_print/..."). Only the article is worth keeping - it is
    where a human goes to re-read the recipe, and the only one with a useful
    social preview image. A print URL is returned only when there is nothing
    else, since a bad link beats no link.
    """
    text, _ = extract_text(path)
    text = _rejoin_wrapped_urls(unligature(text))
    candidates = [u.rstrip(".,);") for u in re.findall(r"https?://[^\s\)]+", text)]
    articles = [u for u in candidates if not _PRINT_URL.search(u) and not u.endswith("#")]
    if articles:
        return articles[0]
    # Otherwise keep the print URL exactly as printed. Deriving an article URL
    # from it by dropping the plugin segment produced dead links: the slug a
    # print endpoint uses is often a post id, not the article's path.
    return candidates[0].rstrip("#") if candidates else None


#: WP Recipe Maker, which most food blogs print through, renders the reader
#: rating as "4.90 from 423 votes".
_RATING = re.compile(
    # Word boundaries matter: without them "12 from 4 votes" matches as a 2.
    r"\b(?P<stars>\d(?:\.\d{1,2})?)\b\s*(?:out of 5\s*)?from\s*(?P<count>[\d,]+)\s*"
    r"(?:votes?|ratings?|reviews?)",
    re.IGNORECASE,
)


def extract_rating(path: Path) -> tuple[float, int] | None:
    """The published reader rating, as (stars, number of ratings).

    Imported recipes otherwise carry no rating at all, which leaves the quality
    floor with nothing to judge and the planner with one less signal.
    """
    text, _ = extract_text(path)
    match = _RATING.search(unligature(text))
    if not match:
        return None
    try:
        stars = float(match.group("stars"))
        count = int(match.group("count").replace(",", ""))
    except ValueError:
        return None
    if not 0 < stars <= 5:
        return None
    return stars, count


def extract_cover_image(path: Path, *, min_bytes: int = 8_000) -> tuple[bytes, str, str] | None:
    """The largest embedded image: (data, filename, media type).

    A printed recipe page carries the dish photo plus site furniture - logos,
    icons, author headshots. The dish photo is reliably the biggest, and the
    size floor drops the furniture.
    """
    from pypdf import PdfReader

    best = None
    try:
        reader = PdfReader(str(path))
        for page in reader.pages:
            try:
                images = list(page.images)
            except Exception:  # noqa: BLE001, S112 - an undecodable image is not fatal
                continue
            for image in images:
                if len(image.data) < min_bytes:
                    continue
                if best is None or len(image.data) > len(best.data):
                    best = image
    except Exception:
        log.exception("could not read images from %s", path)
        return None

    if best is None:
        return None
    name = (best.name or "cover.jpg").rsplit("/", 1)[-1]
    suffix = name.rsplit(".", 1)[-1].lower() if "." in name else "jpg"
    media = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
             "webp": "image/webp", "gif": "image/gif"}.get(suffix, "image/jpeg")
    return best.data, name, media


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
