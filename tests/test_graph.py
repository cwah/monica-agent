"""End-to-end graph behavior, over in-memory adapters."""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from monica.graph.orchestrator import Orchestrator
from monica.graph.state import ApprovalDecision
from monica.integrations.memory import (
    InMemoryHouseholdRepository,
    InMemoryPantryRepository,
    InMemoryPlanRepository,
    InMemoryRecipeRepository,
    RecordingApprover,
    StaticCalendar,
)
from monica.graph.nodes.grocery import PERISHABLE_CATEGORIES
from monica.models import BusySlot, MealKind, PlanStatus, Severity

WEEK = date(2026, 9, 27)


def make_orchestrator(slots=None, recipes=None):
    return Orchestrator(
        households=InMemoryHouseholdRepository(),
        recipes=InMemoryRecipeRepository(recipes),
        pantry=InMemoryPantryRepository(),
        calendar=StaticCalendar(slots or []),
        approver=RecordingApprover(),
        plans=InMemoryPlanRepository(),
    )


@pytest.fixture
def state():
    return make_orchestrator().plan_week(WEEK)


def test_plans_the_configured_number_of_cooks(state):
    assert len(state["plan"].cook_sessions) == 3


def test_every_cook_covers_a_leftover_night(state):
    for session in state["plan"].cook_sessions:
        assert len(session.covers) == 2
        assert session.day in session.covers


def test_week_is_fully_laid_out(state):
    plan = state["plan"]
    assert len(plan.meals) == 7
    kinds = [m.kind for m in plan.meals]
    assert kinds.count(MealKind.COOK) == 3
    assert kinds.count(MealKind.LEFTOVER) == 3
    assert kinds.count(MealKind.FLEX) == 1


def test_seasonality_narrows_the_field_without_emptying_it(state):
    """Season is a preference, not a gate.

    It used to exclude outright, which cut the autumn pool from 15 to 5 and made
    the plan near-forced. Summer recipes stay eligible now - frozen corn in
    October is fine - and only a dish built on genuinely season-bound produce
    with no frozen substitute is refused.
    """
    titles = {r.title for r in state["candidate_recipes"]}
    assert "Oven-Seared Salmon With Corn and Tomatoes" in titles, (
        "a corn recipe should survive autumn - frozen corn exists"
    )
    assert len(state["candidate_recipes"]) > 5, "the pool should no longer be gutted by season"


def test_season_bound_produce_is_still_penalised(state):
    """Peaches have no frozen substitute that works, so they must cost something."""
    from monica.graph.nodes.planner import _score
    from monica.models import DayLoad

    by_title = {r.title: r for r in state["candidate_recipes"]}
    pork = by_title.get("Pork Tenderloin with Corn, Peaches and Lime")
    if pork is None:
        pytest.skip("peach recipe not in the eligible pool")

    card = _score(pork, WEEK, DayLoad(day=WEEK), state["household"], [], [])
    assert card.terms.get("out_of_season", 0) < 0


def test_poorly_reheating_recipes_are_allowed_but_discouraged(state):
    """Fish reheats badly, which should cost it points - not disqualify it.

    Requiring every dish to keep ruled out all five salmon recipes in the
    library. The household wants roughly one keeper a week, not three.
    """
    from monica.graph.nodes.planner import _score
    from monica.models import DayLoad

    salmon = [r for r in state["candidate_recipes"] if "salmon" in r.id]
    assert salmon, "salmon should be eligible now"

    card = _score(salmon[0], WEEK, DayLoad(day=WEEK), state["household"], [], [])
    assert card.terms.get("reheats_poorly", 0) < 0


def test_a_week_tends_to_include_one_dish_that_keeps(state):
    """The weekly-keeper bonus applies to the first keeper, not every one."""
    lookup = {r.id: r for r in state["candidate_recipes"]}
    keepers = [
        rid for rid in state["plan"].recipe_ids
        if lookup[rid].reheat_quality.suitable_for_leftovers
    ]
    assert keepers, "no dish in the week keeps well"


