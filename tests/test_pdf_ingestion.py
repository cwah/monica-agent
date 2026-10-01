"""PDF ingestion: the route for pages that cannot be fetched.

Uses a fake LLM so the tests are deterministic and cost nothing. The fixture is
a real PDF with a real text layer, printed the way a browser would print one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from monica.ingestion.pdf import TEXT_PER_PAGE_FLOOR, extract_text, ingest_pdf

FIXTURE = Path(__file__).parent / "fixtures" / "braised-chicken.pdf"

PARSED = {
    "title": "Chinese Braised Chicken with Mushrooms",
    "servings": 4,
    "total_minutes": 55,
    "ingredients": [
        "8 dried shiitake mushrooms",
        "2 tablespoons vegetable oil",
        "1 1/2 pounds bone-in chicken thighs, cut into pieces",
        "3 slices ginger",
        "2 cloves garlic, smashed",
        "1 tablespoon light soy sauce",
        "2 scallions, cut into 2-inch pieces",
    ],
    "instructions": ["Soak the mushrooms.", "Sear the chicken in a wok.", "Braise 25 minutes."],
}


class FakeLLM:
    """Records how it was called, so we can assert which path ran."""

    def __init__(self, payload=None, wrap_in_fences=False):
        self.payload = payload if payload is not None else PARSED
        self.wrap = wrap_in_fences
        self.complete_calls: list[str] = []
        self.vision_calls: list[tuple[int, str]] = []

    def _body(self):
        text = json.dumps(self.payload)
        return f"```json\n{text}\n```" if self.wrap else text

    def complete(self, system, user, *, json_schema=None):
        self.complete_calls.append(user)
        return self._body()

    def vision(self, system, user, image_bytes, media_type):
        self.vision_calls.append((len(image_bytes), media_type))
        return self._body()


def test_fixture_has_a_real_text_layer():
    text, pages = extract_text(FIXTURE)
    assert pages == 1
    assert len(text) >= TEXT_PER_PAGE_FLOOR
    assert "shiitake" in text.lower()


def test_text_layer_uses_the_cheap_path_and_is_trusted():
    llm = FakeLLM()
    result = ingest_pdf(FIXTURE, llm=llm)
    assert result.method == "pdf-text"
    assert llm.complete_calls and not llm.vision_calls
    # A text layer is exact characters, not an OCR guess, so no review flag.
    assert not result.needs_review
    assert not result.warnings


def test_ingredients_are_parsed_with_quantities():
    result = ingest_pdf(FIXTURE, llm=FakeLLM())
    by_name = {i.name: i for i in result.recipe.ingredients}
    chicken = next(i for n, i in by_name.items() if "chicken thighs" in n)
    assert chicken.quantity.humanized() == "1.5 lb"
    assert chicken.category.value == "meat"
    mushrooms = next(i for n, i in by_name.items() if "shiitake" in n)
    assert mushrooms.quantity.humanized() == "8"


def test_raw_text_is_preserved_for_audit():
    result = ingest_pdf(FIXTURE, llm=FakeLLM())
    raws = {i.raw_text for i in result.recipe.ingredients}
    assert "1 1/2 pounds bone-in chicken thighs, cut into pieces" in raws


def test_new_recipes_are_not_trusted_on_leftover_nights():
    """Reheat quality is unknown until a human says otherwise."""
    result = ingest_pdf(FIXTURE, llm=FakeLLM())
    assert result.recipe.reheat_quality.value == "acceptable"
    assert not result.recipe.user_vetted


def test_source_url_is_recorded_when_given():
    url = "https://thewoksoflife.com/chinese-braised-chicken-with-mushrooms/"
    result = ingest_pdf(FIXTURE, llm=FakeLLM(), source_url=url)
    assert result.recipe.source_url == url
    assert result.recipe.source_type.value == "web"


def test_json_in_code_fences_is_handled():
    result = ingest_pdf(FIXTURE, llm=FakeLLM(wrap_in_fences=True))
    assert result.recipe.title == "Chinese Braised Chicken with Mushrooms"


def test_illegible_markers_force_review():
    payload = dict(PARSED, ingredients=["ILLEGIBLE tablespoons soy sauce", "2 scallions"])
    result = ingest_pdf(FIXTURE, llm=FakeLLM(payload))
    assert result.needs_review
    assert any("illegible" in w.lower() for w in result.warnings)


def test_no_ingredients_is_reported_not_swallowed():
    result = ingest_pdf(FIXTURE, llm=FakeLLM(dict(PARSED, ingredients=[])))
    assert result.needs_review
    assert any("no ingredients" in w.lower() for w in result.warnings)


def test_scanned_pdf_falls_back_to_vision_and_flags_review(tmp_path):
    """A PDF with no text layer is read as images, which can misread fractions."""
    from pypdf import PdfWriter

    blank = tmp_path / "scan.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    with blank.open("wb") as fh:
        writer.write(fh)

    llm = FakeLLM()
    result = ingest_pdf(blank, llm=llm)
    assert result.method == "pdf-vision"
    assert llm.vision_calls and llm.vision_calls[0][1] == "application/pdf"
    assert result.needs_review
    assert any("no text layer" in w for w in result.warnings)


def test_missing_file_raises():
    with pytest.raises(FileNotFoundError):
        ingest_pdf(Path("/nope/missing.pdf"), llm=FakeLLM())
