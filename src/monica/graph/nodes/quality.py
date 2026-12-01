"""Quality Check node: what about this plan should a human look at?

Runs after the grocery list and before approval, so the approval message leads
with it. Every check here is something that has produced a bad week without
failing anything: a library too thin to choose from, a cook whose recipe
vanished and so bought nothing, an import that lost half its ingredients. None
of them stops the run - a plan with a concern is often still the right plan -
but a human approving it should know what it rests on.

Thresholds are module-level, like the planner's weights, and each is set so
that the seed library's ordinary weeks raise nothing: a concern that fires
every week is one the human learns to ignore.
"""

from __future__ import annotations

from datetime import timedelta

from ...models import Concern
from ..state import PlanningState, TraceEvent

#: Fewer eligible recipes than this many per cook means the plan was close to
#: forced, whatever the scores say.
MIN_POOL_PER_COOK = 2
#: Recipes shared with the previous week before it reads as a rerun.
MAX_REPEATS = 2
#: A recipe with fewer ingredient lines than this probably lost some on import.
MIN_INGREDIENTS = 4
#: Share of a recipe's lines with no amount before its import looks broken.
MAX_UNMEASURED_SHARE = 0.4
#: Review lines on the list before the list itself is the concern.
MAX_REVIEW_LINES = 6


def expected_cooks(state: PlanningState) -> int:
    household = state["household"]
    availability = state.get("availability")
    if availability is None:
        return household.cooks_per_week
    if availability.skip_week:
        return 0
    return min(
        household.cooks_per_week,
        availability.cooks_supported(household.leftover_nights_per_cook),
    )


def assess(state: PlanningState) -> list[Concern]:
    plan = state["plan"]
    grocery = state.get("grocery_list")
    candidates = {r.id: r for r in state.get("candidate_recipes", [])}
    wanted = expected_cooks(state)
    concerns: list[Concern] = []

    # -- inputs -----------------------------------------------------------
    pool = len(candidates)
    if wanted and pool < wanted * MIN_POOL_PER_COOK:
        concerns.append(
            Concern(
                code="thin_pool",
                message=f"only {pool} recipes were eligible for {wanted} cooks, so this week was close to forced",
                ask="add recipes, or run scripts/evaluate.py to see what is excluding them",
            )
        )

    # -- the plan ---------------------------------------------------------
    cooks = len(plan.cook_sessions)
    if cooks < wanted:
        concerns.append(
            Concern(
                code="short_plan",
                message=f"planned {cooks} of the {wanted} cooks the calendar has room for",
                ask="check whether effort limits or exclusions left nothing for the empty evenings",
            )
        )

    missing = [s.recipe_id for s in plan.cook_sessions if s.recipe_id not in candidates]
    if missing:
        concerns.append(
            Concern(
                code="missing_recipe",
                message=f"planned recipes not in the library: {', '.join(missing)} - nothing was bought for them",
                ask="the recipe may have been deactivated or renamed in Notion",
            )
        )

    last_week = {
        recipe_id
        for day, recipe_id in state.get("cook_history", [])
        if plan.week_start - timedelta(days=7) <= day < plan.week_start
    }
    repeats = [candidates[r].title for r in plan.recipe_ids if r in last_week and r in candidates]
    if len(repeats) >= MAX_REPEATS:
        concerns.append(
            Concern(
                code="rerun",
                message=f"{len(repeats)} of last week's dinners again: {', '.join(repeats)}",
                ask="fine if wanted; otherwise reject one and Monica will replan without it",
            )
        )

    # -- the recipes it rests on -----------------------------------------
    for recipe_id in dict.fromkeys(plan.recipe_ids):
        recipe = candidates.get(recipe_id)
        if recipe is None:
            continue
        lines = recipe.ingredients
        # "Salt to taste" is stored the same way, so a couple are normal.
        unmeasured = [i for i in lines if i.quantity.amount is None]
        if len(lines) < MIN_INGREDIENTS or (
            lines and len(unmeasured) / len(lines) > MAX_UNMEASURED_SHARE
        ):
            concerns.append(
                Concern(
                    code="thin_recipe",
                    message=(
                        f"{recipe.title}: {len(lines)} ingredients, {len(unmeasured)} with no amount"
                        " - the import may be incomplete, so the list may be short"
                    ),
                    ask="compare it against the source before shopping",
                )
            )

    # -- the list ---------------------------------------------------------
    if grocery is not None:
        review = grocery.review_needed
        if len(review) > MAX_REVIEW_LINES:
            concerns.append(
                Concern(
                    code="review_load",
                    message=f"{len(review)} grocery lines need checking, more than usual",
                    ask="see 'Check these' on the list",
                )
            )

    return concerns


def quality_check(state: PlanningState) -> dict:
    concerns = assess(state)
    return {
        "concerns": concerns,
        "trace": [
            TraceEvent(
                node="quality_check",
                summary=f"{len(concerns)} concerns" if concerns else "nothing to flag",
                detail={"concerns": [f"{c.code}: {c.message}" for c in concerns]},
            )
        ],
    }
