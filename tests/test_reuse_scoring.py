"""Buy fewer things, use each across the week, and rotate proteins across weeks.

Each test builds its own recipes, so the situation is the point of the test and
not whatever the seed library happens to contain.
"""

from __future__ import annotations

from datetime import date, timedelta

from monica.graph.nodes.planner import (
    SHARED_CAP,
    W_SHARED_OTHER,
    W_SHARED_PERISHABLE,
    WeekContext,
    _score,
    week_context,
)
from monica.models import (
    Cuisine,
    DayLoad,
    GroceryCategory,
    Ingredient,
    PantryItem,
    PantrySnapshot,
    Protein,
    Recipe,
)
from monica.seed import loader

DAY = date(2026, 12, 15)
WEEK = date(2026, 12, 13)
PRODUCE, PANTRY = GroceryCategory.PRODUCE, GroceryCategory.PANTRY


def _ing(name, category=PRODUCE, **kw):
    return Ingredient(raw_text=name, name=name, category=category, **kw)


def _recipe(rid, ingredients, proteins=(Protein.CHICKEN,), cuisine=Cuisine.OTHER):
    return Recipe(
        id=rid, title=rid, servings=4, total_minutes=30, cuisine=cuisine,
        proteins=list(proteins), ingredients=ingredients,
    )


def _card(recipe, chosen=(), week=None):
    household = loader.load_household()
    return _score(recipe, DAY, DayLoad(day=DAY), household, list(chosen), [], week or WeekContext())


def test_a_shorter_shopping_list_scores_better():
    short = _recipe("short", [_ing("chicken thighs"), _ing("lemon")])
    long = _recipe("long", [_ing(n) for n in ("chicken thighs", "lemon", "fennel", "leeks", "dill")])
    assert _card(short).terms["to_buy"] > _card(long).terms["to_buy"]


def test_a_herb_another_dish_buys_is_rewarded_more_than_a_shared_dry_good():
    chosen = _recipe("tacos", [_ing("cilantro"), _ing("cumin seeds", PANTRY)])
    herb = _recipe("herb", [_ing("cilantro")])
    dry = _recipe("dry", [_ing("cumin seeds", PANTRY)])

    assert _card(herb, [chosen]).terms["shared_ingredients"] == W_SHARED_PERISHABLE
    assert _card(dry, [chosen]).terms["shared_ingredients"] == W_SHARED_OTHER
    assert "to_buy" not in _card(herb, [chosen]).terms, "cilantro is already being bought"


def test_overlap_is_capped_so_it_cannot_outvote_everything():
    names = [f"veg {i}" for i in range(20)]
    chosen = _recipe("big", [_ing(n) for n in names])
    twin = _recipe("twin", [_ing(n) for n in names])
    assert _card(twin, [chosen]).terms["shared_ingredients"] == SHARED_CAP


def test_staples_are_neither_bought_nor_shared():
    """Sharing salt is not reuse."""
    chosen = _recipe("a", [_ing("kosher salt", PANTRY, assumed_staple=True), _ing("olive oil", PANTRY)])
    other = _recipe("b", [_ing("kosher salt", PANTRY, assumed_staple=True), _ing("olive oil", PANTRY)])
    week = WeekContext(ignore={"olive oil"})
    card = _card(other, [chosen], week)
    assert "shared_ingredients" not in card.terms
    assert "to_buy" not in card.terms


def test_never_order_items_do_not_count_as_purchases():
    dish = _recipe("a", [_ing("store-bought dumplings")])
    assert "to_buy" not in _card(dish, week=WeekContext(never={"dumplings"})).terms


def test_a_protein_eaten_for_weeks_costs_more_than_one_eaten_once():
    chicken = _recipe("chicken", [_ing("lemon")], proteins=[Protein.CHICKEN])
    fish = _recipe("fish", [_ing("lemon")], proteins=[Protein.FISH])
    week = WeekContext(recent_proteins={Protein.CHICKEN: 1.0, Protein.FISH: 1 / 6})

    assert _card(chicken, week=week).terms["protein_recent_weeks"] < _card(
        fish, week=week
    ).terms["protein_recent_weeks"] < 0


def test_recent_protein_shares_come_from_the_last_three_weeks_of_cooks():
    household = loader.load_household()
    chicken = _recipe("chicken", [], proteins=[Protein.CHICKEN])
    beef = _recipe("beef", [], proteins=[Protein.BEEF])
    side = _recipe("greens", [], proteins=[Protein.NONE])
    history = [
        (WEEK - timedelta(days=3), "chicken"),
        (WEEK - timedelta(days=10), "chicken"),
        (WEEK - timedelta(days=12), "beef"),
        (WEEK - timedelta(days=3), "greens"),   # a side: no protein, not a dinner
        (WEEK - timedelta(days=40), "beef"),    # outside the window
        (WEEK - timedelta(days=3), "deleted"),  # no longer in the library
    ]
    state = {
        "week_start": WEEK, "household": household, "cook_history": history,
        "candidate_recipes": [chicken, beef], "side_recipes": [side],
    }
    shares = week_context(state).recent_proteins
    assert shares == {Protein.CHICKEN: 2 / 3, Protein.BEEF: 1 / 3}


def test_pantry_staples_are_ignored_by_name():
    state = {
        "week_start": WEEK, "household": loader.load_household(),
        "pantry": PantrySnapshot(captured_at=WEEK, items=[
            PantryItem(name="Soy Sauce", is_staple=True), PantryItem(name="rice"),
        ]),
    }
    assert week_context(state).ignore == {"soy sauce"}