def test_side_dishes_are_not_scheduled_as_mains():
    """A side dish must never anchor a dinner.

    Built here rather than relying on one existing in the library: the last side
    dish was deleted, and a test that asserts the absence of a recipe nobody has
    passes without checking anything.
    """
    from monica.graph.nodes.context import _is_eligible
    from monica.graph.state import initial_state
    from monica.models import Ingredient, Protein, Recipe
    from monica.seed import loader

    side = Recipe(
        id="broccoli-side",
        title="Broccoli Side",
        servings=4,
        total_minutes=20,
        user_vetted=True,
        proteins=[Protein.NONE],
        tags=["side_dish"],
        ingredients=[Ingredient(raw_text="1 lb broccoli", name="broccoli florets")],
    )
    st = initial_state(WEEK, loader.load_household())
    eligible, reason = _is_eligible(side, st)
    assert not eligible
    assert "dinner main" in reason


def test_no_blocking_violations_reach_approval(state):
    assert state["plan"].is_clean
    assert state["plan"].status is PlanStatus.AWAITING_APPROVAL


def test_repeated_protein_is_flagged_but_not_blocking(state):
    repeats = [v for v in state["plan"].violations if v.rule_id == "protein_variety"]
    for violation in repeats:
        assert violation.severity is Severity.SOFT


def test_busy_days_get_the_quicker_cook():
    """A punishing Sunday should push the long cook off Sunday."""
    busy_sunday = [BusySlot(start=WEEK, title="all day", minutes=480, all_day=True)]
    state = make_orchestrator(busy_sunday).plan_week(WEEK)
    sunday = [s for s in state["plan"].cook_sessions if s.day == WEEK]
    if sunday:  # if it still cooks Sunday, it must be a short recipe
        assert (sunday[0].est_active_minutes or 99) <= 25


def test_grocery_splits_across_two_order_windows(state):
    grocery = state["grocery_list"]
    assert len(grocery.orders) == 2
    assert grocery.orders[0].place_on.weekday() == 6  # Sunday
    assert grocery.orders[1].place_on.weekday() == 2  # Wednesday


def test_perishables_ride_in_the_order_nearest_their_cook(state):
    """Produce needed ONLY by a late cook must not be bought in the first order.

    Ingredients shared with an earlier cook legitimately go early - you need the
    garlic on Sunday regardless of Friday. See the known limitation in README
    about splitting a shared ingredient's quantity across both orders.
    """
    plan = state["plan"]
    grocery = state["grocery_list"]
    lookup = {r.id: r.title for r in state["candidate_recipes"]}

    second_order = grocery.orders[1]
    late_titles = {
        lookup[s.recipe_id] for s in plan.cook_sessions if s.day >= second_order.place_on
    }
    early_titles = {
        lookup[s.recipe_id] for s in plan.cook_sessions if s.day < second_order.place_on
    }
    if not late_titles:
        pytest.skip("no cook falls after the second order")

    offenders = [
        line
        for line in grocery.orders[0].lines
        if line.category in PERISHABLE_CATEGORIES
        and set(line.needed_for) & late_titles
        and not set(line.needed_for) & early_titles
    ]
    assert not offenders, f"bought too early: {[l.name for l in offenders]}"


def test_shared_produce_is_bought_for_the_earliest_cook_that_needs_it(state):
    """The flip side: don't defer an ingredient an early cook needs."""
    plan = state["plan"]
    grocery = state["grocery_list"]
    lookup = {r.id: r.title for r in state["candidate_recipes"]}
    first_order, second_order = grocery.orders[0], grocery.orders[1]

    early_titles = {
        lookup[s.recipe_id] for s in plan.cook_sessions if s.day < second_order.place_on
    }
    deferred = [
        line for line in second_order.lines if set(line.needed_for) & early_titles
    ]
    assert not deferred, f"needed before it is bought: {[l.name for l in deferred]}"


