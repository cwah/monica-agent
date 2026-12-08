"""PDF ingestion: the route for pages that cannot be fetched.

Uses a fake LLM so the tests are deterministic and cost nothing. The fixture is
a real PDF with a real text layer, printed the way a browser would print one.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from monica.ingestion.pdf import TEXT_PER_PAGE_FLOOR, extract_text, ingest_pdf
from monica.ingestion.vision import ingest_image
from monica.ingestion.web import parse_json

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


@pytest.mark.parametrize("fenced", [False, True])
def test_a_photo_reads_json_with_or_without_fences(fenced):
    """The photo path parsed the raw reply while the PDF path stripped fences,
    so a fenced answer failed only for photos."""
    result = ingest_image(b"\xff\xd8 not really a jpeg", llm=FakeLLM(wrap_in_fences=fenced))
    assert result.recipe.title == "Chinese Braised Chicken with Mushrooms"
    assert result.needs_review


@pytest.mark.parametrize("raw", ['{"a": 1}', '```json\n{"a": 1}\n```', '```\n{"a": 1}```', '  {"a": 1}\n'])
def test_every_importer_shares_one_fence_tolerant_parser(raw):
    assert parse_json(raw) == {"a": 1}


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


# --- source URLs ------------------------------------------------------------

def test_ligatures_are_undone_before_reading_urls():
    """PDF text extraction emits 'fl' as one glyph, which 404s a URL."""
    from monica.ingestion.pdf import unligature

    assert unligature("thewoksoﬂife.com") == "thewoksoflife.com"
    assert unligature("ﬁrst ofﬁce") == "first office"


def test_urls_broken_across_lines_are_rejoined():
    from monica.ingestion.pdf import _rejoin_wrapped_urls

    text = "printed from https://site.com/takeout-\nchicken-broccoli/\n14/10/2026"
    assert "https://site.com/takeout-chicken-broccoli/" in _rejoin_wrapped_urls(text)


def test_rejoin_leaves_ordinary_hyphenated_prose_alone():
    from monica.ingestion.pdf import _rejoin_wrapped_urls

    text = "a well-\nknown dish"
    assert _rejoin_wrapped_urls(text) == text


def test_the_article_url_wins_over_the_print_plugin(tmp_path, monkeypatch):
    from monica.ingestion import pdf

    monkeypatch.setattr(pdf, "extract_text", lambda p: (
        "https://site.com/wprm_print/thing#\nhttps://site.com/real-recipe/", 1))
    assert pdf.extract_source_url(tmp_path / "x.pdf") == "https://site.com/real-recipe/"


def test_a_lone_print_url_is_kept_exactly_as_printed(tmp_path, monkeypatch):
    """Deriving an article URL from a print URL produces dead links.

    The slug a print endpoint uses is often a post id rather than the article's
    path, so ".../wprm_print/47112" does not become ".../47112". The print link
    works; the guess does not.
    """
    from monica.ingestion import pdf

    monkeypatch.setattr(pdf, "extract_text", lambda p: (
        "https://site.com/wprm_print/47112#", 1))
    assert pdf.extract_source_url(tmp_path / "x.pdf") == "https://site.com/wprm_print/47112"


def test_cover_extraction_returns_none_when_there_is_no_photo():
    from monica.ingestion.pdf import extract_cover_image

    assert extract_cover_image(FIXTURE) is None


def test_cover_extraction_ignores_tiny_images():
    """Logos and icons are small; the dish photo is reliably the biggest."""
    from monica.ingestion.pdf import extract_cover_image

    assert extract_cover_image(FIXTURE, min_bytes=1) is None  # fixture has no images at all


# --- protein inference ------------------------------------------------------

class _Line:
    def __init__(self, text):
        self.name = text
        self.raw_text = text


def infer(*lines):
    from monica.ingredients import infer_proteins

    return infer_proteins([_Line(t) for t in lines])


def test_proteins_are_read_from_ingredients():
    """Imported recipes arrive with none, and a recipe with no protein is not a
    dinner - so 22 imports sat unusable until this existed."""
    assert infer("1 1/2 lb chicken thighs") == ["chicken"]
    assert infer("8 oz firm tofu") == ["tofu"]
    assert infer("1 lb ground beef") == ["beef"]


def test_stock_does_not_count_as_its_animal():
    assert infer("1 cup chicken or vegetable stock") == []
    assert infer("2 cups beef broth") == []
    assert infer("1 tsp chicken bouillon") == []


def test_sauces_named_after_animals_do_not_count():
    assert infer("3 tbsp fish sauce") == []
    assert infer("2 tbsp oyster sauce") == []
    assert infer("8 oz egg noodles") == []


def test_a_list_of_alternatives_counts_only_the_first():
    """'ground pork (or chicken, turkey, beef)' is one protein, not four -
    counting all of them would wreck the variety scoring."""
    assert infer("1 lb ground pork (or chicken, turkey, beef)") == ["pork"]


def test_egg_and_legumes_yield_to_a_real_meat():
    assert infer("1 lb pork belly", "2 eggs, beaten") == ["pork"]
    assert infer("2 eggs, beaten", "2 cups rice") == ["egg"]
    assert infer("1 can chickpeas") == ["legume"]


def test_a_genuinely_vegetarian_dish_reports_nothing():
    assert infer("1 butternut squash", "2 cups pasta", "olive oil") == []


def test_modifications_are_included_when_inferring():
    """Japchae's beef comes from a household note, not the printed recipe."""
    from monica.ingredients import infer_proteins
    from monica.seed import loader

    japchae = next(r for r in loader.load_recipes() if r.id == "sheet-pan-japchae")
    assert infer_proteins(japchae.ingredients) == []
    assert infer_proteins(japchae.resolved(1).ingredients) == ["beef"]


