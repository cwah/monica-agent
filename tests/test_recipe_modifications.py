"""The base recipe must survive modification; mods must reach the shopping list."""

from decimal import Decimal

from meal_agent.models import Ingredient, Quantity, Unit
from meal_agent.models.recipe import HouseholdModification
from meal_agent.seed import loader


def _japchae():
    return next(r for r in loader.load_recipes() if r.id == "sheet-pan-japchae")


def test_base_recipe_is_not_mutated_by_resolution():
    recipe = _japchae()
    before = [i.raw_text for i in recipe.ingredients]
    recipe.resolved(2)
    assert [i.raw_text for i in recipe.ingredients] == before


def test_modification_removes_and_adds():
    resolved = _japchae().resolved(1)
    names = {i.key for i in resolved.ingredients}
    assert "frozen chopped spinach" not in names  # removed by the household note
    assert "fresh spinach" in names
    assert "stew beef" in names  # the beef addition
    assert "sugar snap peas" in names


def test_double_batch_scales_added_ingredients_too():
    """A mod-added ingredient must be scaled, not passed through at 1x."""
    resolved = _japchae().resolved(2)
    beef = next(i for i in resolved.ingredients if i.key == "stew beef")
    assert beef.quantity.amount == Decimal("1.0")  # 0.5 lb * 2


def test_override_servings_is_respected():
    salad = next(r for r in loader.load_recipes() if r.id == "spicy-cashew-chicken-salad")
    assert salad.servings == 4
    assert salad.effective_servings == 9  # per the household note


def test_prompt_context_keeps_layers_separate():
    text = _japchae().prompt_context()
    assert "Base ingredients (as published" in text
    assert "Household modifications" in text
    # The base line is still visible even though the household removed it.
    assert "frozen chopped spinach" in text


def test_quality_floor_exempts_user_vetted():
    recipe = _japchae()
    assert recipe.user_vetted
    assert recipe.meets_quality_floor(Decimal("4.5"), 100)

    unvetted = recipe.model_copy(update={"user_vetted": False})
    assert not unvetted.meets_quality_floor(Decimal("4.5"), 100)