def test_assumed_staples_are_excluded_not_purchased(state):
    names = {line.name for line in state["grocery_list"].all_lines}
    assert "soy sauce" not in names
    assert any("soy sauce" in reason for reason in state["grocery_list"].excluded)


def test_recurring_staples_are_added_from_cadence(state):
    staple_lines = [l for l in state["grocery_list"].all_lines if l.from_staple_rule]
    assert {"Greek yogurt", "Almond yogurt"}.issubset({l.name for l in staple_lines})


def test_never_order_list_is_honoured(state):
    assert not any("bread" == line.name for line in state["grocery_list"].all_lines)


def test_unmergeable_units_are_flagged_for_review():
    """Garlic as both cloves and heads must be surfaced, never guessed at.

    Built from an explicit pair of recipes rather than whatever the planner
    happens to choose - otherwise the test silently stops exercising the
    conflict the moment scoring changes.
    """
    from datetime import timedelta

    from monica.graph.nodes.grocery import build_grocery_node
    from monica.graph.state import initial_state
    from monica.models import CookSession, MealPlan
    from monica.seed import loader

    recipes = {r.id: r for r in loader.load_recipes()}
    cloves = recipes["japanese-ground-beef-curry"]   # garlic in cloves
    heads = recipes["citrus-soy-chicken-ramen"]      # garlic in heads
    assert {i.quantity.unit.value for i in cloves.ingredients if i.key == "garlic"} == {"clove"}
    assert {i.quantity.unit.value for i in heads.ingredients if i.key == "garlic"} == {"head"}

    plan = MealPlan(week_start=WEEK, cook_sessions=[
        CookSession(day=WEEK, recipe_id=cloves.id, covers=[WEEK]),
        CookSession(day=WEEK + timedelta(days=2), recipe_id=heads.id,
                    covers=[WEEK + timedelta(days=2)]),
    ])
    plan.rebuild_meals()
    st = initial_state(WEEK, loader.load_household())
    st.update({"plan": plan, "pantry": loader.load_pantry(WEEK),
               "candidate_recipes": list(recipes.values())})

    grocery = build_grocery_node()(st)["grocery_list"]
    flagged = [line for line in grocery.review_needed if line.name == "garlic"]
    assert flagged, "garlic in two incompatible units should be flagged"
    assert {line.quantity.unit.value for line in flagged} == {"clove", "head"}


def test_every_line_traces_back_to_a_source(state):
    for line in state["grocery_list"].all_lines:
        assert line.needed_for or line.from_staple_rule, f"{line.name} has no provenance"


def test_approval_resumes_the_suspended_run():
    orch = make_orchestrator()
    orch.plan_week(WEEK)
    resumed = orch.resume(WEEK, ApprovalDecision(approved=True, decided_at=WEEK))
    assert resumed["plan"].status is PlanStatus.APPROVED
    assert resumed["status"] == "approved"


def test_rejection_excludes_the_recipe_and_replans():
    orch = make_orchestrator()
    first = orch.plan_week(WEEK)
    dropped = first["plan"].recipe_ids[0]

    resumed = orch.resume(
        WEEK,
        ApprovalDecision(approved=False, decided_at=WEEK, rejected_recipe_ids=[dropped]),
    )
    assert dropped in resumed["excluded_recipe_ids"]
    assert dropped not in resumed["plan"].recipe_ids


def test_state_survives_a_checkpoint_round_trip():
    """The approval interrupt means every run is serialized; prove it can be read back."""
    orch = make_orchestrator()
    orch.plan_week(WEEK)
    snapshot = orch.state(WEEK)
    assert snapshot.values["plan"].week_start == WEEK
    assert len(snapshot.values["candidate_recipes"]) > 0