# --- published ratings ------------------------------------------------------

def test_rating_is_read_from_the_printed_page(tmp_path, monkeypatch):
    from monica.ingestion import pdf

    monkeypatch.setattr(pdf, "extract_text", lambda p: ("4.90 from 423 votes", 1))
    assert pdf.extract_rating(tmp_path / "x.pdf") == (4.9, 423)


def test_rating_handles_whole_numbers_and_thousands(tmp_path, monkeypatch):
    from monica.ingestion import pdf

    monkeypatch.setattr(pdf, "extract_text", lambda p: ("5 from 1,204 ratings", 1))
    assert pdf.extract_rating(tmp_path / "x.pdf") == (5.0, 1204)


def test_missing_rating_is_none_not_a_guess(tmp_path, monkeypatch):
    from monica.ingestion import pdf

    monkeypatch.setattr(pdf, "extract_text", lambda p: ("a recipe with no rating", 1))
    assert pdf.extract_rating(tmp_path / "x.pdf") is None


def test_implausible_ratings_are_rejected(tmp_path, monkeypatch):
    from monica.ingestion import pdf

    monkeypatch.setattr(pdf, "extract_text", lambda p: ("12 from 4 votes", 1))
    assert pdf.extract_rating(tmp_path / "x.pdf") is None


# --- serve_with supplying the protein ---------------------------------------

def test_an_accompaniment_can_supply_the_protein():
    """A vegetarian pasta with leftover chicken alongside is a dinner."""
    from monica.graph.nodes.planner import _is_complete_meal
    from monica.models import Ingredient, Protein, Quantity, Recipe, Unit

    pasta = Recipe(
        id="squash-pasta",
        title="Butternut Squash Pasta",
        servings=4,
        proteins=[Protein.NONE],
        ingredients=[
            Ingredient(raw_text="8 oz pasta", name="pasta", quantity=Quantity.of(8, Unit.OUNCE)),
            Ingredient(raw_text="1 butternut squash", name="butternut squash"),
        ],
    )
    assert not _is_complete_meal(pasta)

    with_leftovers = pasta.model_copy(update={"serve_with": ["leftover roast chicken"]})
    assert _is_complete_meal(with_leftovers)


def test_a_carb_only_accompaniment_does_not_invent_a_protein():
    from monica.graph.nodes.planner import _is_complete_meal
    from monica.models import Ingredient, Protein, Recipe

    salad = Recipe(
        id="squash-salad", title="Squash Salad", servings=4, proteins=[Protein.NONE],
        ingredients=[Ingredient(raw_text="1 butternut squash", name="butternut squash")],
        serve_with=["crusty bread"],
    )
    assert not _is_complete_meal(salad)


