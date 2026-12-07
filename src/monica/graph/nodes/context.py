"""Context Retriever node.

Gathers everything the planner needs before it makes a single decision: what is
in the house, how busy the week is, and which recipes are even eligible.

Eligibility filtering happens *here* rather than in the planner so that the
planner's input set is small and the reason any recipe was excluded is recorded
in the trace.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import timedelta

from ...ingredients import season_friction
from ...integrations.protocols import (
    CalendarPort,
    PantryRepository,
    PlanRepository,
    RecipeRepository,
)
from ...models import DayLoad, Recipe, Season
from ...pairing import is_vegetable_side
from ...rules.availability import TRIP_LOOKAROUND_DAYS, assess_week
from ..state import PlanningState, TraceEvent
from .planner import has_protein

log = logging.getLogger(__name__)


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


def _is_side(recipe: Recipe, state: PlanningState) -> bool:
    """Whether `recipe` can be cooked beside a main this week.

    The main's bars, minus the two that only make sense for a main: a side
    needs no protein, and `side_dish` is what it is.
    """
    household = state["household"]
    if recipe.id in state.get("excluded_recipe_ids", []) or not is_vegetable_side(recipe):
        return False
    if not recipe.meets_quality_floor(household.min_source_stars, household.min_source_reviews):
        return False
    friction, _ = season_friction(recipe, Season.for_month(state["week_start"].month))
    return friction < 1.0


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

    # A protein can come from the dish or from what it is served with, so a
    # vegetarian pasta eaten with leftover chicken qualifies. Requiring a full
    # protein-veg-starch meal here would be too strict - it excluded salmon with
    # corn and tomatoes, which is dinner with no starch in the pan.
    if household.require_complete_meal and not has_protein(recipe):
        return False, "no protein, in the dish or alongside it"

    if not recipe.meets_quality_floor(household.min_source_stars, household.min_source_reviews):
        return False, (
            f"below quality floor ({household.min_source_stars}+ stars, "
            f"{household.min_source_reviews}+ reviews) and not user-vetted"
        )

    # Seasonality and reheat quality are *preferences*, scored by the planner,
    # not gates. Both used to exclude outright, which cut the autumn pool from
    # 15 recipes to 5 and made the plan near-forced. The only seasonal exclusion
    # left is a dish built almost entirely on out-of-season produce with no
    # frozen substitute - see ingredients.season_friction.
    season = Season.for_month(state["week_start"].month)
    friction, offenders = season_friction(recipe, season)
    if friction >= 1.0:
        return False, f"built on out-of-season produce ({', '.join(offenders[:3])})"

    return True, ""


#: How far back to look for previously cooked meals. Wide enough to cover the
#: longest cadence rule (coconut, 14 days) with room for the recency penalty to
#: decay.
HISTORY_DAYS = 35


def build_context_node(
    recipes: RecipeRepository,
    pantry: PantryRepository,
    calendar: CalendarPort,
    plans: PlanRepository | None = None,
):
    """Factory so the node closes over its adapters instead of importing them."""

    def context_retriever(state: PlanningState) -> dict:
        week_start = state["week_start"]
        week_end = week_start + timedelta(days=6)
        household = state["household"]

        snapshot = pantry.snapshot(week_start)
        slots = calendar.busy_slots(week_start, week_end)

        events = []
        if hasattr(calendar, "events"):
            try:
                # Deliberately wider than the week: a trip's return leg can
                # fall outside it, and without the return there is no trip.
                events = calendar.events(
                    week_start - timedelta(days=TRIP_LOOKAROUND_DAYS),
                    week_end + timedelta(days=TRIP_LOOKAROUND_DAYS),
                )
            except Exception:
                log.exception("could not read calendar events; planning without them")
        availability = assess_week(
            week_start,
            events,
            trip_calendars=set(household.store.trip_calendars),
            dinner_block_minutes=household.dinner_block_minutes,
            ignore_patterns=household.ignore_event_patterns,
            trip_merge_gap_days=household.trip_merge_gap_days,
            trip_patterns=household.trip_event_patterns,
        )

        history: list = []
        if plans is not None:
            try:
                history = plans.recent_cooks(week_start, HISTORY_DAYS)
            except Exception:
                log.exception("could not read cook history; planning without it")
        loads = _day_loads(state, slots)

        all_recipes = recipes.list_recipes()
        eligible: list[Recipe] = []
        rejected: dict[str, str] = {}
        for recipe in all_recipes:
            ok, reason = _is_eligible(recipe, state)
            (eligible.append(recipe) if ok else rejected.update({recipe.title: reason}))

        sides = [r for r in all_recipes if _is_side(r, state)]
        busy_days = [load.day.isoformat() for load in loads if load.is_busy]

        return {
            "pantry": snapshot,
            "availability": availability,
            "cook_history": history,
            "busy_slots": slots,
            "day_loads": loads,
            "candidate_recipes": eligible,
            "side_recipes": sides,
            "trace": [
                TraceEvent(
                    node="context_retriever",
                    summary=(
                        f"{len(eligible)}/{len(all_recipes)} recipes eligible, "
                        f"{len(sides)} as vegetable sides; "
                        f"{len(snapshot.items)} pantry items; {len(busy_days)} busy days; "
                        f"{len(history)} recent cooks; {availability.summary()}"
                    ),
                    detail={
                        "rejected": rejected,
                        "busy_days": busy_days,
                        "calendar": [availability.summary()]
                        + [f"away: {t.title} {t.start}..{t.end}" for t in availability.trips]
                        + [f"booked over dinner: {d}" for d in availability.blocked_evenings],
                    },
                )
            ],
        }

    return context_retriever