def test_plan_is_independent_of_recipe_order():
    """Scores tie often; the winner must not depend on repository iteration order.

    Regression: planning the same library from YAML and from Notion produced
    different weeks, because `max()` resolved a tie by whichever recipe the
    source happened to return first.
    """
    import random

    from monica.seed import loader

    baseline = make_orchestrator().plan_week(WEEK)["plan"].recipe_ids

    for seed_value in (1, 7, 42):
        shuffled = loader.load_recipes()
        random.Random(seed_value).shuffle(shuffled)
        got = make_orchestrator(recipes=shuffled).plan_week(WEEK)["plan"].recipe_ids
        assert got == baseline, f"order {seed_value} changed the plan: {got} != {baseline}"


def test_consecutive_weeks_do_not_repeat_the_same_plan():
    """Without a recency penalty the planner proposed an identical week forever.

    Found by scripts/evaluate.py: eight consecutive weeks produced the same
    three recipes, because nothing read what had already been cooked.
    """
    from monica.integrations.memory import InMemoryPlanRepository

    store = InMemoryPlanRepository()
    weeks = []
    for i in range(4):
        orch = Orchestrator(
            households=InMemoryHouseholdRepository(),
            recipes=InMemoryRecipeRepository(),
            pantry=InMemoryPantryRepository(),
            calendar=StaticCalendar(),
            approver=RecordingApprover(),
            plans=store,
        )
        weeks.append(orch.plan_week(WEEK + timedelta(days=7 * i))["plan"].recipe_ids)

    assert weeks[0] != weeks[1], "week 2 repeated week 1 exactly"
    distinct = {rid for w in weeks for rid in w}
    assert len(distinct) > 3, f"only {len(distinct)} recipes used across 4 weeks"


def test_cook_history_reaches_the_planner():
    from monica.integrations.memory import InMemoryPlanRepository

    store = InMemoryPlanRepository()
    first = Orchestrator(
        households=InMemoryHouseholdRepository(),
        recipes=InMemoryRecipeRepository(),
        pantry=InMemoryPantryRepository(),
        calendar=StaticCalendar(),
        approver=RecordingApprover(),
        plans=store,
    ).plan_week(WEEK)
    assert first["cook_history"] == []

    second = Orchestrator(
        households=InMemoryHouseholdRepository(),
        recipes=InMemoryRecipeRepository(),
        pantry=InMemoryPantryRepository(),
        calendar=StaticCalendar(),
        approver=RecordingApprover(),
        plans=store,
    ).plan_week(WEEK + timedelta(days=7))
    assert second["cook_history"], "second week saw no history from the first"


def test_a_main_that_needs_a_carb_alongside_counts_as_dinner():
    """A chicken salad with bread is dinner; the same salad alone is lunch.

    Completeness used to require the carbohydrate be *in the dish*, which made a
    perfectly good main look like a lunch item and kept it out of every plan.
    """
    from monica.graph.nodes.planner import _is_complete_meal
    from monica.seed import loader

    salad = next(r for r in loader.load_recipes() if r.id == "spicy-cashew-chicken-salad")
    assert salad.serve_with, "the salad should declare what completes it"
    assert _is_complete_meal(salad)

    without = salad.model_copy(update={"serve_with": []})
    assert not _is_complete_meal(without), "without an accompaniment it is not a dinner"


def test_an_accompaniment_cannot_turn_a_side_into_a_main():
    """Widening completeness must not let a bowl of broccoli become dinner.

    Even with bread alongside, a tagged side dish stays a side dish.
    """
    from monica.graph.nodes.context import _is_eligible
    from monica.graph.state import initial_state
    from monica.models import Ingredient, Protein, Recipe
    from monica.seed import loader

    side = Recipe(
        id="broccoli-side",
        title="Broccoli Side",
        servings=4,
        total_minutes=20,
        user_vetted=True,
        proteins=[Protein.NONE],
        tags=["side_dish"],
        serve_with=["crusty bread", "leftover roast chicken"],
        ingredients=[Ingredient(raw_text="1 lb broccoli", name="broccoli florets")],
    )
    st = initial_state(WEEK, loader.load_household())
    eligible, _ = _is_eligible(side, st)
    assert not eligible


