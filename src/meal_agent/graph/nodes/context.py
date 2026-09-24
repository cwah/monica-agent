"""Context Retriever node.

Gathers everything the planner needs before it makes a single decision: what is
in the house, how busy the week is, and which recipes are even eligible.

Eligibility filtering happens *here* rather than in the planner so that the
planner's input set is small and the reason any recipe was excluded is recorded
in the trace.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from ...models import DayLoad, Protein, Recipe, Season
from ...integrations.protocols import CalendarPort, PantryRepository, RecipeRepository
from ..state import PlanningState, TraceEvent


def _day_loads(state: PlanningState, slots) -> list[DayLoad]:
    week_start = state["week_start"]
    buckets: dict = defaultdict(lambda: {"minutes": 0, "count": 0})
    for slot in slots:
        buckets[slot.start]["minutes"] += slot.minutes
        buckets[slot.start]["count"] += 1
    return [
        DayLoad(
            day=week_start + timedelta(days=i),
            busy_minutes=buckets[week_start + timedelta(days=i)]["minutes"],
            event_count=buckets[week_start + timedelta(days=i)]["count"],
        )
        for i in range(7)
    ]


def _is_eligible(recipe: Recipe, state: PlanningState) -> tuple[bool, str]:
    """Return (eligible, reason_if_not)."""
    household = state["household"]

    if recipe.id in state.get("excluded_recipe_ids", []):
        return False, "previously rejected this run"

    # Sides and lunch dishes are real recipes but cannot anchor a dinner cook.
    # Without this the planner will happily schedule a broccoli salad as Friday
    # dinner, because it scores well on every other axis.
    disqualifying = {"side_dish", "lunch", "breakfast", "dessert", "snack"}
    if disqualifying.intersection(recipe.tags):
        kinds = ", ".join(sorted(disqualifying.intersection(recipe.tags)))
        return False, f"not a dinner main (tagged {kinds})"

    if household.require_complete_meal and all(p is Protein.NONE for p in recipe.proteins):
        return False, "no protein; cannot stand as a complete meal"

    if not recipe.meets_quality_floor(household.min_source_stars, household.min_source_reviews):
        return False, (
            f"below quality floor ({household.min_source_stars}+ stars, "
            f"{household.min_source_reviews}+ reviews) and not user-vetted"
        )

    season = Season.for_month(state["week_start"].month)
    if recipe.seasons and Season.YEAR_ROUND not in recipe.seasons and season not in recipe.seasons:
        return False, f"out of season (needs {[s.value for s in recipe.seasons]}, week is {season.value})"

    # A recipe that reheats poorly cannot anchor a double batch eaten over two
    # nights. It stays eligible only if the household does not use leftovers.
    if household.leftover_nights_per_cook > 0 and not recipe.reheat_quality.suitable_for_leftovers:
        return False, f"reheats {recipe.reheat_quality.value}; unusable for leftover nights"

    return True, ""


def build_context_node(
    recipes: RecipeRepository,
    pantry: PantryRepository,
    calendar: CalendarPort,
):
    """Factory so the node closes over its adapters instead of importing them."""

    def context_retriever(state: PlanningState) -> dict:
        week_start = state["week_start"]
        week_end = week_start + timedelta(days=6)

        snapshot = pantry.snapshot(week_start)
        slots = calendar.busy_slots(week_start, week_end)
        loads = _day_loads(state, slots)

        all_recipes = recipes.list_recipes()
        eligible: list[Recipe] = []
        rejected: dict[str, str] = {}
        for recipe in all_recipes:
            ok, reason = _is_eligible(recipe, state)
            (eligible.append(recipe) if ok else rejected.update({recipe.title: reason}))

        busy_days = [load.day.isoformat() for load in loads if load.is_busy]

        return {
            "pantry": snapshot,
            "busy_slots": slots,
            "day_loads": loads,
            "candidate_recipes": eligible,
            "trace": [
                TraceEvent(
                    node="context_retriever",
                    summary=(
                        f"{len(eligible)}/{len(all_recipes)} recipes eligible; "
                        f"{len(snapshot.items)} pantry items; {len(busy_days)} busy days"
                    ),
                    detail={"rejected": rejected, "busy_days": busy_days},
                )
            ],
        }

    return context_retriever
