"""Vegetable sides beside mains that are all protein."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from monica.graph.nodes.planner import _choose_side
from monica.graph.orchestrator import Orchestrator
from monica.integrations.memory import (
    InMemoryHouseholdRepository,
    InMemoryPantryRepository,
    InMemoryPlanRepository,
    InMemoryRecipeRepository,
    RecordingApprover,
    StaticCalendar,
)
from monica.integrations.telegram.render import render_plan
from monica.models import (
    CookSession,
    Cuisine,
    DietaryRule,
    Ingredient,
    MealPlan,
    Protein,
    ReheatQuality,
    RuleKind,
    Severity,
)
from monica.pairing import cuisines_go_together, is_vegetable_side, needs_vegetable_side, vegetables
from monica.rules import dietary
from monica.seed import loader

WEEK = date(2026, 11, 29)   # a Sunday, in autumn
MONDAY = WEEK + timedelta(days=1)
SATURDAY = WEEK + timedelta(days=6)


def recipe(rid, title, ingredients, *, proteins=(), cuisine=Cuisine.OTHER, minutes=20, tags=(), **over):
    base = loader.load_recipes()[0]
    return base.model_copy(update={
        "id": rid, "title": title, "cuisine": cuisine, "proteins": list(proteins),
        "ingredients": [Ingredient(raw_text=n, name=n) for n in ingredients],
        "active_minutes": minutes, "total_minutes": minutes, "tags": list(tags),
        "serve_with": [], "modifications": [], "user_vetted": True, "user_rating": None,
        "reheat_quality": ReheatQuality.ACCEPTABLE, "source_url": None, **over,
    })


PORK_CHOPS = recipe("pork-chops", "Air Fryer Pork Chops",
                    ["boneless pork chops", "brown sugar", "smoked paprika", "kosher salt", "pepper"],
                    proteins=[Protein.PORK], cuisine=Cuisine.CHINESE, minutes=15)
CHICKEN_BROCCOLI = recipe("chicken-broccoli", "Chicken and Broccoli",
                          ["chicken thighs", "broccoli florets", "soy sauce"],
                          proteins=[Protein.CHICKEN], cuisine=Cuisine.CHINESE)
BEEF_CARROT = recipe("beef-carrot", "Beef and Carrot Stew",
                     ["beef chuck", "carrots", "beef stock"], proteins=[Protein.BEEF])
SALMON_SPINACH = recipe("salmon-spinach", "Salmon With Spinach",
                        ["salmon fillets", "baby spinach"], proteins=[Protein.FISH])
# Tagged side_dish so the planner cannot take them as mains: the graph tests
# are about pairing, and an egg or bean dish is otherwise a fair main.
TOMATO_EGG = recipe("tomato-egg", "Chinese Tomato Egg Stir-fry", ["tomatoes", "eggs", "sugar"],
                    proteins=[Protein.EGG], cuisine=Cuisine.CHINESE, minutes=10, tags=["side_dish"])
CORN_SALAD = recipe("corn-salad", "Fresh Corn and Black Bean Salad",
                    ["fresh corn kernels", "black beans", "ripe avocados"],
                    proteins=[Protein.LEGUME], cuisine=Cuisine.MEXICAN, minutes=10, tags=["side_dish"])
GEM_SALAD = recipe("gem-salad", "Little Gem Salad", ["little gem lettuce", "cucumber", "radishes"], minutes=15)


# -- what needs a side, and what is one -------------------------------------


def test_a_main_with_nothing_green_needs_a_side():
    assert needs_vegetable_side(PORK_CHOPS)
    assert not needs_vegetable_side(CHICKEN_BROCCOLI)
    assert not needs_vegetable_side(TOMATO_EGG)           # light protein: not a main that needs one
    assert not needs_vegetable_side(PORK_CHOPS.model_copy(update={"tags": ["complete_meal"]}))
    assert not needs_vegetable_side(PORK_CHOPS.model_copy(update={"serve_with": ["steamed broccoli"]}))


def test_seasoning_and_pantry_lines_are_not_vegetables():
    dish = recipe("x", "X", ["salt and pepper", "black pepper", "tomato paste", "vegetable oil",
                             "cornstarch", "corn tortilla chips", "garlic", "scallions", "lemon"])
    assert vegetables(dish) == []
    assert vegetables(recipe("y", "Y", ["butternut squash, cubed", "baby spinach"])) == [
        "butternut squash, cubed", "baby spinach"]


@pytest.mark.parametrize("dish, expected", [
    (TOMATO_EGG, True),          # named after its vegetable
    (CORN_SALAD, True),
    (GEM_SALAD, True),           # no protein at all - still a side
    (CHICKEN_BROCCOLI, False),   # heavy protein
    (recipe("p", "Butternut Squash Pasta", ["butternut squash", "spinach", "pasta"]), False),
    (recipe("s", "Plain Rice Salad", ["rice", "vinegar"]), False),
    (recipe("t", "Roasted Carrots", ["carrots"], tags=["side_dish"]), True),
    (recipe("d", "Carrot Cake", ["carrots", "flour"], tags=["dessert"]), False),
])
def test_what_counts_as_a_vegetable_side(dish, expected):
    assert is_vegetable_side(dish) is expected


def test_cuisines_that_clash_are_kept_apart_and_unknown_passes():
    assert cuisines_go_together(Cuisine.CHINESE, Cuisine.JAPANESE)
    assert cuisines_go_together(Cuisine.CHINESE, Cuisine.OTHER)
    assert cuisines_go_together(Cuisine.ITALIAN, Cuisine.AMERICAN)
    assert not cuisines_go_together(Cuisine.CHINESE, Cuisine.MEXICAN)
    assert not cuisines_go_together(Cuisine.INDIAN, Cuisine.ITALIAN)


# -- choosing one -----------------------------------------------------------


@pytest.fixture
def household():
    return loader.load_household()


def test_the_same_cuisine_side_wins(household):
    side, line = _choose_side(PORK_CHOPS, MONDAY, [GEM_SALAD, TOMATO_EGG], household, set(), [])
    assert side is TOMATO_EGG
    assert "same_cuisine" in line


def test_a_clashing_cuisine_is_never_paired(household):
    side, line = _choose_side(PORK_CHOPS, MONDAY, [CORN_SALAD], household, set(), [])
    assert side is None and "no vegetable side" in line


def test_the_side_must_fit_the_evening_with_the_main(household):
    limit = household.effort_limit_for(MONDAY)
    long_main = PORK_CHOPS.model_copy(update={"active_minutes": limit - 12})
    side, _ = _choose_side(long_main, MONDAY, [GEM_SALAD, TOMATO_EGG], household, set(), [])
    assert side is TOMATO_EGG                       # 10 min fits, 15 does not
    full_main = PORK_CHOPS.model_copy(update={"active_minutes": limit})
    assert _choose_side(full_main, MONDAY, [TOMATO_EGG], household, set(), [])[0] is None


def test_a_side_already_used_or_cooked_recently_gives_way(household):
    assert _choose_side(PORK_CHOPS, MONDAY, [TOMATO_EGG, GEM_SALAD], household, {"tomato-egg"}, [])[0] is GEM_SALAD
    recent = [(MONDAY - timedelta(days=5), "tomato-egg")]
    assert _choose_side(PORK_CHOPS, MONDAY, [TOMATO_EGG, GEM_SALAD], household, set(), recent)[0] is GEM_SALAD


def test_a_main_that_has_its_vegetables_gets_no_side(household):
    assert _choose_side(CHICKEN_BROCCOLI, MONDAY, [TOMATO_EGG], household, set(), []) == (None, "")


# -- through the whole graph ------------------------------------------------


def _orchestrator(household=None, library=None):
    return Orchestrator(
        households=InMemoryHouseholdRepository(household),
        recipes=InMemoryRecipeRepository(library or [PORK_CHOPS, CHICKEN_BROCCOLI, BEEF_CARROT,
                                                     SALMON_SPINACH, TOMATO_EGG, CORN_SALAD, GEM_SALAD]),
        pantry=InMemoryPantryRepository(),
        calendar=StaticCalendar(),
        approver=RecordingApprover(),
        plans=InMemoryPlanRepository(),
    )


def _session(plan, recipe_id):
    return next(s for s in plan.cook_sessions if s.recipe_id == recipe_id)


def test_the_plan_pairs_the_pork_chops_and_shops_for_the_side():
    state = _orchestrator().plan_week(WEEK)
    plan = state["plan"]

    assert _session(plan, "pork-chops").side_recipe_id == "tomato-egg"
    assert _session(plan, "chicken-broccoli").side_recipe_id is None
    assert "tomato-egg" not in plan.recipe_ids          # a side, not a fourth main
    assert plan.dish_ids[-1] == "tomato-egg"

    shopping = " ".join(line.name for line in state["grocery_list"].all_lines).lower()
    assert "tomato" in shopping

    text = render_plan(plan, {r.id: r for r in [PORK_CHOPS, CHICKEN_BROCCOLI, BEEF_CARROT, TOMATO_EGG]})
    assert "+ Chinese Tomato Egg Stir-fry" in text


def test_a_side_that_breaks_a_rule_is_replaced_on_the_replan():
    household = loader.load_household()
    household = household.model_copy(update={"dietary_rules": [
        *household.dietary_rules,
        DietaryRule(id="no_tomato", kind=RuleKind.EXCLUDE, severity=Severity.HARD,
                    ingredient_patterns=["tomato"]),
    ]})
    state = _orchestrator(household).plan_week(WEEK)

    assert "tomato-egg" in state["excluded_recipe_ids"]
    assert _session(state["plan"], "pork-chops").side_recipe_id == "gem-salad"
    assert state["plan"].is_clean


def test_rules_and_effort_see_the_side():
    household = loader.load_household()
    plan = MealPlan(week_start=WEEK, cook_sessions=[
        CookSession(day=MONDAY, recipe_id="pork-chops", side_recipe_id="slow-side",
                    covers=[MONDAY, MONDAY + timedelta(days=1)]),
    ])
    slow = GEM_SALAD.model_copy(update={"id": "slow-side", "active_minutes": 60, "total_minutes": 60})
    found = list(dietary.check_effort_fits_the_day(
        plan, {"pork-chops": PORK_CHOPS, "slow-side": slow}, household))
    assert found and "Air Fryer Pork Chops with Little Gem Salad needs 75 min" in found[0].message


def test_history_includes_sides_so_they_rotate():
    store = InMemoryPlanRepository()
    store.save_plan(MealPlan(week_start=WEEK, cook_sessions=[
        CookSession(day=MONDAY, recipe_id="pork-chops", side_recipe_id="tomato-egg"),
    ]))
    assert sorted(r for _, r in store.recent_cooks(SATURDAY + timedelta(days=1), 14)) == [
        "pork-chops", "tomato-egg"]


def test_notion_stores_the_side_beside_its_main_and_reads_both_back():
    from monica.integrations.notion.repository import NotionPlanRepository
    from tests.test_notion_repository import FakeNotion

    client = FakeNotion()
    repo = NotionPlanRepository(client, "plans-db", "grocery-db")
    plan = MealPlan(week_start=WEEK, cook_sessions=[
        CookSession(day=MONDAY, recipe_id="pork-chops", side_recipe_id="tomato-egg"),
        CookSession(day=WEEK + timedelta(days=3), recipe_id="beef-carrot"),
    ])
    repo.save_plan(plan)

    [page] = client.live("ds-plans-db")
    stored = page["properties"]["Recipe Ids"]["rich_text"][0]["plain_text"]
    assert stored == "pork-chops+tomato-egg,beef-carrot"   # still lined up with Cook Days

    # Recent cooks are found by a date filter the fake does not implement, so
    # check the parsing on the page as Notion would return it.
    client.data_sources.query = lambda **kw: {"results": [page], "has_more": False}
    assert sorted(repo.recent_cooks(SATURDAY + timedelta(days=1), 14)) == [
        (MONDAY, "pork-chops"), (MONDAY, "tomato-egg"), (WEEK + timedelta(days=3), "beef-carrot")]