def test_accompaniments_are_bought_unless_never_ordered():
    """Pita goes on the list; bakery bread is flagged but not ordered."""
    from datetime import timedelta

    from monica.graph.nodes.grocery import build_grocery_node
    from monica.graph.state import initial_state
    from monica.models import CookSession, MealPlan
    from monica.seed import loader

    week = WEEK
    recipes = {r.id: r for r in loader.load_recipes()}
    plan = MealPlan(week_start=week, cook_sessions=[
        CookSession(day=week, recipe_id="spicy-cashew-chicken-salad",
                    covers=[week, week + timedelta(days=1)])
    ])
    plan.rebuild_meals()

    state = initial_state(week, loader.load_household())
    state.update({"plan": plan, "pantry": loader.load_pantry(week),
                  "candidate_recipes": list(recipes.values())})
    grocery = build_grocery_node()(state)["grocery_list"]

    bought = {line.name for line in grocery.all_lines if line.note == "to serve alongside"}
    assert "whole wheat pita" in bought
    assert "crusty bread" not in bought
    assert any("crusty bread" in reason for reason in grocery.excluded)


def test_specialty_items_are_kept_off_the_supermarket_list():
    from datetime import timedelta

    from monica.graph.nodes.grocery import build_grocery_node
    from monica.graph.state import initial_state
    from monica.models import CookSession, MealPlan
    from monica.seed import loader

    week = WEEK
    recipes = {r.id: r for r in loader.load_recipes()}
    plan = MealPlan(week_start=week, cook_sessions=[
        CookSession(day=week, recipe_id="sheet-pan-japchae", covers=[week])
    ])
    plan.rebuild_meals()
    state = initial_state(week, loader.load_household())
    state.update({"plan": plan, "pantry": loader.load_pantry(week),
                  "candidate_recipes": list(recipes.values())})
    grocery = build_grocery_node()(state)["grocery_list"]

    names = {line.name for line in grocery.specialty}
    assert "dangmyeon sweet potato noodles" in names
    assert names.isdisjoint({line.name for line in grocery.supermarket})


# --- effort limits by kind of day -------------------------------------------

def test_a_long_cook_never_lands_on_a_weeknight():
    """Over 45 minutes is a weekend project, not a Tuesday."""
    from datetime import timedelta

    from monica.integrations.memory import InMemoryPlanRepository
    from monica.seed import loader

    household = loader.load_household()
    library = {r.id: r for r in loader.load_recipes()}
    store = InMemoryPlanRepository()

    for i in range(6):
        week = WEEK + timedelta(days=7 * i)
        orch = Orchestrator(
            households=InMemoryHouseholdRepository(),
            recipes=InMemoryRecipeRepository(),
            pantry=InMemoryPantryRepository(),
            calendar=StaticCalendar(),
            approver=RecordingApprover(),
            plans=store,
        )
        for session in orch.plan_week(week)["plan"].cook_sessions:
            recipe = library[session.recipe_id]
            limit = household.effort_limit_for(session.day)
            assert recipe.effort_minutes <= limit, (
                f"{recipe.title} ({recipe.effort_minutes} min) on "
                f"{session.day:%A}, limit {limit}"
            )


def test_weekend_days_get_a_longer_allowance():
    from monica.seed import loader

    household = loader.load_household()
    sunday, tuesday = date(2026, 10, 11), date(2026, 10, 13)
    assert household.effort_limit_for(sunday) == household.weekend_effort_limit
    assert household.effort_limit_for(tuesday) == household.weeknight_effort_limit
    assert household.weekend_effort_limit > household.weeknight_effort_limit


def test_a_booked_weekend_loses_its_long_allowance():
    """A free Saturday can take a braise; one with an all-day commitment cannot."""
    from monica.models import DayLoad

    saturday = date(2026, 10, 17)
    free = DayLoad(day=saturday)
    booked = DayLoad(day=saturday, busy_minutes=480, event_count=1)
    assert free.allowance(120) == 120
    assert booked.allowance(120) == 15