def test_plain_fish_is_a_protein_but_fish_sauce_and_stock_are_not():
    """NYT writes "4 white fish fillets"; without the bare word such a recipe
    imported with no protein and could never be planned."""
    from monica.ingestion.normalize import parse_ingredient_line
    from monica.ingredients import infer_proteins

    def proteins(line):
        return infer_proteins([parse_ingredient_line(line)])

    assert proteins("4 (5- to 7-ounce) white fish fillets") == ["fish"]
    assert proteins("2 tablespoons fish sauce") == []
    assert proteins("4 cups fish stock") == []
    assert proteins("1 pound shellfish") == []


# -- glued ingredient lines --------------------------------------------------
#
# A Woks of Life page printed through WP Recipe Maker: the text layer runs the
# amount, unit and name together ("2tablespoonswater").

GLUED = ["12ouncesboneless skinless chicken breast (thinly sliced)", "2tablespoonswater",
         "1/4teaspoonsugar", "3 scallions"]


class ReviewingLLM(FakeLLM):
    """Parses verbatim, then answers the review with `review`."""

    def __init__(self, review):
        super().__init__(dict(PARSED, ingredients=GLUED))
        self.review = review
        self.systems: list[str] = []

    def complete(self, system, user, *, json_schema=None):
        self.systems.append(system)
        if len(self.systems) == 1:
            return super().complete(system, user, json_schema=json_schema)
        return json.dumps({"ingredients": self.review}) if isinstance(self.review, list) else self.review


def test_the_prompt_shows_the_glued_lines_and_how_they_should_read():
    from monica.ingestion.pdf import PDF_PROMPT, REVIEW_PROMPT

    for prompt in (PDF_PROMPT, REVIEW_PROMPT):
        assert "2tablespoonswater" in prompt
    assert '"2 tablespoons water"' in PDF_PROMPT and "insert spaces" in REVIEW_PROMPT


def test_the_review_adds_the_missing_spaces():
    llm = ReviewingLLM(["12 ounces boneless skinless chicken breast (thinly sliced)",
                        "2 tablespoons water", "1/4 teaspoon sugar", "3 scallions"])
    result = ingest_pdf(FIXTURE, llm=llm)

    assert len(llm.systems) == 2 and "check ingredient lines" in llm.systems[1]
    names = [(i.quantity.amount, i.quantity.unit.value, i.name) for i in result.recipe.ingredients[1:3]]
    assert names == [(2, "tbsp", "water"), (Decimal("0.25"), "tsp", "sugar")]
    assert not result.needs_review
    assert any("added missing spaces to 3" in w for w in result.warnings)


def test_the_review_may_only_add_spaces_never_change_an_amount():
    llm = ReviewingLLM(["12 ounces boneless skinless chicken breast (thinly sliced)",
                        "3 tablespoons water",              # amount changed: refused
                        "1/4 teaspoon sugar", "3 scallions"])
    result = ingest_pdf(FIXTURE, llm=llm)
    assert result.recipe.ingredients[1].raw_text == "2tablespoonswater"
    assert result.needs_review                           # still run together, so flagged
    assert any("still look run together" in w for w in result.warnings)


@pytest.mark.parametrize("review", ["not json", ["only one line"], '{"other": 1}'])
def test_a_failed_review_keeps_the_parse_and_flags_what_is_still_glued(review):
    result = ingest_pdf(FIXTURE, llm=ReviewingLLM(review))
    assert [i.raw_text for i in result.recipe.ingredients] == GLUED
    assert result.needs_review


def test_lines_that_read_fine_are_not_called_glued():
    from monica.ingestion.pdf import looks_glued

    assert all(looks_glued(line) for line in GLUED[:3])
    fine = ["2 teaspoons garlic (minced)", "1 (14 oz) can tomatoes", "8 oz mushrooms",
            "1½ cups water", "2-3 cloves garlic", "1 tbsp oil", "2 large eggs"]
    assert not any(looks_glued(line) for line in fine)
