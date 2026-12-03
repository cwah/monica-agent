"""The quality check: what a human should look at before approving.

Each test builds the weak input it is about. The calibration tests run the
other way: an ordinary week from the seed must raise nothing, because a concern
that fires every week is one the human learns to ignore.
"""

from __future__ import annotations

from datetime import date, timedelta

from monica.graph.nodes.quality import MAX_REVIEW_LINES, assess
from monica.graph.orchestrator import Orchestrator
from monica.graph.state import ApprovalDecision, initial_state
from monica.integrations.memory import (
    InMemoryHouseholdRepository,
    InMemoryPantryRepository,
    InMemoryPlanRepository,
    InMemoryRecipeRepository,
    RecordingApprover,
    StaticCalendar,
)
from monica.integrations.telegram.render import render_attention
from monica.models import (
    Concern,
    CookSession,
    GroceryLine,
    GroceryList,
    MealPlan,
    OrderWindow,
    Quantity,
    WeekAvailability,
)
from monica.seed import loader

WEEK = date(2026, 11, 29)
RECIPES = {r.id: r for r in loader.load_recipes()}
THREE = ["japanese-ground-beef-curry", "spicy-cashew-chicken-salad", "sheet-pan-japchae"]


def state_for(recipe_ids=THREE, *, candidates=None, **extra) -> dict:
    plan = MealPlan(
        week_start=WEEK,
        cook_sessions=[
            CookSession(day=WEEK + timedelta(days=2 * i), recipe_id=rid)
            for i, rid in enumerate(recipe_ids)
        ],
    )
    plan.rebuild_meals()
    state = initial_state(WEEK, loader.load_household())
    state.update(plan=plan, candidate_recipes=list(candidates or RECIPES.values()), **extra)
    return state


def codes(state) -> set[str]:
    return {c.code for c in assess(state)}


def make_orchestrator(recipes=None) -> Orchestrator:
    return Orchestrator(
        households=InMemoryHouseholdRepository(),
        recipes=InMemoryRecipeRepository(recipes),
        pantry=InMemoryPantryRepository(),
        calendar=StaticCalendar(),
        approver=RecordingApprover(),
        plans=InMemoryPlanRepository(),
    )


# -- calibration ----------------------------------------------------------------


def test_a_well_founded_plan_raises_nothing():
    assert codes(state_for()) == set()


def test_ordinary_seed_weeks_raise_nothing():
    """Eight consecutive approved weeks, as the planner chooses them.

    Starts the week after the seed's purchase dates and approves each week over
    one pantry, so staple cadences advance as they would live. Starting months
    later measures the seed's stale dates, which is a first-run condition.
    """
    first = date(2026, 9, 27)
    plans, pantry = InMemoryPlanRepository(), InMemoryPantryRepository()
    for i in range(8):
        week = first + timedelta(days=7 * i)
        orch = Orchestrator(
            households=InMemoryHouseholdRepository(),
            recipes=InMemoryRecipeRepository(),
            pantry=pantry,
            calendar=StaticCalendar(),
            approver=RecordingApprover(),
            plans=plans,
        )
        state = orch.plan_week(week)
        assert state["concerns"] == [], f"{week}: {[c.message for c in state['concerns']]}"
        orch.resume(week, ApprovalDecision(approved=True))


# -- each concern -----------------------------------------------------------


def test_thin_pool_is_flagged():
    few = [RECIPES[r] for r in THREE]
    assert "thin_pool" in codes(state_for(candidates=few))


def test_fewer_cooks_than_the_calendar_allows_is_flagged():
    assert "short_plan" in codes(state_for(THREE[:1]))


def test_a_skipped_week_expects_no_cooks():
    away = WeekAvailability(week_start=WEEK, skip_week=True, skip_reason="away")
    assert "short_plan" not in codes(state_for([], availability=away))


def test_fewer_cooks_because_of_travel_is_not_flagged():
    travel = [WEEK + timedelta(days=d) for d in range(4)]
    availability = WeekAvailability(week_start=WEEK, travel_days=travel)
    assert "short_plan" not in codes(state_for(THREE[:1], availability=availability))


def test_a_recipe_missing_from_the_library_is_flagged():
    """The grocery calculator skips it silently, so nothing gets bought."""
    found = assess(state_for([*THREE[:2], "deleted-recipe"]))
    [missing] = [c for c in found if c.code == "missing_recipe"]
    assert "deleted-recipe" in missing.message and "nothing was bought" in missing.message


def test_a_rerun_of_last_week_is_flagged():
    history = [(WEEK - timedelta(days=5), THREE[0]), (WEEK - timedelta(days=3), THREE[1])]
    assert "rerun" in codes(state_for(cook_history=history))


def test_one_repeat_is_not_a_rerun():
    history = [(WEEK - timedelta(days=5), THREE[0])]
    assert "rerun" not in codes(state_for(cook_history=history))


def test_an_import_that_lost_its_ingredients_is_flagged():
    stub = RECIPES[THREE[0]].model_copy(
        update={"ingredients": RECIPES[THREE[0]].ingredients[:2]}
    )
    candidates = [stub, *(r for r in RECIPES.values() if r.id != stub.id)]
    [thin] = [c for c in assess(state_for(candidates=candidates)) if c.code == "thin_recipe"]
    assert stub.title in thin.message


def test_an_import_with_no_amounts_is_flagged():
    base = RECIPES[THREE[0]]
    vague = base.model_copy(
        update={
            "ingredients": [
                i.model_copy(update={"quantity": Quantity.unspecified()}) for i in base.ingredients
            ]
        }
    )
    candidates = [vague, *(r for r in RECIPES.values() if r.id != vague.id)]
    assert "thin_recipe" in codes(state_for(candidates=candidates))


def test_a_list_full_of_doubt_is_flagged():
    lines = [
        GroceryLine(name=f"thing {i}", quantity=Quantity.unspecified(), needs_review=True)
        for i in range(MAX_REVIEW_LINES + 1)
    ]
    grocery = GroceryList(
        week_start=WEEK,
        orders=[OrderWindow(index=0, place_on=WEEK, covers_start=WEEK, covers_end=WEEK, lines=lines)],
    )
    assert "review_load" in codes(state_for(grocery_list=grocery))


# -- reaching the human -------------------------------------------------------


def test_concerns_survive_the_checkpoint():
    """They are read back from the checkpoint when the approval is rendered."""
    orch = make_orchestrator([RECIPES[r] for r in THREE])
    orch.plan_week(WEEK)
    stored = orch.state(WEEK).values["concerns"]
    assert any(c.code == "thin_pool" for c in stored)


def test_attention_is_empty_when_nothing_is_in_doubt():
    assert render_attention([], GroceryList(week_start=WEEK)) == ""


def test_attention_leads_with_concerns_and_says_why_lines_are_flagged():
    line = GroceryLine(
        name="chicken thighs",
        quantity=Quantity.unspecified(),
        needs_review=True,
        note="counting on 2 lb in the freezer, never checked",
    )
    grocery = GroceryList(
        week_start=WEEK,
        orders=[OrderWindow(index=0, place_on=WEEK, covers_start=WEEK, covers_end=WEEK, lines=[line])],
    )
    text = render_attention([Concern(code="x", message="only 3 recipes", ask="add some")], grocery)
    assert text.startswith("<b>Before you approve</b>")
    assert "only 3 recipes" in text and "add some" in text
    assert "chicken thighs - counting on 2 lb" in text