def test_over_limit_scores_badly_enough_to_lose():
    from monica.graph.nodes.planner import _score
    from monica.models import DayLoad
    from monica.seed import loader

    household = loader.load_household()
    long_one = next(r for r in loader.load_recipes() if r.effort_minutes > 45)
    tuesday = date(2026, 10, 13)

    card = _score(long_one, tuesday, DayLoad(day=tuesday), household, [], [])
    assert card.terms.get("over_day_limit", 0) < 0

    sunday = date(2026, 10, 11)
    weekend_card = _score(long_one, sunday, DayLoad(day=sunday), household, [], [])
    assert "over_day_limit" not in weekend_card.terms
    assert weekend_card.total > card.total


def test_guardrail_catches_a_long_cook_forced_onto_a_weeknight():
    """Backstop for when the pool leaves no alternative."""
    from monica.models import CookSession, MealPlan
    from monica.rules import dietary
    from monica.seed import loader

    household = loader.load_household()
    library = {r.id: r for r in loader.load_recipes()}
    long_one = next(r for r in library.values() if r.effort_minutes > 45)

    tuesday = date(2026, 10, 13)
    plan = MealPlan(week_start=WEEK, cook_sessions=[
        CookSession(day=tuesday, recipe_id=long_one.id, covers=[tuesday])
    ])
    findings = [v for v in dietary.evaluate(plan, library, household)
                if v.rule_id == "effort_fits_the_day"]
    assert findings and findings[0].blocking


def test_scoring_prefers_the_published_average_over_personal_stars():
    """The household rates nearly everything a 5, so their own stars carry no
    signal. The public average actually separates recipes."""
    from monica.graph.nodes.planner import _score
    from monica.models import DayLoad, Recipe, SourceRating
    from monica.seed import loader

    household = loader.load_household()
    day = WEEK
    base = dict(id="x", title="X", servings=4, total_minutes=25, user_rating=5)

    popular = Recipe(**base, source_rating=SourceRating(stars=Decimal("4.8"), review_count=900))
    unloved = Recipe(**dict(base, id="y"),
                     source_rating=SourceRating(stars=Decimal("4.0"), review_count=900))

    a = _score(popular, day, DayLoad(day=day), household, [], [])
    b = _score(unloved, day, DayLoad(day=day), household, [], [])
    assert a.terms["avg_rating"] > b.terms["avg_rating"]
    assert "user_rating" not in a.terms, "personal stars should not also apply"


def test_personal_rating_is_the_fallback_when_there_is_no_average():
    from monica.graph.nodes.planner import _score
    from monica.models import DayLoad, Recipe
    from monica.seed import loader

    recipe = Recipe(id="z", title="Z", servings=4, total_minutes=25, user_rating=5)
    card = _score(recipe, WEEK, DayLoad(day=WEEK), loader.load_household(), [], [])
    assert card.terms.get("user_rating", 0) > 0


def test_a_protein_alongside_makes_a_dish_eligible():
    """Eligibility needs a protein, not a full protein-veg-starch meal."""
    from monica.graph.nodes.planner import _is_complete_meal, has_protein
    from monica.models import Ingredient, Protein, Recipe

    pasta = Recipe(
        id="p", title="Squash Pasta", servings=4, proteins=[Protein.NONE],
        ingredients=[Ingredient(raw_text="8 oz pasta", name="pasta")],
    )
    assert not has_protein(pasta)

    paired = pasta.model_copy(update={"serve_with": ["leftover roast chicken"]})
    assert has_protein(paired)
    assert _is_complete_meal(paired)


def test_a_dish_without_a_starch_is_still_eligible():
    """Salmon with corn and tomatoes is dinner; it just has no starch in the pan.

    Requiring full completeness for eligibility excluded exactly these.
    """
    from monica.graph.nodes.planner import has_protein
    from monica.seed import loader

    salmon = next(r for r in loader.load_recipes() if r.id == "oven-seared-salmon-corn-tomatoes")
    assert has_protein(salmon)
